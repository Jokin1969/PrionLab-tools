"""Native PrionRead API: admin users, assignments, dashboard
(tools/prionread/native/admin_users_api.py). Needs PRIONREAD_TEST_DB."""
import datetime as dt
import sys
import types
import uuid

import pytest
from sqlalchemy import text

from tests.prionread_native.util import make_client, engine

P = "/prionread/api"


class Accounts:
    """In-memory stand-in for the PrionLab account store (core/users.py)."""

    def __init__(self):
        self.rows = {}

    def get_user(self, username):
        return dict(self.rows[username.lower()]) if username and username.lower() in self.rows else None

    def get_user_by_email(self, email):
        e = (email or "").lower().strip()
        return next((dict(u) for u in self.rows.values() if u.get("email", "").lower() == e), None)

    def create_user(self, data, sync=True):
        assert data["username"].lower() not in self.rows
        self.rows[data["username"].lower()] = dict(data)

    def update_user(self, username, updates, sync=True):
        if username.lower() not in self.rows:
            return False
        self.rows[username.lower()].update(updates)
        return True

    def load_users(self):
        return [dict(u) for u in self.rows.values()]

    def delete_user(self, username, sync=True):
        raise AssertionError("PrionLab accounts must never be deleted from PrionRead")


class Mail:
    def __init__(self):
        self.sent = []
        self.fail = False

    def _send(self, kind):
        def f(*args):
            if self.fail:
                raise RuntimeError("smtp down")
            self.sent.append((kind, args))
        return f

    def module(self):
        m = types.ModuleType("tools.prionread.native.emails")
        for name in ("send_welcome_email", "send_onboarding_email", "send_password_reset_email",
                     "send_reminder_email", "send_custom_email", "send_bonus_intro_email"):
            setattr(m, name, self._send(name))
        m.build_onboarding_html = lambda user, pw: f"<p>welcome {user['name']} {pw}</p>"
        m.build_bonus_intro_html = lambda user, minutes=200: f"<p>bonus {user['name']} {minutes}</p>"
        return m


@pytest.fixture
def env(monkeypatch):
    """(accounts, mail): no real account store, bcrypt or SMTP is touched."""
    make_client("admin")                       # skips without a DB; imports the package
    import core.auth
    import core.users
    import tools.prionread.native as native
    from tools.prionread.native import admin_users_api
    acc, mail = Accounts(), Mail()
    for name in ("get_user", "get_user_by_email", "create_user", "update_user", "load_users",
                 "delete_user"):
        monkeypatch.setattr(core.users, name, getattr(acc, name))
    monkeypatch.setattr(core.auth, "hash_password", lambda plain: "H:" + plain)
    stub = mail.module()
    monkeypatch.setitem(sys.modules, "tools.prionread.native.emails", stub)
    monkeypatch.setattr(native, "emails", stub, raising=False)
    admin_users_api._cache.update(at=0.0, data=None)
    return acc, mail


def _exec(sql, **params):
    eng = engine()
    with eng.begin() as c:
        res = c.execute(text(sql), params)
        rows = res.mappings().all() if res.returns_rows else None
    eng.dispose()
    return rows


def _article(title="Paper", **kw):
    aid = str(uuid.uuid4())
    _exec("INSERT INTO articles (id, title, year, journal, tags, is_milestone, priority) "
          "VALUES (:i, :t, :y, 'J', :tags, :m, :p)",
          i=aid, t=title, y=kw.get("year", 2020), tags=kw.get("tags", []),
          m=kw.get("milestone", False), p=kw.get("priority", 3))
    return aid


def _assign(user, article, status="pending", read=None, summary=None, evaluation=None, created=None):
    uaid = str(uuid.uuid4())
    _exec("INSERT INTO user_articles (id, user_id, article_id, status, read_date, summary_date, "
          "evaluation_date, created_at) VALUES (:i, :u, :a, :s, :r, :su, :e, COALESCE(:c, now()))",
          i=uaid, u=user, a=article, s=status, r=read, su=summary, e=evaluation, c=created)
    return uaid


def _evaluation(uaid, score, passed=True):
    _exec("INSERT INTO evaluations (user_article_id, questions, score, passed) "
          "VALUES (:u, '[]'::jsonb, :s, :p)", u=uaid, s=score, p=passed)


# ── Permissions ─────────────────────────────────────────────────────────────

