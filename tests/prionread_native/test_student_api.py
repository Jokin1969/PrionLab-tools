"""Native PrionRead API — the student side (my-articles, dashboard, ratings,
bonus) and its AI helper. Needs PRIONREAD_TEST_DB (see util.py); skips
without it. No real LLM is ever called: the AI functions are monkeypatched."""
import datetime as dt
import sys
import types
import uuid

import pytest
from sqlalchemy import text

from tests.prionread_native.util import engine, make_client

P = "/prionread/api"
LONG = "Este resumen tiene bastante más de cincuenta caracteres, de sobra para valer."
QUESTIONS = [{"question": f"Q{i}", "options": ["a", "b", "c", "d"], "correct": i % 4} for i in range(5)]
RIGHT = [0, 1, 2, 3, 0]


def run(sql, **params):
    eng = engine()
    with eng.begin() as c:
        res = c.execute(text(sql), params)
        rows = [dict(r._mapping) for r in res] if res.returns_rows else []
    eng.dispose()
    return rows


def add_article(title="Prions 101", **kw):
    aid = str(uuid.uuid4())
    f = dict(authors="Prusiner S", year=2020, journal="Science", abstract="An abstract.", tags=["prp"],
             is_milestone=False, priority=3, pdf_pages=None)
    f.update(kw)
    run("INSERT INTO articles (id, title, authors, year, journal, abstract, tags, is_milestone, priority, pdf_pages) "
        "VALUES (:id, :title, :authors, :year, :journal, :abstract, :tags, :is_milestone, :priority, :pdf_pages)",
        id=aid, title=title, **f)
    return aid


def assign(uid, aid, status="pending", **dates):
    uaid = str(uuid.uuid4())
    d = dict(read_date=None, summary_date=None, evaluation_date=None)
    d.update(dates)
    run("INSERT INTO user_articles (id, user_id, article_id, status, read_date, summary_date, evaluation_date) "
        "VALUES (:id, :u, :a, CAST(:st AS enum_user_articles_status), :read_date, :summary_date, :evaluation_date)",
        id=uaid, u=uid, a=aid, st=status, **d)
    return uaid


def ua_row(uid, aid):
    return run("SELECT status::text AS status, read_date, summary_date, evaluation_date FROM user_articles "
               "WHERE user_id = :u AND article_id = :a", u=uid, a=aid)[0]


@pytest.fixture
def env(monkeypatch):
    """Student client + ids; bonus emails captured synchronously, AI stubbed."""
    client, ids = make_client("student")
    from tools.prionread.native import ai, bonus_api
    sent = []
    fake = types.ModuleType("tools.prionread.native.emails")
    fake.send_bonus_earned_email = lambda user, info: sent.append((user, info))
    monkeypatch.setitem(sys.modules, "tools.prionread.native.emails", fake)
    import tools.prionread.native as native
    monkeypatch.setattr(native, "emails", fake, raising=False)
    monkeypatch.setattr(bonus_api, "fire_and_forget", lambda fn: fn())
    monkeypatch.setattr(ai, "generate_summary", lambda article: "Resumen IA de " + article["title"])
    monkeypatch.setattr(ai, "generate_evaluation", lambda article: [dict(q) for q in QUESTIONS])
    return types.SimpleNamespace(c=client, ids=ids, me=ids["student"], sent=sent, ai=ai)


# ── auth ─────────────────────────────────────────────────────────────────────

def test_requires_login():
    client, _ids = make_client("student")
    with client.session_transaction() as s:
        s.clear()
    for path in ("/my-articles", "/my-dashboard", "/my-bonus", f"/articles/{uuid.uuid4()}/ratings"):
        r = client.get(P + path)
        assert r.status_code == 401, path
        assert r.get_json() == {"error": "Authorization token required"}


# ── my-articles ──────────────────────────────────────────────────────────────

def test_list_shape_filter_and_sort(env):
    a1 = add_article("Beta", priority=5, year=2001)
    a2 = add_article("Alpha", priority=1, year=2010)
    other = add_article("Not mine")
    assign(env.me, a1)
    assign(env.me, a2, "read", read_date=dt.date(2024, 5, 1))
    assign(env.ids["other"], other)
    run("INSERT INTO article_ratings (user_id, article_id, rating) VALUES (:u, :a, 4), (:o, :a, 5)",
        u=env.me, o=env.ids["other"], a=a1)

    r = env.c.get(P + "/my-articles")
    assert r.status_code == 200
    arts = r.get_json()["articles"]
    assert [x["article"]["title"] for x in arts] == ["Alpha", "Beta"]          # priority ASC by default
    beta = arts[1]
    assert set(beta) == {"assignment", "article"}
    assert set(beta["assignment"]) == {"id", "status", "read_date", "summary_date", "evaluation_date",
                                       "has_user_rating", "updated_at"}
    assert beta["assignment"]["status"] == "pending" and beta["assignment"]["has_user_rating"] is True
    assert beta["article"]["id"] == a1 and beta["article"]["avg_rating"] == 4.5
    assert beta["article"]["in_prionvault"] is False and beta["article"]["tags"] == ["prp"]
    assert "ratings" not in beta["article"] and "created_at" in beta["article"]
    alpha = arts[0]
    assert alpha["assignment"]["read_date"] == "2024-05-01" and alpha["assignment"]["has_user_rating"] is False
    assert alpha["article"]["avg_rating"] is None

    r = env.c.get(P + "/my-articles?sort_by=title&order=desc")
    assert [x["article"]["title"] for x in r.get_json()["articles"]] == ["Beta", "Alpha"]
    r = env.c.get(P + "/my-articles?sort_by=year&order=DESC")
    assert [x["article"]["year"] for x in r.get_json()["articles"]] == [2010, 2001]
    r = env.c.get(P + "/my-articles?status=read")
    assert [x["article"]["title"] for x in r.get_json()["articles"]] == ["Alpha"]
    r = env.c.get(P + "/my-articles?status=bogus")
    assert r.status_code == 400
    assert r.get_json() == {"error": "status must be one of: pending, read, summarized, evaluated"}


def test_prionvault_map(env):
    from tools.prionread.native.student_api import prionvault_map
    a1, a2 = add_article("In vault"), add_article("Not in vault")
    assert prionvault_map([]) == {}
    assert prionvault_map([a1, a2]) == {}                 # PrionVault columns missing → {} (as Node)
    run("ALTER TABLE articles ADD COLUMN pdf_md5 text, ADD COLUMN extraction_status text")
    run("UPDATE articles SET extraction_status = 'pending' WHERE id = :a", a=a1)
    assert prionvault_map([a1, a2]) == {a1: True, a2: False}
    assign(env.me, a1)
    assert env.c.get(P + "/my-articles").get_json()["articles"][0]["article"]["in_prionvault"] is True


def test_detail_and_not_assigned(env):
    aid = add_article()
    stranger = add_article("Unassigned")
    assign(env.me, aid)
    r = env.c.get(f"{P}/my-articles/{aid}")
    assert r.status_code == 200
    body = r.get_json()
    assert body["article"]["id"] == aid and body["article"]["avg_rating"] is None
    assert body["assignment"]["status"] == "pending"
    for method, path in (("get", ""), ("put", "/mark-as-read"), ("put", "/unmark-as-read"),
                         ("get", "/summary"), ("post", "/generate-ai-summary"),
                         ("post", "/generate-evaluation"), ("get", "/evaluation")):
        r = getattr(env.c, method)(f"{P}/my-articles/{stranger}{path}")
        assert r.status_code == 404, path
        assert r.get_json() == {"error": "Article not assigned to you"}
    r = env.c.post(f"{P}/my-articles/{stranger}/summary", json={"content": LONG})
    assert r.status_code == 404
    r = env.c.post(f"{P}/my-articles/{stranger}/submit-evaluation", json={"answers": []})
    assert r.status_code == 404
    r = env.c.get(f"{P}/my-articles/not-a-uuid")          # Postgres rejected it in Node too → 500
    assert r.status_code == 500 and r.get_json() == {"error": "Internal server error"}


def test_mark_and_unmark_as_read(env):
    aid = add_article()
    uaid = assign(env.me, aid)
    r = env.c.put(f"{P}/my-articles/{aid}/mark-as-read")
    assert r.get_json() == {"updated": True, "current_status": "read"}
    row = ua_row(env.me, aid)
    assert row["status"] == "read" and row["read_date"] == dt.datetime.now(dt.timezone.utc).date()
    r = env.c.put(f"{P}/my-articles/{aid}/mark-as-read")              # never regresses / repeats
    assert r.get_json() == {"updated": False, "current_status": "read"}

    run("UPDATE user_articles SET status = 'summarized', summary_date = '2024-01-02' WHERE id = :i", i=uaid)
    assert env.c.put(f"{P}/my-articles/{aid}/mark-as-read").get_json() == \
        {"updated": False, "current_status": "summarized"}
    assert ua_row(env.me, aid)["status"] == "summarized"

    run("INSERT INTO article_summaries (user_article_id, content) VALUES (:i, 'x')", i=uaid)
    run("INSERT INTO evaluations (user_article_id, questions) VALUES (:i, '[]')", i=uaid)
    run("INSERT INTO article_ratings (user_id, article_id, rating) VALUES (:u, :a, 3), (:o, :a, 5)",
        u=env.me, o=env.ids["other"], a=aid)
    r = env.c.put(f"{P}/my-articles/{aid}/unmark-as-read")
    assert r.get_json() == {"updated": True, "current_status": "pending"}
    assert ua_row(env.me, aid) == {"status": "pending", "read_date": None, "summary_date": None,
                                   "evaluation_date": None}
    assert run("SELECT count(*) AS n FROM article_summaries")[0]["n"] == 0
    assert run("SELECT count(*) AS n FROM evaluations")[0]["n"] == 0
    assert [str(r["user_id"]) for r in run("SELECT user_id FROM article_ratings")] == [env.ids["other"]]


def test_summary_create_update_get(env):
    aid = add_article()
    assign(env.me, aid)
    for bad in ({}, {"content": "corto"}, {"content": 12345}, {"content": " " * 80 + "x"}):
        r = env.c.post(f"{P}/my-articles/{aid}/summary", json=bad)
        assert r.status_code == 400, bad
        assert r.get_json() == {"error": "Summary content must be at least 50 characters"}
    r = env.c.get(f"{P}/my-articles/{aid}/summary")
    assert r.status_code == 404 and r.get_json() == {"error": "No summary found for this article"}

    r = env.c.post(f"{P}/my-articles/{aid}/summary", json={"content": "  " + LONG + "  "})
    assert r.status_code == 201
    s1 = r.get_json()["summary"]
    assert s1["content"] == LONG and s1["is_ai_generated"] is False
    assert {"id", "user_article_id", "content", "is_ai_generated", "created_at", "updated_at",
            "createdAt", "updatedAt"} <= set(s1)
    row = ua_row(env.me, aid)                       # pending → summarized, both dates stamped
    today = dt.datetime.now(dt.timezone.utc).date()
    assert row["status"] == "summarized" and row["summary_date"] == today and row["read_date"] == today

    r = env.c.post(f"{P}/my-articles/{aid}/summary", json={"content": LONG + " Más.", "is_ai_generated": True})
    assert r.status_code == 201
    s2 = r.get_json()["summary"]
    assert s2["id"] == s1["id"] and s2["content"] == LONG + " Más." and s2["is_ai_generated"] is True
    assert run("SELECT count(*) AS n FROM article_summaries")[0]["n"] == 1
    assert env.c.get(f"{P}/my-articles/{aid}/summary").get_json()["summary"]["content"] == LONG + " Más."