def test_students_get_403_everywhere(env):
    c, ids = make_client("student")
    u = ids["other"]
    calls = [
        ("get", "/users"), ("get", f"/users/{u}"), ("put", f"/users/{u}"), ("delete", f"/users/{u}"),
        ("post", "/users/bulk-create"), ("post", "/auth/register"),
        ("post", "/assignments"), ("post", "/assignments/bulk"),
        ("get", f"/assignments/user/{u}"), ("delete", f"/assignments/{u}"),
        ("get", "/admin/dashboard"), ("get", "/admin/users/export"),
        ("get", f"/admin/users/{u}/detailed-stats"), ("post", f"/admin/users/{u}/reset-password"),
        ("post", f"/admin/users/{u}/send-reminder"), ("get", f"/admin/users/{u}/welcome-preview"),
        ("post", f"/admin/users/{u}/send-welcome"), ("get", f"/admin/users/{u}/bonus-intro-preview"),
        ("post", f"/admin/users/{u}/send-bonus-intro"),
    ]
    for method, path in calls:
        r = getattr(c, method)(P + path, **({} if method in ("get", "delete") else {"json": {}}))
        assert r.status_code == 403, (method, path, r.status_code)
        assert r.get_json() == {"error": "Admin access required"}
    assert _exec("SELECT COUNT(*) AS n FROM users")[0]["n"] == 3


def test_anonymous_gets_401(env):
    c, _ = make_client("admin")
    with c.session_transaction() as s:
        s.clear()
    assert c.get(P + "/users").status_code == 401


# ── Users ───────────────────────────────────────────────────────────────────

def test_list_users_with_stats_and_role_filter(env):
    c, ids = make_client("admin")
    a1, a2, a3 = _article("A"), _article("B"), _article("C")
    _assign(ids["student"], a1, "pending")
    _assign(ids["student"], a2, "summarized")
    _assign(ids["student"], a3, "evaluated")
    r = c.get(P + "/users")
    assert r.status_code == 200
    users = r.get_json()["users"]
    assert [u["name"] for u in users] == ["Admin User", "Other User", "Student User"]
    st = users[2]
    assert set(st) == {"id", "name", "email", "role", "photo_url", "year_started",
                       "welcome_email_sent_at", "admin_set_password", "created_at", "updated_at", "stats"}
    assert st["stats"] == {"total_assigned": 3, "total_pending": 1, "total_read": 2,
                           "total_summarized": 2, "total_evaluated": 1}
    assert st["created_at"].endswith("Z") and "password" not in st
    assert users[0]["stats"]["total_assigned"] == 0

    assert [u["role"] for u in c.get(P + "/users?role=admin").get_json()["users"]] == ["admin"]
    r = c.get(P + "/users?role=boss")
    assert r.status_code == 400 and r.get_json() == {"error": "Role must be admin or student"}


def test_get_user(env):
    c, ids = make_client("admin")
    a = _article("A", year=2019)
    ua = _assign(ids["student"], a, "read", read="2025-01-02")
    r = c.get(f"{P}/users/{ids['student']}")
    assert r.status_code == 200
    d = r.get_json()
    assert d["user"]["email"] == "student@example.org"
    assert d["stats"]["total_read"] == 1 and d["stats"]["total_pending"] == 0
    assert len(d["recentActivity"]) == 1
    act = d["recentActivity"][0]
    assert act["user_article_id"] == ua and act["status"] == "read"
    assert act["article"] == {"id": a, "title": "A", "year": 2019, "journal": "J"}
    assert act["updated_at"].endswith("Z")
    assert c.get(f"{P}/users/{uuid.uuid4()}").status_code == 404
    assert c.get(f"{P}/users/nope").get_json() == {"error": "User not found"}


def test_update_user_mirrors_to_account(env):
    acc, _ = env
    c, ids = make_client("admin")
    acc.create_user({"username": "student", "email": "student@example.org", "full_name": "Student User",
                     "role": "reader", "active": "true"})
    r = c.put(f"{P}/users/{ids['student']}", json={
        "name": "  New Name ", "email": "New@Example.org", "role": "admin", "year_started": 2021,
        "photo_url": "http://x/p.png", "password": "ignored"})
    assert r.status_code == 200
    u = r.get_json()["user"]
    assert (u["name"], u["email"], u["role"], u["year_started"], u["photo_url"]) == (
        "New Name", "new@example.org", "admin", 2021, "http://x/p.png")
    assert "stats" not in u and "password" not in u
    account = acc.get_user("student")
    assert (account["full_name"], account["email"], account["role"]) == ("New Name", "new@example.org", "admin")

    # Nothing changed → the account is left alone (a PrionLab editor stays editor).
    acc.update_user("student", {"role": "editor"})
    assert c.put(f"{P}/users/{ids['student']}", json={"role": "admin"}).status_code == 200
    assert acc.get_user("student")["role"] == "editor"
    assert c.put(f"{P}/users/{ids['student']}", json={"role": "student"}).status_code == 200
    assert acc.get_user("student")["role"] == "reader"