def test_summary_keeps_read_date_and_never_regresses(env):
    aid = add_article()
    assign(env.me, aid, "evaluated", read_date=dt.date(2024, 1, 1), summary_date=dt.date(2024, 1, 2),
           evaluation_date=dt.date(2024, 1, 3))
    assert env.c.post(f"{P}/my-articles/{aid}/summary", json={"content": LONG}).status_code == 201
    row = ua_row(env.me, aid)
    assert row["status"] == "evaluated" and row["read_date"] == dt.date(2024, 1, 1)
    assert row["summary_date"] == dt.date(2024, 1, 2)
    assert env.sent == []                           # nothing newly completed → no bonus

    a2 = add_article("Second")
    assign(env.me, a2, "read", read_date=dt.date(2024, 2, 2))
    env.c.post(f"{P}/my-articles/{a2}/summary", json={"content": LONG})
    row = ua_row(env.me, a2)
    assert row["status"] == "summarized" and row["read_date"] == dt.date(2024, 2, 2)


def test_generate_ai_summary(env, monkeypatch):
    aid = add_article("Título X")
    assign(env.me, aid)
    seen = {}
    monkeypatch.setattr(env.ai, "generate_summary", lambda a: seen.update(a) or "Texto IA")
    r = env.c.post(f"{P}/my-articles/{aid}/generate-ai-summary")
    assert r.status_code == 200 and r.get_json() == {"ai_summary": "Texto IA"}
    assert seen == {"title": "Título X", "authors": "Prusiner S", "year": 2020, "journal": "Science",
                    "abstract": "An abstract."}
    assert run("SELECT count(*) AS n FROM article_summaries")[0]["n"] == 0      # not saved

    for code, status in (("NOT_CONFIGURED", 503), ("INVALID_KEY", 503), ("RATE_LIMITED", 429),
                         ("UPSTREAM_ERROR", 502), ("EMPTY_RESPONSE", 502), ("SOMETHING_ELSE", 500)):
        def boom(_a, code=code):
            raise env.ai.AIError(f"fallo {code}", code)
        monkeypatch.setattr(env.ai, "generate_summary", boom)
        r = env.c.post(f"{P}/my-articles/{aid}/generate-ai-summary")
        assert r.status_code == status, code
        assert r.get_json() == {"error": f"fallo {code}"}

    empty = add_article("", abstract=None)
    assign(env.me, empty)
    r = env.c.post(f"{P}/my-articles/{empty}/generate-ai-summary")
    assert r.status_code == 422
    assert r.get_json() == {"error": "Article has insufficient data for AI summary (no title or abstract)"}


def test_evaluation_flow_and_scoring(env, monkeypatch):
    aid = add_article()
    assign(env.me, aid, "read", read_date=dt.date(2024, 3, 1))
    r = env.c.post(f"{P}/my-articles/{aid}/submit-evaluation", json={"answers": RIGHT})
    assert r.status_code == 404 and r.get_json() == {"error": "No evaluation generated yet"}
    r = env.c.get(f"{P}/my-articles/{aid}/evaluation")
    assert r.status_code == 404 and r.get_json() == {"error": "No submitted evaluation found"}

    r = env.c.post(f"{P}/my-articles/{aid}/generate-evaluation")
    assert r.status_code == 200
    body = r.get_json()
    assert body["previous_answers"] == [] and len(body["questions"]) == 5
    assert all(set(q) == {"question", "options"} for q in body["questions"])     # `correct` never leaves
    stored = run("SELECT questions, answers, score FROM evaluations")
    assert len(stored) == 1 and stored[0]["questions"][2]["correct"] == 2
    assert stored[0]["answers"] == [] and stored[0]["score"] is None
    r = env.c.get(f"{P}/my-articles/{aid}/evaluation")                           # generated, not submitted
    assert r.status_code == 404

    r = env.c.post(f"{P}/my-articles/{aid}/submit-evaluation", json={"answers": "0,1"})
    assert r.status_code == 400 and r.get_json() == {"error": "answers must be an array"}
    r = env.c.post(f"{P}/my-articles/{aid}/submit-evaluation", json={"answers": [0, 1]})
    assert r.status_code == 400 and r.get_json() == {"error": "Expected 5 answers, received 2"}

    r = env.c.post(f"{P}/my-articles/{aid}/submit-evaluation", json={"answers": [0, 1, 0, 0, 1]})
    assert r.get_json() == {"score": 4, "passed": False, "correct": 2, "total": 5}
    row = ua_row(env.me, aid)                                 # evaluation alone does not change the status
    assert row["status"] == "read" and row["evaluation_date"] == dt.datetime.now(dt.timezone.utc).date()

    # the same test is served again, with the previous answers; the AI is not asked twice
    monkeypatch.setattr(env.ai, "generate_evaluation", lambda a: pytest.fail("must reuse the stored test"))
    body = env.c.post(f"{P}/my-articles/{aid}/generate-evaluation").get_json()
    assert body["previous_answers"] == [0, 1, 0, 0, 1] and [q["question"] for q in body["questions"]] == \
        ["Q0", "Q1", "Q2", "Q3", "Q4"]

    r = env.c.post(f"{P}/my-articles/{aid}/submit-evaluation", json={"answers": [0, 1, 2, "3", True]})
    assert r.get_json() == {"score": 6, "passed": True, "correct": 3, "total": 5}     # strict equality
    r = env.c.post(f"{P}/my-articles/{aid}/submit-evaluation", json={"answers": RIGHT})
    assert r.get_json() == {"score": 10, "passed": True, "correct": 5, "total": 5}
    assert run("SELECT count(*) AS n FROM evaluations")[0]["n"] == 1

    ev = env.c.get(f"{P}/my-articles/{aid}/evaluation").get_json()["evaluation"]
    assert set(ev) == {"id", "score", "passed", "correct", "total", "created_at"}
    assert (ev["score"], ev["passed"], ev["correct"], ev["total"]) == (10, True, 5, 5)
    assert ev["created_at"].endswith("Z")