def test_update_user_validation(env):
    acc, _ = env
    c, ids = make_client("admin")
    sid = ids["student"]
    assert c.put(f"{P}/users/{sid}", json={"email": "bad"}).get_json() == {"error": "Invalid email address"}
    r = c.put(f"{P}/users/{sid}", json={"email": "OTHER@example.org"})
    assert r.status_code == 400 and r.get_json() == {"error": "Email already in use"}
    assert c.put(f"{P}/users/{sid}", json={"role": "boss"}).get_json() == {"error": "Role must be admin or student"}
    assert c.put(f"{P}/users/{uuid.uuid4()}", json={"name": "x"}).status_code == 404
    # An email that belongs to somebody else's PrionLab account is refused too.
    acc.create_user({"username": "zed", "email": "zed@example.org", "role": "reader"})
    assert c.put(f"{P}/users/{sid}", json={"email": "zed@example.org"}).status_code == 400
    assert c.put(f"{P}/users/{sid}", json={"email": "student@example.org"}).status_code == 200


def test_delete_user(env):
    acc, _ = env
    c, ids = make_client("admin")
    acc.create_user({"username": "other", "email": "other@example.org", "role": "reader", "active": "true"})
    a = _article()
    ua = _assign(ids["other"], a, "evaluated")
    _evaluation(ua, 8)
    _exec("INSERT INTO bonus_credits (user_id, article_id, minutes_earned) VALUES (:u, :a, 5)",
          u=ids["other"], a=a)

    r = c.delete(f"{P}/users/{ids['admin']}")
    assert r.status_code == 400 and r.get_json() == {"error": "You cannot delete your own account"}

    r = c.delete(f"{P}/users/{ids['other']}")
    assert r.status_code == 200 and r.get_json() == {"success": True}
    assert _exec("SELECT COUNT(*) AS n FROM users WHERE id = :u", u=ids["other"])[0]["n"] == 0
    for table in ("user_articles", "evaluations", "bonus_credits"):
        assert _exec(f"SELECT COUNT(*) AS n FROM {table}")[0]["n"] == 0
    assert acc.get_user("other")["active"] == "false"          # deactivated, still there
    assert c.delete(f"{P}/users/{ids['other']}").status_code == 404


def test_cannot_delete_last_admin(env):
    c, ids = make_client("admin")
    # The caller is a PrionLab admin whose PrionRead row says 'student'.
    _exec("UPDATE users SET role = 'student' WHERE id = :u", u=ids["admin"])
    _exec("UPDATE users SET role = 'admin' WHERE id = :u", u=ids["other"])
    r = c.delete(f"{P}/users/{ids['other']}")
    assert r.status_code == 400 and r.get_json() == {"error": "Cannot delete the last admin account"}


def test_register_creates_row_and_account(env):
    acc, mail = env
    c, _ = make_client("admin")
    r = c.post(P + "/auth/register", json={"name": " Ana Ruiz ", "email": "Ana.Ruiz@Example.org",
                                           "password": "secret1", "year_started": 2025})
    assert r.status_code == 201
    d = r.get_json()
    assert d["tempPassword"] == "secret1"
    assert set(d["user"]) == {"id", "name", "email", "role", "year_started", "photo_url"}
    assert d["user"]["name"] == "Ana Ruiz" and d["user"]["email"] == "ana.ruiz@example.org"
    assert d["user"]["role"] == "student" and d["user"]["year_started"] == 2025
    row = _exec("SELECT password, admin_set_password FROM users WHERE id = :i", i=d["user"]["id"])[0]
    assert row["password"] == "H:secret1" and row["admin_set_password"] == "secret1"
    account = acc.get_user("ana.ruiz")
    assert account["password_hash"] == "H:secret1" and account["role"] == "reader"
    assert account["must_change_pw"] == "true" and account["active"] == "true" and account["language"] == "es"
    assert account["full_name"] == "Ana Ruiz" and account["email"] == "ana.ruiz@example.org"
    assert [k for k, _ in mail.sent] == ["send_welcome_email"]
    assert mail.sent[0][1][1] == "secret1"

    # Same local part, other domain → a unique username; no password → generated.
    r = c.post(P + "/auth/register", json={"name": "Ana Two", "email": "ana.ruiz@other.org", "role": "admin"})
    assert r.status_code == 201 and len(r.get_json()["tempPassword"]) == 10
    assert acc.get_user("ana.ruiz2")["role"] == "admin"


def test_register_validation_and_existing_account(env):
    acc, mail = env
    c, _ = make_client("admin")
    post = lambda body: c.post(P + "/auth/register", json=body)   # noqa: E731
    assert post({"email": "a@b.co"}).get_json() == {"error": "Name is required"}
    assert post({"name": "A"}).get_json() == {"error": "Email is required"}
    assert post({"name": "A", "email": "nope"}).get_json() == {"error": "Invalid email address"}
    assert post({"name": "A", "email": "a@b.co", "role": "x"}).get_json() == {"error": "Role must be admin or student"}
    assert post({"name": "A", "email": "a@b.co", "password": "123"}).get_json() == {
        "error": "Password must be at least 6 characters"}
    r = post({"name": "A", "email": "STUDENT@example.org"})
    assert r.status_code == 400 and r.get_json() == {"error": "Email already registered"}

    # A PrionLab account with that email already exists: reused, password untouched.
    acc.create_user({"username": "pepe", "email": "pepe@example.org", "password_hash": "OLD",
                     "role": "editor", "active": "true"})
    r = post({"name": "Pepe", "email": "pepe@example.org", "password": "whatever"})
    assert r.status_code == 201 and r.get_json()["tempPassword"] is None
    assert len(acc.rows) == 1 and acc.get_user("pepe")["password_hash"] == "OLD"
    row = _exec("SELECT password, admin_set_password FROM users WHERE email = 'pepe@example.org'")[0]
    assert row["password"] == "OLD" and row["admin_set_password"] is None
    assert mail.sent == []


def test_register_survives_email_failure(env):
    _, mail = env
    mail.fail = True
    c, _ = make_client("admin")
    assert c.post(P + "/auth/register", json={"name": "A", "email": "a@b.co"}).status_code == 201


def test_bulk_create(env):
    acc, mail = env
    c, _ = make_client("admin")
    assert c.post(P + "/users/bulk-create", json={"users": []}).get_json() == {
        "error": "users must be a non-empty array"}
    r = c.post(P + "/users/bulk-create", json={"users": [
        {"name": "One", "email": "One@Lab.org", "year_started": 2024},
        {"name": " ", "email": "two@lab.org"},
        {"name": "Three", "email": "bad"},
        {"name": "Four", "email": "four@lab.org", "role": "boss"},
        {"name": "Dup", "email": "student@example.org"},
        {"name": "Six", "email": "six@lab.org", "role": "admin"},
    ]})
    assert r.status_code == 207
    d = r.get_json()
    assert [(u["name"], u["email"], u["role"]) for u in d["created"]] == [
        ("One", "one@lab.org", "student"), ("Six", "six@lab.org", "admin")]
    assert all(len(u["tempPassword"]) == 10 and set(u) == {"id", "name", "email", "role", "tempPassword"}
               for u in d["created"])
    assert d["errors"] == [
        {"index": 1, "email": "two@lab.org", "reason": "Name is required"},
        {"index": 2, "email": "bad", "reason": "Invalid or missing email"},
        {"index": 3, "email": "four@lab.org", "reason": "Invalid role"},
        {"index": 4, "email": "student@example.org", "reason": "Email already registered"},
    ]
    assert acc.get_user("one")["password_hash"] == "H:" + d["created"][0]["tempPassword"]
    assert acc.get_user("six")["role"] == "admin" and acc.get_user("one")["must_change_pw"] == "true"
    row = _exec("SELECT admin_set_password, year_started FROM users WHERE email = 'one@lab.org'")[0]
    assert row["admin_set_password"] == d["created"][0]["tempPassword"] and row["year_started"] == 2024
    assert mail.sent == []                      # Node sent nothing on bulk creation


# ── Assignments ─────────────────────────────────────────────────────────────

def test_assign_articles(env):
    c, ids = make_client("admin")
    a1, a2 = _article("A"), _article("B")
    ghost = str(uuid.uuid4())
    assert c.post(P + "/assignments", json={"article_ids": [a1]}).get_json() == {"error": "user_id is required"}
    assert c.post(P + "/assignments", json={"user_id": ids["student"], "article_ids": []}).get_json() == {
        "error": "article_ids must be a non-empty array"}
    assert c.post(P + "/assignments", json={"user_id": ghost, "article_ids": [a1]}).status_code == 404

    r = c.post(P + "/assignments", json={"user_id": ids["student"], "article_ids": [a1, ghost]})
    assert r.status_code == 201
    assert r.get_json() == {"assigned": 1, "skipped": 0, "not_found": [ghost]}
    # Duplicates are skipped, not errors.
    r = c.post(P + "/assignments", json={"user_id": ids["student"], "article_ids": [a1, a2, a2]})
    assert r.get_json() == {"assigned": 1, "skipped": 1, "not_found": []}
    rows = _exec("SELECT status::text AS status FROM user_articles WHERE user_id = :u", u=ids["student"])
    assert [x["status"] for x in rows] == ["pending", "pending"]