def test_score_rounding(env):
    aid = add_article()
    uaid = assign(env.me, aid)
    run("INSERT INTO evaluations (user_article_id, questions, answers) VALUES (:i, CAST(:q AS jsonb), '[]')",
        i=uaid, q='[{"question":"a","options":[],"correct":0},{"question":"b","options":[],"correct":1},'
                  '{"question":"c","options":[],"correct":2}]')
    r = env.c.post(f"{P}/my-articles/{aid}/submit-evaluation", json={"answers": [0, 1, 0]})
    assert r.get_json() == {"score": 6.67, "passed": True, "correct": 2, "total": 3}
    r = env.c.post(f"{P}/my-articles/{aid}/submit-evaluation", json={"answers": [0, 0, 0]})
    assert r.get_json() == {"score": 3.33, "passed": False, "correct": 1, "total": 3}


def test_generate_evaluation_errors(env, monkeypatch):
    aid = add_article()
    assign(env.me, aid)

    def boom(_a):
        raise env.ai.AIError("sin cuota", "RATE_LIMITED")
    monkeypatch.setattr(env.ai, "generate_evaluation", boom)
    r = env.c.post(f"{P}/my-articles/{aid}/generate-evaluation")
    assert r.status_code == 429 and r.get_json() == {"error": "sin cuota"}
    assert run("SELECT count(*) AS n FROM evaluations")[0]["n"] == 0
    empty = add_article("", abstract=None)
    assign(env.me, empty)
    r = env.c.post(f"{P}/my-articles/{empty}/generate-evaluation")
    assert r.status_code == 422
    assert r.get_json() == {"error": "Article has insufficient data for evaluation generation"}


# ── ratings ──────────────────────────────────────────────────────────────────

def test_ratings_create_update_get_delete(env):
    aid = add_article()
    for bad in ({}, {"rating": 0}, {"rating": 6}, {"rating": "abc"}, {"rating": True}):
        r = env.c.post(f"{P}/articles/{aid}/ratings", json=bad)
        assert r.status_code == 400, bad
        assert r.get_json() == {"error": "rating must be an integer between 1 and 5"}
    for bad in ("x" * 501, 7):
        r = env.c.post(f"{P}/articles/{aid}/ratings", json={"rating": 3, "comment": bad})
        assert r.status_code == 400
        assert r.get_json() == {"error": "comment must be a string of at most 500 characters"}
    r = env.c.post(f"{P}/articles/{uuid.uuid4()}/ratings", json={"rating": 3})
    assert r.status_code == 404 and r.get_json() == {"error": "Article not found"}

    r = env.c.post(f"{P}/articles/{aid}/ratings", json={"rating": "4", "comment": "  Muy bueno  "})
    assert r.status_code == 201                      # rating a non-assigned article is allowed
    first = r.get_json()["rating"]
    assert first["rating"] == 4 and first["comment"] == "Muy bueno"
    assert first["user_id"] == env.me and first["article_id"] == aid
    assert {"id", "created_at", "updated_at", "createdAt", "updatedAt"} <= set(first)

    r = env.c.post(f"{P}/articles/{aid}/rate", json={"rating": 2})          # the /rate alias; comment kept
    assert r.status_code == 200
    assert r.get_json()["rating"]["id"] == first["id"]
    assert (r.get_json()["rating"]["rating"], r.get_json()["rating"]["comment"]) == (2, "Muy bueno")
    r = env.c.post(f"{P}/articles/{aid}/rate", json={"rating": 2, "comment": None})   # explicit null clears
    assert r.get_json()["rating"]["comment"] is None
    r = env.c.post(f"{P}/articles/{aid}/rate", json={"rating": 2, "comment": "   "})
    assert r.get_json()["rating"]["comment"] is None

    run("INSERT INTO article_ratings (user_id, article_id, rating, created_at) "
        "VALUES (:o, :a, 5, now() - interval '1 day')", o=env.ids["other"], a=aid)
    for tail in ("ratings", "rate"):
        r = env.c.get(f"{P}/articles/{aid}/{tail}")
        assert r.status_code == 200
        body = r.get_json()
        assert body["total"] == 2 and body["avg_rating"] == 3.5
        assert [x["rating"] for x in body["ratings"]] == [2, 5]             # newest first
        assert body["ratings"][0]["user"] == {"id": env.me, "name": "Student User", "photo_url": None}
    empty = add_article("Nobody rated")
    assert env.c.get(f"{P}/articles/{empty}/ratings").get_json() == {"ratings": [], "avg_rating": None, "total": 0}
    r = env.c.get(f"{P}/articles/{uuid.uuid4()}/ratings")
    assert r.status_code == 404 and r.get_json() == {"error": "Article not found"}

    r = env.c.delete(f"{P}/articles/{aid}/ratings")
    assert r.status_code == 200 and r.get_json() == {"success": True}
    r = env.c.delete(f"{P}/articles/{aid}/rate")
    assert r.status_code == 404 and r.get_json() == {"error": "You have not rated this article"}
    assert env.c.get(f"{P}/articles/{aid}/ratings").get_json()["total"] == 1