def test_bulk_assign(env):
    c, ids = make_client("admin")
    a1, a2 = _article("A"), _article("B")
    ghost = str(uuid.uuid4())
    _assign(ids["student"], a1, "read")
    assert c.post(P + "/assignments/bulk", json={"article_ids": [a1]}).get_json() == {
        "error": "user_ids must be a non-empty array"}
    assert c.post(P + "/assignments/bulk", json={"user_ids": [ids["student"]]}).get_json() == {
        "error": "article_ids must be a non-empty array"}
    r = c.post(P + "/assignments/bulk", json={"user_ids": [ids["student"], ids["other"], ghost],
                                              "article_ids": [a1, a2, "junk"]})
    assert r.status_code == 201
    assert r.get_json() == {"assigned": 3, "skipped": 1, "invalid_users": [ghost],
                            "invalid_articles": ["junk"]}
    assert _exec("SELECT COUNT(*) AS n FROM user_articles")[0]["n"] == 4
    # The existing assignment kept its status.
    assert _exec("SELECT status::text AS s FROM user_articles WHERE user_id = :u AND article_id = :a",
                 u=ids["student"], a=a1)[0]["s"] == "read"


def test_assignments_by_user_and_remove(env):
    c, ids = make_client("admin")
    a1, a2 = _article("A", tags=["prp"]), _article("B")
    ua1 = _assign(ids["student"], a1, "read", read="2025-03-04", created="2025-03-01T10:00:00Z")
    ua2 = _assign(ids["student"], a2, created="2025-03-02T10:00:00Z")
    for u, rating in ((ids["student"], 4), (ids["other"], 5)):
        _exec("INSERT INTO article_ratings (user_id, article_id, rating) VALUES (:u, :a, :r)",
              u=u, a=a1, r=rating)
    r = c.get(f"{P}/assignments/user/{ids['student']}")
    assert r.status_code == 200
    d = r.get_json()
    assert d["user"] == {"id": ids["student"], "name": "Student User", "email": "student@example.org",
                         "role": "student", "year_started": 2024}
    assert [x["id"] for x in d["assignments"]] == [ua2, ua1]            # newest first
    first, second = d["assignments"]
    assert set(second) == {"id", "status", "read_date", "summary_date", "evaluation_date",
                           "assigned_at", "article"}
    assert second["read_date"] == "2025-03-04" and second["summary_date"] is None
    assert second["assigned_at"] == "2025-03-01T10:00:00.000Z"
    art = second["article"]
    assert art["id"] == a1 and art["title"] == "A" and art["tags"] == ["prp"] and art["avg_rating"] == 4.5
    assert "ratings" not in art and {"created_at", "updated_at", "is_milestone", "pdf_pages"} <= set(art)
    assert first["article"]["avg_rating"] is None
    assert c.get(f"{P}/assignments/user/{uuid.uuid4()}").status_code == 404

    r = c.delete(f"{P}/assignments/{ua1}")
    assert r.status_code == 200 and r.get_json() == {"success": True}
    r = c.delete(f"{P}/assignments/{ua1}")
    assert r.status_code == 404 and r.get_json() == {"error": "Assignment not found"}
    assert _exec("SELECT COUNT(*) AS n FROM user_articles")[0]["n"] == 1


# ── Dashboard ───────────────────────────────────────────────────────────────