def test_rating_advances_status(env):
    aid = add_article()
    assign(env.me, aid, "read", read_date=dt.date(2024, 1, 1), summary_date=dt.date(2024, 1, 2))
    env.c.post(f"{P}/articles/{aid}/ratings", json={"rating": 5})
    assert ua_row(env.me, aid)["status"] == "summarized"           # summary but no evaluation yet
    a2 = add_article("No summary")
    assign(env.me, a2, "read", read_date=dt.date(2024, 1, 1))
    env.c.post(f"{P}/articles/{a2}/ratings", json={"rating": 5})
    assert ua_row(env.me, a2)["status"] == "read"
    assert env.sent == []


# ── the whole journey + bonus ────────────────────────────────────────────────

def test_full_completion_awards_bonus_once(env):
    aid = add_article("Completo", pdf_pages=12)
    assign(env.me, aid)
    env.c.put(f"{P}/my-articles/{aid}/mark-as-read")
    env.c.post(f"{P}/my-articles/{aid}/summary", json={"content": LONG})
    env.c.post(f"{P}/my-articles/{aid}/generate-evaluation")
    env.c.post(f"{P}/my-articles/{aid}/submit-evaluation", json={"answers": RIGHT})
    assert ua_row(env.me, aid)["status"] == "summarized" and env.sent == []
    assert env.c.get(P + "/my-bonus").get_json() == {"earned": 0, "spent": 0, "balance": 0,
                                                      "credits": [], "allocations": []}

    r = env.c.post(f"{P}/articles/{aid}/ratings", json={"rating": 5})           # the last phase
    assert r.status_code == 201
    assert ua_row(env.me, aid)["status"] == "evaluated"
    assert len(env.sent) == 1
    user, info = env.sent[0]
    assert user == {"id": env.me, "name": "Student User", "email": "student@example.org"}
    assert info == {"minutes": 60, "articleTitle": "Completo", "totalBalance": 60}

    # nothing is awarded twice, and the status stays put
    env.c.post(f"{P}/articles/{aid}/ratings", json={"rating": 4})
    env.c.post(f"{P}/my-articles/{aid}/summary", json={"content": LONG + " Otra vez."})
    env.c.post(f"{P}/my-articles/{aid}/submit-evaluation", json={"answers": RIGHT})
    assert env.c.put(f"{P}/my-articles/{aid}/mark-as-read").get_json() == \
        {"updated": False, "current_status": "evaluated"}
    assert len(env.sent) == 1 and run("SELECT count(*) AS n FROM bonus_credits")[0]["n"] == 1

    b = env.c.get(P + "/my-bonus").get_json()
    assert (b["earned"], b["spent"], b["balance"]) == (60, 0, 60)
    credit = b["credits"][0]
    assert credit["article"] == {"id": aid, "title": "Completo"}
    assert (credit["pages"], credit["minutes_earned"], credit["user_id"]) == (12, 60, env.me)
    assert credit["notified_at"] and credit["created_at"] and credit["createdAt"] == credit["created_at"]


def test_bonus_completes_on_summary_or_evaluation_last(env):
    a1 = add_article("Resumen al final")                 # no pdf_pages → 10 pages → 50 min
    assign(env.me, a1, "read", read_date=dt.date(2024, 1, 1), evaluation_date=dt.date(2024, 1, 3))
    run("INSERT INTO article_ratings (user_id, article_id, rating) VALUES (:u, :a, 4)", u=env.me, a=a1)
    env.c.post(f"{P}/my-articles/{a1}/summary", json={"content": LONG})
    assert ua_row(env.me, a1)["status"] == "evaluated"
    assert [i["minutes"] for _u, i in env.sent] == [50]

    a2 = add_article("Evaluación al final", pdf_pages=4)
    uaid = assign(env.me, a2, "summarized", read_date=dt.date(2024, 1, 1), summary_date=dt.date(2024, 1, 2))
    run("INSERT INTO article_ratings (user_id, article_id, rating) VALUES (:u, :a, 4)", u=env.me, a=a2)
    run("INSERT INTO evaluations (user_article_id, questions, answers) VALUES (:i, CAST(:q AS jsonb), '[]')",
        i=uaid, q='[{"question":"a","options":[],"correct":1}]')
    env.c.post(f"{P}/my-articles/{a2}/submit-evaluation", json={"answers": [1]})
    row = ua_row(env.me, a2)
    assert row["status"] == "evaluated" and row["read_date"] == dt.date(2024, 1, 1)
    assert [(i["minutes"], i["totalBalance"]) for _u, i in env.sent] == [(50, 50), (20, 70)]