def test_dashboard(env):
    c, ids = make_client("admin")
    today = dt.datetime.now(dt.timezone.utc).date()
    a1, a2, a3 = _article("A", milestone=True), _article("B"), _article("C")
    ua = _assign(ids["student"], a1, "evaluated", read=today, summary=today, evaluation=today)
    _evaluation(ua, 6)
    _evaluation(ua, 9)
    _assign(ids["student"], a2, "pending")
    _assign(ids["other"], a1, "read", read=today - dt.timedelta(days=1))
    _exec("INSERT INTO article_ratings (user_id, article_id, rating) VALUES (:u, :a, 4)",
          u=ids["student"], a=a1)

    r = c.get(P + "/admin/dashboard")
    assert r.status_code == 200
    d = r.get_json()
    assert set(d) == {"global_stats", "top_performers", "recent_activity_global", "articles_most_read",
                      "articles_least_read", "monthly_progress"}
    assert d["global_stats"] == {
        "total_users": 3, "total_students": 2, "total_admins": 1, "total_articles": 3,
        "total_milestones": 1, "total_reads": 2, "avg_completion_rate": 0.75,
        "avg_evaluation_score": 7.5}

    top = d["top_performers"]
    assert [t["name"] for t in top] == ["Student User", "Other User"]
    assert top[0] == {"user_id": ids["student"], "name": "Student User", "photo_url": None,
                      "articles_read": 2, "total_assigned": 3, "avg_score": 7.5, "completion_rate": 0.67}
    assert top[1]["avg_score"] is None and top[1]["completion_rate"] == 1

    acts = d["recent_activity_global"]
    assert len(acts) == 4
    assert {(e["user_name"], e["action"]) for e in acts[:3]} == {
        ("Student User", "read"), ("Student User", "summarized"), ("Student User", "evaluated")}
    assert acts[3] == {"user_name": "Other User", "user_photo": None, "article_id": a1,
                       "article_title": "A", "action": "read", "score": None,
                       "date": (today - dt.timedelta(days=1)).isoformat()}
    assert next(e for e in acts if e["action"] == "evaluated")["score"] == 9

    assert d["articles_most_read"] == [{"article_id": a1, "title": "A", "times_read": 2, "avg_rating": 4}]
    assert len(d["articles_least_read"]) == 3 and d["articles_least_read"][-1]["article_id"] == a1
    assert {x["article_id"] for x in d["articles_least_read"][:2]} == {a2, a3}

    months = d["monthly_progress"]
    assert len(months) == 12 and months[-1]["month"] == today.isoformat()[:7]
    assert sum(m["total_reads"] for m in months) == 2
    this = months[-1] if today.day > 1 else None
    if this:
        assert this == {"month": today.isoformat()[:7], "total_reads": 2, "total_evaluations": 2,
                        "avg_score": 7.5}
    assert months[0]["avg_score"] is None and months[0]["total_reads"] == 0

    # Cached for five minutes unless ?refresh=true.
    _article("D")
    cached = c.get(P + "/admin/dashboard").get_json()
    assert cached["_cached"] is True and cached["global_stats"]["total_articles"] == 3
    fresh = c.get(P + "/admin/dashboard?refresh=true").get_json()
    assert "_cached" not in fresh and fresh["global_stats"]["total_articles"] == 4


def test_dashboard_empty(env):
    c, _ = make_client("admin")
    d = c.get(P + "/admin/dashboard?refresh=true").get_json()
    assert d["global_stats"]["avg_completion_rate"] == 0 and d["global_stats"]["avg_evaluation_score"] == 0
    assert d["recent_activity_global"] == [] and d["articles_most_read"] == []
    assert len(d["top_performers"]) == 2 and d["top_performers"][0]["completion_rate"] == 0


# ── Admin user tools ────────────────────────────────────────────────────────

def test_detailed_stats(env):
    c, ids = make_client("admin")
    today = dt.datetime.now(dt.timezone.utc).date()
    yday = today - dt.timedelta(days=1)
    a1, a2, a3 = _article("A", tags=["prp", "cwd"]), _article("B", tags=["prp"]), _article("C", tags=["x"])
    ua1 = _assign(ids["student"], a1, "evaluated", read=yday, summary=yday, evaluation=today,
                  created=dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=3))
    _evaluation(ua1, 5, False)
    _evaluation(ua1, 8)
    _exec("INSERT INTO article_summaries (user_article_id, content) VALUES (:u, 'txt')", u=ua1)
    _assign(ids["student"], a2, "read", read=today)
    _assign(ids["student"], a3, "pending")

    r = c.get(f"{P}/admin/users/{ids['student']}/detailed-stats")
    assert r.status_code == 200
    d = r.get_json()
    assert set(d["user"]) == {"id", "name", "email", "photo_url", "year_started", "created_at"}
    assert d["stats"] == {
        "total_assigned": 3, "total_read": 2, "total_summarized": 1, "total_evaluated": 1,
        "avg_score": 6.5, "completion_rate": 0.67, "last_activity_date": today.isoformat(),
        "active_streak_days": 2,
        "favorite_topics": [{"tag": "prp", "count": 2}, {"tag": "cwd", "count": 1}]}
    hist = d["reading_history"]
    assert [h["read_date"] for h in hist] == [today.isoformat(), yday.isoformat()]
    assert hist[1]["article"] == {"id": a1, "title": "A", "authors": None, "year": 2020}
    assert hist[1]["summary_created"] is True and hist[1]["evaluation_score"] == 8
    assert hist[1]["time_to_complete_days"] in (2, 3)
    assert hist[0]["summary_created"] is False and hist[0]["evaluation_score"] is None
    perf = d["performance_over_time"]
    assert sum(p["articles_read"] for p in perf) == 2
    assert [p["month"] for p in perf] == sorted(p["month"] for p in perf)
    assert c.get(f"{P}/admin/users/{uuid.uuid4()}/detailed-stats").status_code == 404

    empty = c.get(f"{P}/admin/users/{ids['other']}/detailed-stats").get_json()
    assert empty["stats"]["completion_rate"] == 0 and empty["stats"]["avg_score"] is None
    assert empty["stats"]["last_activity_date"] is None and empty["reading_history"] == []


def test_export_csv(env):
    c, ids = make_client("admin")
    _exec("UPDATE users SET name = 'Stu \"S\" User', year_started = NULL WHERE id = :u", u=ids["student"])
    a1, a2 = _article("A"), _article("B")
    ua = _assign(ids["student"], a1, "evaluated")
    _evaluation(ua, 7)
    _evaluation(ua, 8)
    _assign(ids["student"], a2, "pending")
    r = c.get(P + "/admin/users/export")
    assert r.status_code == 200
    assert r.headers["Content-Type"] == "text/csv; charset=utf-8"
    today = dt.datetime.now(dt.timezone.utc).date().isoformat()
    assert r.headers["Content-Disposition"] == f'attachment; filename="prionread-users-{today}.csv"'
    lines = r.get_data(as_text=True).split("\n")
    assert lines[0] == ('"Name","Email","PhD Start Year","Total Assigned","Total Read",'
                        '"Total Evaluated","Avg Score","Completion Rate"')
    assert lines[1:] == ['"Other User","other@example.org",2024,0,0,0,"",0',
                         '"Stu ""S"" User","student@example.org","",2,1,1,7.5,0.5']


def test_reset_password(env):
    acc, mail = env
    c, ids = make_client("admin")
    acc.create_user({"username": "student", "email": "student@example.org", "password_hash": "OLD",
                     "must_change_pw": "false", "role": "reader"})
    r = c.post(f"{P}/admin/users/{ids['admin']}/reset-password", json={})
    assert r.status_code == 400
    assert r.get_json() == {"error": "Use /auth/change-password to update your own password"}
    assert c.post(f"{P}/admin/users/{uuid.uuid4()}/reset-password", json={}).status_code == 404

    r = c.post(f"{P}/admin/users/{ids['student']}/reset-password", json={"password": "chosen-pw"})
    assert r.status_code == 200 and r.get_json() == {"tempPassword": "chosen-pw", "email_sent": True}
    account = acc.get_user("student")
    assert account["password_hash"] == "H:chosen-pw" and account["must_change_pw"] == "true"
    row = _exec("SELECT password, admin_set_password FROM users WHERE id = :u", u=ids["student"])[0]
    assert row["password"] == "H:chosen-pw" and row["admin_set_password"] == "chosen-pw"
    kind, args = mail.sent[-1]
    assert kind == "send_password_reset_email" and args[0]["email"] == "student@example.org"
    assert args[1] == "chosen-pw"

    # No password given → generated; SMTP down → still 200; no account yet → created.
    mail.fail = True
    r = c.post(f"{P}/admin/users/{ids['other']}/reset-password")
    d = r.get_json()
    assert r.status_code == 200 and d["email_sent"] is False and len(d["tempPassword"]) == 10
    assert acc.get_user("other")["password_hash"] == "H:" + d["tempPassword"]
    assert acc.get_user("other")["email"] == "other@example.org"