def test_award_bonus_credit_helper(env, monkeypatch):
    from tools.prionread.native import bonus_api
    aid = add_article("Helper", pdf_pages=3)
    res = bonus_api.award_bonus_credit(env.me, aid)
    assert res["created"] is True and res["minutes"] == 15 and res["credit"]["pages"] == 3
    again = bonus_api.award_bonus_credit(env.me, aid)
    assert again["created"] is False and again["credit"]["id"] == res["credit"]["id"]
    assert len(env.sent) == 1
    with pytest.raises(Exception):
        bonus_api.award_bonus_credit(env.me, str(uuid.uuid4()))

    # a failing email must never surface
    def broken(user, info):
        raise RuntimeError("smtp down")
    monkeypatch.setattr(sys.modules["tools.prionread.native.emails"], "send_bonus_earned_email", broken)
    monkeypatch.undo()                                    # back to the real, threaded fire_and_forget
    a2 = add_article("Sin correo")
    assert bonus_api.award_bonus_credit(env.me, a2)["created"] is True


def test_my_bonus_totals_and_limits(env):
    for i in range(12):
        run("INSERT INTO bonus_credits (user_id, article_id, pages, minutes_earned, note, created_at) "
            "VALUES (:u, NULL, 0, 10, :n, now() - make_interval(mins => :i))", u=env.me, n=f"c{i}", i=i)
    run("INSERT INTO bonus_allocations (user_id, task_type, description, minutes, created_by) "
        "VALUES (:u, 'congress', 'Viaje', 45, :adm)", u=env.me, adm=env.ids["admin"])
    run("INSERT INTO bonus_credits (user_id, pages, minutes_earned) VALUES (:o, 0, 999)", o=env.ids["other"])
    b = env.c.get(P + "/my-bonus").get_json()
    assert (b["earned"], b["spent"], b["balance"]) == (120, 45, 75)
    assert len(b["credits"]) == 10 and b["credits"][0]["note"] == "c0" and b["credits"][0]["article"] is None
    alloc = b["allocations"][0]
    assert (alloc["task_type"], alloc["description"], alloc["minutes"], alloc["created_by"]) == \
        ("congress", "Viaje", 45, env.ids["admin"])


def test_admin_bonus_routes():
    client, ids = make_client("admin")
    st, other = ids["student"], ids["other"]
    aid = add_article("Bonus art")
    run("INSERT INTO bonus_credits (user_id, article_id, pages, minutes_earned, created_at) "
        "VALUES (:u, :a, 10, 50, now() - interval '2 hours')", u=st, a=aid)
    run("INSERT INTO bonus_credits (user_id, article_id, pages, minutes_earned, note, created_at) "
        "VALUES (:u, NULL, 0, 200, 'Bono de bienvenida PrionBonus', now() - interval '3 hours')", u=st)

    for bad, msg in (({"description": "x", "minutes": 5}, "user_id is required"),
                     ({"user_id": st, "description": "  ", "minutes": 5}, "description is required"),
                     ({"user_id": st, "description": "x"}, "minutes must be a positive integer"),
                     ({"user_id": st, "description": "x", "minutes": -3}, "minutes must be a positive integer"),
                     ({"user_id": st, "description": "x", "minutes": "abc"}, "minutes must be a positive integer")):
        r = client.post(P + "/admin/bonus/allocations", json=bad)
        assert r.status_code == 400 and r.get_json() == {"error": msg}, bad
    r = client.post(P + "/admin/bonus/allocations",
                    json={"user_id": str(uuid.uuid4()), "description": "x", "minutes": 5})
    assert r.status_code == 404 and r.get_json() == {"error": "User not found"}

    r = client.post(P + "/admin/bonus/allocations",
                    json={"user_id": st, "description": "  Congreso  ", "minutes": "300"})
    assert r.status_code == 201
    alloc = r.get_json()["allocation"]
    assert (alloc["user_id"], alloc["task_type"], alloc["description"], alloc["minutes"], alloc["created_by"]) == \
        (st, "other", "Congreso", 300, ids["admin"])
    assert alloc["created_at"]

    over = client.get(P + "/admin/bonus").get_json()["students"]
    assert [s["id"] for s in over] == [st, other]                 # lowest balance first; the admin is not listed
    assert set(over[0]) == {"id", "name", "email", "earned", "spent", "balance", "credits_count", "last_credit_at"}
    assert (over[0]["earned"], over[0]["spent"], over[0]["balance"], over[0]["credits_count"]) == (250, 300, -50, 1)
    assert over[0]["last_credit_at"].endswith("Z")
    assert (over[1]["earned"], over[1]["balance"], over[1]["credits_count"], over[1]["last_credit_at"]) == \
        (0, 0, 0, None)

    d = client.get(f"{P}/admin/bonus/{st}").get_json()
    assert d["student"] == {"id": st, "name": "Student User", "email": "student@example.org"}
    assert (d["earned"], d["spent"], d["balance"]) == (250, 300, -50)
    assert [(t["type"], t["minutes"]) for t in d["transactions"]] == \
        [("allocation", -300), ("credit", 50), ("credit", 200)]
    assert set(d["transactions"][0]) == {"type", "id", "minutes", "task_type", "description", "created_by",
                                         "created_at"}
    assert set(d["transactions"][1]) == {"type", "id", "minutes", "pages", "article", "note", "created_at"}
    assert d["transactions"][1]["article"] == {"id": aid, "title": "Bonus art"}
    assert d["transactions"][2]["article"] is None
    r = client.get(f"{P}/admin/bonus/{uuid.uuid4()}")
    assert r.status_code == 404 and r.get_json() == {"error": "User not found"}

    r = client.delete(f"{P}/admin/bonus/allocations/{alloc['id']}")
    assert r.status_code == 200 and r.get_json() == {"deleted": True}
    r = client.delete(f"{P}/admin/bonus/allocations/{alloc['id']}")
    assert r.status_code == 404 and r.get_json() == {"error": "Allocation not found"}