def test_send_reminder(env):
    _, mail = env
    c, ids = make_client("admin")
    low, high = _article("Low", priority=1), _article("High", priority=5)
    _assign(ids["student"], low)
    _assign(ids["student"], high)
    ua = _assign(ids["student"], _article("Done"), "evaluated")
    _evaluation(ua, 9)
    r = c.post(f"{P}/admin/users/{ids['student']}/send-reminder", json={})
    assert r.status_code == 200 and r.get_json() == {"email_sent": True, "pending_articles": 2}
    kind, (user, stats, nxt) = mail.sent[-1]
    assert kind == "send_reminder_email"
    assert user == {"id": ids["student"], "name": "Student User", "email": "student@example.org"}
    assert stats == {"total_assigned": 3, "by_status": {"pending": 2, "read": 0, "summarized": 0, "evaluated": 1},
                     "total_read": 1, "total_evaluated": 1, "avg_score": 9, "total_evaluations": 1,
                     "total_passed": 1}
    assert [a["title"] for a in nxt] == ["High", "Low"]

    r = c.post(f"{P}/admin/users/{ids['student']}/send-reminder", json={"message": "  Hola  "})
    assert r.get_json()["email_sent"] is True
    assert mail.sent[-1][0] == "send_custom_email" and mail.sent[-1][1][1] == "Hola"
    mail.fail = True
    assert c.post(f"{P}/admin/users/{ids['student']}/send-reminder", json={}).get_json() == {
        "email_sent": False, "pending_articles": 2}
    assert c.post(f"{P}/admin/users/{uuid.uuid4()}/send-reminder", json={}).status_code == 404


def test_welcome_preview_and_send(env):
    acc, mail = env
    c, ids = make_client("admin")
    sid = ids["student"]
    acc.create_user({"username": "student", "email": "student@example.org", "password_hash": "OLD"})
    r = c.get(f"{P}/admin/users/{sid}/welcome-preview")
    assert r.get_json() == {"html": "<p>welcome Student User ejemplo-contraseña</p>"}
    r = c.get(f"{P}/admin/users/{uuid.uuid4()}/welcome-preview")
    assert r.status_code == 404 and r.get_json() == {"error": "Usuario no encontrado"}
    assert acc.get_user("student")["password_hash"] == "OLD"

    r = c.post(f"{P}/admin/users/{sid}/send-welcome")
    d = r.get_json()
    assert r.status_code == 200 and set(d) == {"ok", "welcome_email_sent_at", "tempPassword", "email_sent"}
    assert d["ok"] is True and d["email_sent"] is True and len(d["tempPassword"]) == 10
    assert d["welcome_email_sent_at"].endswith("Z")
    account = acc.get_user("student")
    assert account["password_hash"] == "H:" + d["tempPassword"] and account["must_change_pw"] == "true"
    row = _exec("SELECT admin_set_password, welcome_email_sent_at FROM users WHERE id = :u", u=sid)[0]
    assert row["admin_set_password"] == d["tempPassword"] and row["welcome_email_sent_at"] is not None
    assert mail.sent[-1][0] == "send_onboarding_email" and mail.sent[-1][1][1] == d["tempPassword"]

    mail.fail = True
    d = c.post(f"{P}/admin/users/{sid}/send-welcome").get_json()
    assert d["ok"] is True and d["email_sent"] is False and d["email_error"] == "smtp down"
    assert c.post(f"{P}/admin/users/{uuid.uuid4()}/send-welcome").status_code == 404


def test_bonus_intro(env):
    _, mail = env
    c, ids = make_client("admin")
    sid = ids["student"]
    assert c.get(f"{P}/admin/users/{sid}/bonus-intro-preview").get_json() == {
        "html": "<p>bonus Student User 200</p>"}
    assert c.get(f"{P}/admin/users/{sid}/bonus-intro-preview?minutes=90").get_json() == {
        "html": "<p>bonus Student User 90</p>"}
    assert c.get(f"{P}/admin/users/{uuid.uuid4()}/bonus-intro-preview").status_code == 404

    r = c.post(f"{P}/admin/users/{sid}/send-bonus-intro", json={"minutes": 150})
    assert r.status_code == 200 and r.get_json() == {"ok": True, "minutes": 150, "email_sent": True}
    assert mail.sent[-1][0] == "send_bonus_intro_email" and mail.sent[-1][1][1] == 150
    mail.fail = True
    r = c.post(f"{P}/admin/users/{sid}/send-bonus-intro", json={})
    assert r.get_json() == {"ok": True, "minutes": 200, "email_sent": False, "email_error": "smtp down"}
    rows = _exec("SELECT minutes_earned, pages, article_id, note, notified_at FROM bonus_credits "
                 "WHERE user_id = :u", u=sid)
    assert len(rows) == 1                                   # second send updated the same gift credit
    assert rows[0]["minutes_earned"] == 200 and rows[0]["pages"] == 0 and rows[0]["article_id"] is None
    assert rows[0]["note"] == "Bono de bienvenida PrionBonus" and rows[0]["notified_at"] is not None
    r = c.post(f"{P}/admin/users/{uuid.uuid4()}/send-bonus-intro", json={})
    assert r.status_code == 404 and r.get_json() == {"error": "Usuario no encontrado"}