def test_admin_bonus_forbidden_for_students(env):
    for method, path in (("get", "/admin/bonus"), ("get", f"/admin/bonus/{env.me}"),
                         ("post", "/admin/bonus/allocations"),
                         ("delete", f"/admin/bonus/allocations/{uuid.uuid4()}")):
        r = getattr(env.c, method)(P + path)
        assert r.status_code == 403, path
        assert r.get_json() == {"error": "Admin access required"}


# ── dashboard ────────────────────────────────────────────────────────────────

def test_dashboard_empty(env):
    d = env.c.get(P + "/my-dashboard").get_json()
    assert d == {
        "stats": {"total_assigned": 0, "pending": 0, "read": 0, "summarized": 0, "evaluated": 0,
                  "avg_score": None, "total_evaluations": 0, "total_hours_estimated": 0, "streak": 0},
        "recent_activity": [], "next_recommended": [], "progress_by_month": [],
        "lab_comparison": {"rank": None, "total_students": 0, "my_completion_rate": 0,
                           "avg_lab_completion_rate": 0, "percentile": 100},
    }


def test_dashboard_numbers(env):
    today = dt.datetime.now(dt.timezone.utc).date()
    day = dt.timedelta(days=1)
    year = today.year
    done = add_article("Done")
    reading = add_article("Reading", tags=["prp", "cwd"])
    milestone = add_article("Milestone", is_milestone=True, priority=1, year=year - 10, tags=[])
    recent = add_article("Recent", priority=5, year=year, tags=["new"])
    old = add_article("Old", priority=2, year=None, tags=["prp"])
    assign(env.me, done, "evaluated", read_date=today - 2 * day, summary_date=today - day, evaluation_date=today)
    ua_reading = assign(env.me, reading, "read", read_date=today - 2 * day)
    for a in (milestone, recent, old):
        assign(env.me, a)
    ua_done = run("SELECT id FROM user_articles WHERE user_id = :u AND article_id = :a", u=env.me, a=done)[0]["id"]
    run("INSERT INTO evaluations (user_article_id, questions, answers, score, passed) VALUES "
        "(:d, '[]', '[]', 6, true), (:d, '[]', '[]', 9, true), (:r, '[]', '[]', 7.5, true), "
        "(:r, '[]', '[]', NULL, NULL)", d=ua_done, r=ua_reading)
    run("INSERT INTO article_ratings (user_id, article_id, rating) VALUES (:u, :a, 4), (:o, :b, 5)",
        u=env.me, a=done, o=env.ids["other"], b=old)
    # the other student: 1 of 4 evaluated; the admin's own assignments do not count
    for i in range(4):
        assign(env.ids["other"], add_article(f"O{i}"), "evaluated" if i == 0 else "pending")
    assign(env.ids["admin"], add_article("Admin's"), "evaluated")

    d = env.c.get(P + "/my-dashboard").get_json()
    assert set(d) == {"stats", "recent_activity", "next_recommended", "progress_by_month", "lab_comparison"}
    assert d["stats"] == {"total_assigned": 5, "pending": 3, "read": 1, "summarized": 0, "evaluated": 1,
                          "avg_score": 7.5, "total_evaluations": 1,     # only status='read' scores (as Node)
                          "total_hours_estimated": 15, "streak": 3}

    acts = d["recent_activity"]
    assert [(a["type"], a["article_title"], a["date"]) for a in acts[:2]] == \
        [("evaluated", "Done", today.isoformat()), ("summarized", "Done", (today - day).isoformat())]
    assert {(a["type"], a["article_title"]) for a in acts[2:]} == {("read", "Done"), ("read", "Reading")}
    assert acts[0]["score"] == 9 and acts[0]["article_id"] == done and "user_rating" not in acts[0]
    by_title = {a["article_title"]: a for a in acts if a["type"] == "read"}
    assert by_title["Done"]["user_rating"] == 4 and by_title["Reading"]["user_rating"] is None

    months = {}
    for dte, key in ((today - 2 * day, "read"), (today - 2 * day, "read"), (today - day, "summarized"),
                     (today, "evaluated")):
        m = months.setdefault(dte.isoformat()[:7], {"month": dte.isoformat()[:7], "read": 0, "summarized": 0,
                                                    "evaluated": 0})
        m[key] += 1
    assert d["progress_by_month"] == sorted(months.values(), key=lambda m: m["month"])

    rec = d["next_recommended"]
    # Milestone: 40 + 5 + 0 (no tags) + 0 = 45 · Recent: 25 + 10 + 5 = 40 · Old: 10 + (10 - 2) + 15 + 5 = 38
    # (tag 'prp' was read twice: Done and Reading)
    assert [(a["title"], a["recommendation_score"]) for a in rec] == [("Milestone", 45), ("Recent", 40), ("Old", 38)]
    assert rec[0]["id"] == milestone and rec[0]["is_milestone"] is True and "abstract" in rec[0]

    assert d["lab_comparison"] == {"rank": 2, "total_students": 2, "my_completion_rate": 20,
                                   "avg_lab_completion_rate": 23, "percentile": 0}     # 25 % vs 20 %


def test_streak_rules(env, monkeypatch):
    today = dt.datetime.now(dt.timezone.utc).date()
    day = dt.timedelta(days=1)
    aid = add_article()
    uaid = assign(env.me, aid, "read", read_date=today - day, summary_date=today - 2 * day)
    assert env.c.get(P + "/my-dashboard").get_json()["stats"]["streak"] == 2      # alive since yesterday
    run("UPDATE user_articles SET read_date = :d, summary_date = NULL WHERE id = :i", d=today - 2 * day, i=uaid)
    assert env.c.get(P + "/my-dashboard").get_json()["stats"]["streak"] == 0      # broken


def test_recent_activity_is_capped(env):
    today = dt.datetime.now(dt.timezone.utc).date()
    for i in range(6):
        assign(env.me, add_article(f"A{i}"), "summarized", read_date=today - dt.timedelta(days=30 + i),
               summary_date=today - dt.timedelta(days=i))
    acts = env.c.get(P + "/my-dashboard").get_json()["recent_activity"]
    assert len(acts) == 10
    assert [a["date"] for a in acts] == sorted((a["date"] for a in acts), reverse=True)
    assert acts[0] == {"type": "summarized", "article_id": acts[0]["article_id"], "article_title": "A0",
                       "date": today.isoformat()}


# ── ai.py (llm_pool mocked) ──────────────────────────────────────────────────

@pytest.fixture
def pool(monkeypatch):
    from tools.prionread.native import ai
    from tools.prionvault.services import llm_pool
    for k in ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "GEMINI_API_KEY"):
        monkeypatch.delenv(k, raising=False)
    return types.SimpleNamespace(ai=ai, llm=llm_pool, mp=monkeypatch)


ART = {"title": "PrP", "authors": "A B", "year": 2001, "journal": "Cell", "abstract": "Texto."}


def test_ai_prompt_content(pool):
    assert pool.ai.build_prompt_content(ART) == "Título: PrP\nAutores: A B\nAño: 2001\nRevista: Cell\n\nAbstract:\nTexto."
    assert pool.ai.build_prompt_content({"title": "Solo"}) == \
        "Título: Solo\n\n(Abstract no disponible — basarse en título, autores y contexto de la revista)"


def test_ai_not_configured(pool):
    for fn in (pool.ai.generate_summary, pool.ai.generate_evaluation):
        with pytest.raises(pool.ai.AIError) as e:
            fn(ART)
        assert e.value.code == "NOT_CONFIGURED"


def test_ai_summary_chain_and_errors(pool):
    pool.mp.setenv("OPENAI_API_KEY", "k")
    pool.mp.setenv("GEMINI_API_KEY", "k")
    calls = []

    def fake(**kw):
        calls.append(kw)
        if kw["provider"] == "openai":
            raise RuntimeError("openai failed after 2 attempts: boom")
        return pool.llm.LLMResult(text="  Resumen.  ", provider="gemini", model="m")
    pool.mp.setattr(pool.llm, "call_llm", fake)
    assert pool.ai.generate_summary(ART) == "Resumen."
    assert [c["provider"] for c in calls] == ["openai", "gemini"]          # anthropic has no key → skipped
    assert calls[0]["max_tokens"] == 600 and calls[0]["temperature"] == 0.4
    assert calls[0]["system"].startswith("Eres un asistente especializado")
    assert "aproximadamente 200 palabras" in calls[0]["user"] and calls[0]["user"].endswith("Abstract:\nTexto.")

    for message, code in (("Error code: 429 - rate limit", "RATE_LIMITED"),
                          ("Error code: 401 - Incorrect API key provided", "INVALID_KEY"),
                          ("Gemini returned an empty response", "EMPTY_RESPONSE"),
                          ("connection reset", "UPSTREAM_ERROR")):
        def failing(message=message, **kw):
            raise RuntimeError(message)
        pool.mp.setattr(pool.llm, "call_llm", failing)
        with pytest.raises(pool.ai.AIError) as e:
            pool.ai.generate_summary(ART)
        assert e.value.code == code, message


def test_ai_evaluation(pool):
    pool.mp.setenv("ANTHROPIC_API_KEY", "k")
    seen = {}

    def fake(**kw):
        seen.update(kw)
        return {"questions": QUESTIONS}, {"provider": "anthropic", "attempts": []}
    pool.mp.setattr(pool.llm, "call_llm_json_with_fallback", fake)
    assert pool.ai.generate_evaluation(ART) == QUESTIONS
    assert seen["providers"] == ["anthropic"] and seen["max_tokens"] == 1200
    assert "exactamente 5 preguntas" in seen["user"] and '"correct": 0' in seen["user"]

    pool.mp.setattr(pool.llm, "call_llm_json_with_fallback", lambda **kw: ({"questions": []}, {}))
    with pytest.raises(pool.ai.AIError) as e:
        pool.ai.generate_evaluation(ART)
    assert e.value.code == "UPSTREAM_ERROR"

    def failing(**kw):
        raise RuntimeError("all providers failed: anthropic=anthropic returned non-JSON: x")
    pool.mp.setattr(pool.llm, "call_llm_json_with_fallback", failing)
    with pytest.raises(pool.ai.AIError) as e:
        pool.ai.generate_evaluation(ART)
    assert e.value.code == "UPSTREAM_ERROR" and "invalid JSON" in e.value.message
