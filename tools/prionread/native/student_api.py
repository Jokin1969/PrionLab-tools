"""The student side of PrionRead — replaces, with the same URLs and JSON:

  controllers/studentController.js    /api/my-articles/...
  controllers/dashboardController.js  /api/my-dashboard
  controllers/ratingController.js     /api/articles/<articleId>/ratings and .../rate
  utils/recommendationEngine.js       generate_recommendations()
  articleController._prionvaultMap    prionvault_map()
"""
from __future__ import annotations

import datetime as _dt
import json
import logging
import math

from flask import jsonify, request
from sqlalchemy import text as sql_text

from .. import prionread_bp
from . import ai
from .bonus_api import guard, js_parse_int, with_timestamps
from .core import ARTICLE_COLS, db_session, iso, jerr, new_id, pr_auth, row_json, user_id

logger = logging.getLogger(__name__)

VALID_STATUSES = ("pending", "read", "summarized", "evaluated")
# Status progression order — a status can only advance, never regress
STATUS_ORDER = ("pending", "read", "summarized", "evaluated")
_SORT_SQL = {"priority": "a.priority", "year": "a.year", "title": "a.title", "created_at": "ua.created_at"}

AI_HTTP_STATUS = {"NOT_CONFIGURED": 503, "INVALID_KEY": 503, "RATE_LIMITED": 429,
                  "UPSTREAM_ERROR": 502, "EMPTY_RESPONSE": 502}

HOURS_PER_ARTICLE = 3
ACTIVITY_LIMIT = 10
RECOMMENDED_LIMIT = 8

_UA_COLS = "id, user_id, article_id, status, read_date, summary_date, evaluation_date, updated_at"
_SUMMARY_COLS = "id, user_article_id, content, is_ai_generated, created_at, updated_at"
_RATING_COLS = "id, user_id, article_id, rating, comment, created_at, updated_at"
_NOT_ASSIGNED = "Article not assigned to you"


# ─── Shared helpers ──────────────────────────────────────────────────────────

def _today() -> _dt.date:
    return _dt.datetime.now(_dt.timezone.utc).date()


def _js_round(x: float) -> int:
    """JavaScript's Math.round (halves go up)."""
    return math.floor(x + 0.5)


def _round2(x: float) -> float:
    return _js_round(x * 100) / 100


def _status_rank(status) -> int:
    return STATUS_ORDER.index(status) if status in STATUS_ORDER else -1


def _strict_eq(a, b) -> bool:
    """JavaScript's === for JSON values (true is not 1)."""
    if isinstance(a, bool) or isinstance(b, bool):
        return isinstance(a, bool) and isinstance(b, bool) and a == b
    if isinstance(a, (int, float)) and isinstance(b, (int, float)):
        return a == b
    return type(a) is type(b) and not isinstance(a, (list, dict)) and a == b


def _avg_rating(ratings: list):
    if not ratings:
        return None
    return _round2(sum(ratings) / len(ratings))


def prionvault_map(ids) -> dict:
    """{article_id: bool} — True if the article is in the PrionVault pipeline.
    Empty when the PrionVault columns are not there (as in Node)."""
    ids = [str(i) for i in ids if i]
    if not ids:
        return {}
    s = db_session()
    try:
        rows = s.execute(sql_text(
            "SELECT id, (pdf_md5 IS NOT NULL OR extraction_status IS NOT NULL) AS in_pv "
            "FROM articles WHERE id = ANY(CAST(:ids AS uuid[]))"), {"ids": ids}).all()
        return {str(r[0]): bool(r[1]) for r in rows}
    except Exception:
        return {}
    finally:
        s.close()


def _articles_by_id(s, ids) -> dict:
    """{id: article as Article.toJSON() gave it}."""
    ids = list({str(i) for i in ids if i})
    if not ids:
        return {}
    rows = s.execute(sql_text(f"SELECT {ARTICLE_COLS} FROM articles WHERE id = ANY(CAST(:ids AS uuid[]))"),
                     {"ids": ids}).mappings().all()
    return {str(r["id"]): with_timestamps(row_json(r)) for r in rows}


def _ratings_by_article(s, ids) -> dict:
    """{article_id: [(rating, user_id), ...]}."""
    ids = list({str(i) for i in ids if i})
    out: dict = {}
    if not ids:
        return out
    for r in s.execute(sql_text("SELECT article_id, rating, user_id FROM article_ratings "
                                "WHERE article_id = ANY(CAST(:ids AS uuid[]))"), {"ids": ids}):
        out.setdefault(str(r[0]), []).append((r[1], str(r[2])))
    return out


def _find_ua(s, uid: str, article_id: str):
    """The caller's assignment row for the article, or None."""
    return s.execute(sql_text(f"SELECT {_UA_COLS} FROM user_articles "
                              "WHERE user_id = CAST(:u AS uuid) AND article_id = CAST(:a AS uuid) LIMIT 1"),
                     {"u": uid, "a": article_id}).mappings().first()


def _find_article(s, article_id):
    return s.execute(sql_text("SELECT id, title, authors, year, journal, abstract FROM articles "
                              "WHERE id = :a"), {"a": article_id}).mappings().first()


def _latest_evaluation(s, ua_id):
    return s.execute(sql_text("SELECT id, questions, answers, score, passed, created_at FROM evaluations "
                              "WHERE user_article_id = :ua ORDER BY created_at DESC LIMIT 1"),
                     {"ua": ua_id}).mappings().first()


def _has_rating(s, uid: str, article_id: str) -> bool:
    return s.execute(sql_text("SELECT 1 FROM article_ratings WHERE user_id = CAST(:u AS uuid) "
                              "AND article_id = CAST(:a AS uuid) LIMIT 1"),
                     {"u": uid, "a": article_id}).first() is not None


def _format_user_article(ua, article, ratings: list) -> dict:
    uid = str(ua["user_id"])
    return {
        "assignment": {
            "id": iso(ua["id"]),
            "status": ua["status"],
            "read_date": iso(ua["read_date"]),
            "summary_date": iso(ua["summary_date"]),
            "evaluation_date": iso(ua["evaluation_date"]),
            "has_user_rating": any(u == uid for _r, u in ratings),
            "updated_at": iso(ua["updated_at"]),
        },
        "article": {**article, "avg_rating": _avg_rating([r for r, _u in ratings])} if article else None,
    }


_ADVANCE_SQL = {
    "evaluated": "UPDATE user_articles SET status = 'evaluated', read_date = :rd, updated_at = now() WHERE id = :id",
    "summarized": "UPDATE user_articles SET status = 'summarized', read_date = :rd, updated_at = now() WHERE id = :id",
}


def _award_bonus(uid: str, article_id: str) -> None:
    """Never lets a bonus problem break the request (Node: fire-and-forget)."""
    try:
        from .bonus_api import award_bonus_credit
        award_bonus_credit(uid, str(article_id))
    except Exception:
        logger.exception("[bonus] awardBonusCredit failed")


def _advance_status(s, ua_id, status: str, read_date, summarized_too: bool,
                    has_summary, has_evaluation, has_rating: bool) -> bool:
    """Advance the assignment to the status its completed phases allow —
    never backwards. Returns True when it has just become 'evaluated'."""
    if has_summary and has_evaluation and has_rating:
        target = "evaluated"
    elif has_summary and summarized_too:
        target = "summarized"
    else:
        return False
    if _status_rank(status) >= _status_rank(target):
        return False
    s.execute(sql_text(_ADVANCE_SQL[target]), {"rd": read_date or _today(), "id": ua_id})
    return target == "evaluated"


# ─── GET /api/my-articles ────────────────────────────────────────────────────

@prionread_bp.route("/api/my-articles", methods=["GET"])
@prionread_bp.route("/api/my-articles/", methods=["GET"])
@pr_auth
@guard
def student_my_articles():
    status = request.args.get("status")
    if status and status not in VALID_STATUSES:
        return jerr(f"status must be one of: {', '.join(VALID_STATUSES)}", 400)
    direction = "DESC" if (request.args.get("order") or "").upper() == "DESC" else "ASC"
    order_col = _SORT_SQL.get(request.args.get("sort_by"), _SORT_SQL["priority"])   # whitelisted
    sql = (f"SELECT {', '.join('ua.' + c for c in _UA_COLS.split(', '))} FROM user_articles ua "
           "JOIN articles a ON a.id = ua.article_id WHERE ua.user_id = CAST(:u AS uuid)")
    params = {"u": user_id()}
    if status:
        sql += " AND ua.status::text = :st"
        params["st"] = status
    sql += f" ORDER BY {order_col} {direction}"
    s = db_session()
    try:
        uas = s.execute(sql_text(sql), params).mappings().all()
        ids = [ua["article_id"] for ua in uas]
        articles, ratings = _articles_by_id(s, ids), _ratings_by_article(s, ids)
    finally:
        s.close()
    pv = prionvault_map(ids)
    out = []
    for ua in uas:
        aid = str(ua["article_id"])
        f = _format_user_article(ua, articles.get(aid), ratings.get(aid, []))
        if f["article"]:
            f["article"]["in_prionvault"] = pv.get(aid, False)
        out.append(f)
    return jsonify({"articles": out})


# ─── GET /api/my-articles/:articleId ─────────────────────────────────────────

@prionread_bp.route("/api/my-articles/<article_id>", methods=["GET"])
@pr_auth
@guard
def student_my_article_detail(article_id):
    s = db_session()
    try:
        ua = _find_ua(s, user_id(), article_id)
        if not ua:
            return jerr(_NOT_ASSIGNED, 404)
        aid = str(ua["article_id"])
        return jsonify(_format_user_article(ua, _articles_by_id(s, [aid]).get(aid),
                                            _ratings_by_article(s, [aid]).get(aid, [])))
    finally:
        s.close()


# ─── PUT /api/my-articles/:articleId/mark-as-read ────────────────────────────

@prionread_bp.route("/api/my-articles/<article_id>/mark-as-read", methods=["PUT"])
@pr_auth
@guard
def student_mark_as_read(article_id):
    s = db_session()
    try:
        ua = _find_ua(s, user_id(), article_id)
        if not ua:
            return jerr(_NOT_ASSIGNED, 404)
        if ua["status"] != "pending":
            return jsonify({"updated": False, "current_status": ua["status"]})
        s.execute(sql_text("UPDATE user_articles SET status = 'read', read_date = :d, updated_at = now() "
                           "WHERE id = :id"), {"d": _today(), "id": ua["id"]})
        s.commit()
        return jsonify({"updated": True, "current_status": "read"})
    finally:
        s.close()


# ─── PUT /api/my-articles/:articleId/unmark-as-read ──────────────────────────

@prionread_bp.route("/api/my-articles/<article_id>/unmark-as-read", methods=["PUT"])
@pr_auth
@guard
def student_unmark_as_read(article_id):
    s = db_session()
    try:
        ua = _find_ua(s, user_id(), article_id)
        if not ua:
            return jerr(_NOT_ASSIGNED, 404)
        # Delete all progress data for this assignment
        s.execute(sql_text("DELETE FROM article_ratings WHERE user_id = :u AND article_id = :a"),
                  {"u": ua["user_id"], "a": ua["article_id"]})
        s.execute(sql_text("DELETE FROM evaluations WHERE user_article_id = :ua"), {"ua": ua["id"]})
        s.execute(sql_text("DELETE FROM article_summaries WHERE user_article_id = :ua"), {"ua": ua["id"]})
        s.execute(sql_text("UPDATE user_articles SET status = 'pending', read_date = NULL, summary_date = NULL, "
                           "evaluation_date = NULL, updated_at = now() WHERE id = :id"), {"id": ua["id"]})
        s.commit()
        return jsonify({"updated": True, "current_status": "pending"})
    finally:
        s.close()


# ─── POST /api/my-articles/:articleId/summary ────────────────────────────────

@prionread_bp.route("/api/my-articles/<article_id>/summary", methods=["POST"])
@pr_auth
@guard
def student_save_summary(article_id):
    data = request.get_json(silent=True) or {}
    content = data.get("content")
    is_ai = bool(data.get("is_ai_generated", False))
    if not content or not isinstance(content, str) or len(content.strip()) < 50:
        return jerr("Summary content must be at least 50 characters", 400)
    content = content.strip()
    uid = user_id()
    s = db_session()
    try:
        ua = _find_ua(s, uid, article_id)
        if not ua:
            return jerr(_NOT_ASSIGNED, 404)
        # Upsert: one summary per user-article pair
        summary = s.execute(sql_text(f"SELECT {_SUMMARY_COLS} FROM article_summaries "
                                     "WHERE user_article_id = :ua LIMIT 1"), {"ua": ua["id"]}).mappings().first()
        if not summary:
            summary = s.execute(sql_text(
                "INSERT INTO article_summaries (id, user_article_id, content, is_ai_generated, created_at, updated_at) "
                f"VALUES (CAST(:id AS uuid), :ua, :c, :ai, now(), now()) RETURNING {_SUMMARY_COLS}"),
                {"id": new_id(), "ua": ua["id"], "c": content, "ai": is_ai}).mappings().first()
        elif summary["content"] != content:
            summary = s.execute(sql_text(
                "UPDATE article_summaries SET content = :c, is_ai_generated = :ai, updated_at = now() "
                f"WHERE id = :id RETURNING {_SUMMARY_COLS}"),
                {"c": content, "ai": is_ai, "id": summary["id"]}).mappings().first()
        # Record when the summary was first saved
        summary_date = ua["summary_date"]
        if not summary_date:
            summary_date = _today()
            s.execute(sql_text("UPDATE user_articles SET summary_date = :d, updated_at = now() WHERE id = :id"),
                      {"d": summary_date, "id": ua["id"]})
        # Advance status based on what phases are now complete
        completed = _advance_status(s, ua["id"], ua["status"], ua["read_date"], True, summary_date,
                                    ua["evaluation_date"], _has_rating(s, uid, article_id))
        s.commit()
        body = {"summary": with_timestamps(row_json(summary))}
    finally:
        s.close()
    if completed:
        _award_bonus(uid, article_id)
    return jsonify(body), 201


# ─── GET /api/my-articles/:articleId/summary ─────────────────────────────────

@prionread_bp.route("/api/my-articles/<article_id>/summary", methods=["GET"])
@pr_auth
@guard
def student_get_summary(article_id):
    s = db_session()
    try:
        ua = _find_ua(s, user_id(), article_id)
        if not ua:
            return jerr(_NOT_ASSIGNED, 404)
        summary = s.execute(sql_text(f"SELECT {_SUMMARY_COLS} FROM article_summaries "
                                     "WHERE user_article_id = :ua LIMIT 1"), {"ua": ua["id"]}).mappings().first()
        if not summary:
            return jerr("No summary found for this article", 404)
        return jsonify({"summary": with_timestamps(row_json(summary))})
    finally:
        s.close()


# ─── POST /api/my-articles/:articleId/generate-ai-summary ────────────────────

def _article_for_ai(article) -> dict:
    return {k: article[k] for k in ("title", "authors", "year", "journal", "abstract")}


def _ai_failure(exc: "ai.AIError"):
    return jerr(exc.message, AI_HTTP_STATUS.get(exc.code, 500))


@prionread_bp.route("/api/my-articles/<article_id>/generate-ai-summary", methods=["POST"])
@pr_auth
@guard
def student_generate_ai_summary(article_id):
    s = db_session()
    try:
        ua = _find_ua(s, user_id(), article_id)
        if not ua:
            return jerr(_NOT_ASSIGNED, 404)
        article = _find_article(s, ua["article_id"])
    finally:
        s.close()
    if not article:
        return jerr("Article data not found", 404)
    if not article["abstract"] and not article["title"]:
        return jerr("Article has insufficient data for AI summary (no title or abstract)", 422)
    try:
        ai_summary = ai.generate_summary(_article_for_ai(article))
    except ai.AIError as exc:
        return _ai_failure(exc)
    # Returned without saving — the student decides whether to keep it
    return jsonify({"ai_summary": ai_summary})


# ─── POST /api/my-articles/:articleId/generate-evaluation ────────────────────

def _questions_for_client(questions) -> list:
    """Never expose `correct` to the client."""
    return [{"question": q.get("question"), "options": q.get("options")} for q in questions]


@prionread_bp.route("/api/my-articles/<article_id>/generate-evaluation", methods=["POST"])
@pr_auth
@guard
def student_generate_evaluation(article_id):
    s = db_session()
    try:
        ua = _find_ua(s, user_id(), article_id)
        if not ua:
            return jerr(_NOT_ASSIGNED, 404)
        article = _find_article(s, ua["article_id"])
        if not article:
            return jerr("Article data not found", 404)
        # If an evaluation already exists, reuse its questions so the student
        # sees the same test and can review / improve their answers.
        existing = _latest_evaluation(s, ua["id"])
    finally:
        s.close()
    if existing:
        return jsonify({"questions": _questions_for_client(existing["questions"]),
                        "previous_answers": existing["answers"]})
    if not article["abstract"] and not article["title"]:
        return jerr("Article has insufficient data for evaluation generation", 422)
    try:
        questions = ai.generate_evaluation(_article_for_ai(article))
    except ai.AIError as exc:
        return _ai_failure(exc)
    s = db_session()
    try:
        s.execute(sql_text("INSERT INTO evaluations (id, user_article_id, questions, answers, created_at) "
                           "VALUES (CAST(:id AS uuid), :ua, CAST(:q AS jsonb), CAST('[]' AS jsonb), now())"),
                  {"id": new_id(), "ua": ua["id"], "q": json.dumps(questions)})
        s.commit()
    finally:
        s.close()
    return jsonify({"questions": _questions_for_client(questions), "previous_answers": []})


# ─── POST /api/my-articles/:articleId/submit-evaluation ──────────────────────

def _count_correct(answers, questions) -> int:
    return sum(1 for i, ans in enumerate(answers)
               if i < len(questions) and _strict_eq(ans, questions[i].get("correct")))


@prionread_bp.route("/api/my-articles/<article_id>/submit-evaluation", methods=["POST"])
@pr_auth
@guard
def student_submit_evaluation(article_id):
    answers = (request.get_json(silent=True) or {}).get("answers")
    if not isinstance(answers, list):
        return jerr("answers must be an array", 400)
    uid = user_id()
    s = db_session()
    try:
        ua = _find_ua(s, uid, article_id)
        if not ua:
            return jerr(_NOT_ASSIGNED, 404)
        evaluation = _latest_evaluation(s, ua["id"])
        if not evaluation:
            return jerr("No evaluation generated yet", 404)
        questions = evaluation["questions"]
        if len(answers) != len(questions):
            return jerr(f"Expected {len(questions)} answers, received {len(answers)}", 400)
        correct = _count_correct(answers, questions)
        score = _round2(correct / len(questions) * 10)
        passed = score >= 5
        s.execute(sql_text("UPDATE evaluations SET answers = CAST(:a AS jsonb), score = :sc, passed = :p "
                           "WHERE id = :id"),
                  {"a": json.dumps(answers), "sc": score, "p": passed, "id": evaluation["id"]})
        # Record when the evaluation was first completed
        evaluation_date = ua["evaluation_date"]
        if not evaluation_date:
            evaluation_date = _today()
            s.execute(sql_text("UPDATE user_articles SET evaluation_date = :d, updated_at = now() WHERE id = :id"),
                      {"d": evaluation_date, "id": ua["id"]})
        completed = _advance_status(s, ua["id"], ua["status"], ua["read_date"], False, ua["summary_date"],
                                    evaluation_date, _has_rating(s, uid, article_id))
        s.commit()
    finally:
        s.close()
    if completed:
        _award_bonus(uid, article_id)
    return jsonify({"score": score, "passed": passed, "correct": correct, "total": len(questions)})


# ─── GET /api/my-articles/:articleId/evaluation ──────────────────────────────

@prionread_bp.route("/api/my-articles/<article_id>/evaluation", methods=["GET"])
@pr_auth
@guard
def student_get_evaluation(article_id):
    s = db_session()
    try:
        ua = _find_ua(s, user_id(), article_id)
        if not ua:
            return jerr(_NOT_ASSIGNED, 404)
        ev = _latest_evaluation(s, ua["id"])
    finally:
        s.close()
    if not ev or ev["score"] is None:
        return jerr("No submitted evaluation found", 404)
    return jsonify({"evaluation": {
        "id": iso(ev["id"]),
        "score": ev["score"],
        "passed": ev["passed"],
        "correct": _count_correct(ev["answers"] or [], ev["questions"]),
        "total": len(ev["questions"]),
        "created_at": iso(ev["created_at"]),
    }})


# ═══ Ratings: /api/articles/:articleId/ratings and /api/articles/:articleId/rate ═══

def _rating_routes(methods):
    def deco(f):
        for tail in ("ratings", "rate"):
            for slash in ("", "/"):
                prionread_bp.add_url_rule(f"/api/articles/<article_id>/{tail}{slash}",
                                          endpoint=f"{f.__name__}_{tail}{'_s' if slash else ''}",
                                          view_func=f, methods=methods)
        return f
    return deco


@_rating_routes(["POST"])
@pr_auth
@guard
def student_rate_article(article_id):
    data = request.get_json(silent=True) or {}
    rating, comment = data.get("rating"), data.get("comment")
    r = js_parse_int(rating)
    if not rating or r is None or r < 1 or r > 5:
        return jerr("rating must be an integer between 1 and 5", 400)
    if comment is not None and (not isinstance(comment, str) or len(comment) > 500):
        return jerr("comment must be a string of at most 500 characters", 400)
    clean = (comment.strip() or None) if comment is not None else None
    uid = user_id()
    s = db_session()
    try:
        if not s.execute(sql_text("SELECT 1 FROM articles WHERE id = CAST(:a AS uuid)"), {"a": article_id}).first():
            return jerr("Article not found", 404)
        ids = {"u": uid, "a": article_id}
        existing = s.execute(sql_text("SELECT id, comment FROM article_ratings WHERE user_id = CAST(:u AS uuid) "
                                      "AND article_id = CAST(:a AS uuid) LIMIT 1"), ids).mappings().first()
        created = existing is None
        if created:
            row = s.execute(sql_text(
                "INSERT INTO article_ratings (id, user_id, article_id, rating, comment, created_at, updated_at) "
                "VALUES (CAST(:id AS uuid), CAST(:u AS uuid), CAST(:a AS uuid), :r, :c, now(), now()) "
                f"RETURNING {_RATING_COLS}"), {**ids, "id": new_id(), "r": r, "c": clean}).mappings().first()
        else:
            # an absent `comment` keeps the stored one; an explicit null clears it
            new_comment = clean if "comment" in data else existing["comment"]
            row = s.execute(sql_text("UPDATE article_ratings SET rating = :r, comment = :c, updated_at = now() "
                                     f"WHERE id = :id RETURNING {_RATING_COLS}"),
                            {"r": r, "c": new_comment, "id": existing["id"]}).mappings().first()
        # Advance status once the student has completed all steps:
        # summary saved + evaluation done + this rating saved → evaluated.
        completed = False
        ua = _find_ua(s, uid, article_id)
        if ua:
            completed = _advance_status(s, ua["id"], ua["status"], ua["read_date"], True,
                                        ua["summary_date"], ua["evaluation_date"], True)
        s.commit()
        body = {"rating": with_timestamps(row_json(row))}
    finally:
        s.close()
    if completed:
        _award_bonus(uid, article_id)
    return jsonify(body), (201 if created else 200)


@_rating_routes(["GET"])
@pr_auth
@guard
def student_get_ratings(article_id):
    s = db_session()
    try:
        if not s.execute(sql_text("SELECT 1 FROM articles WHERE id = CAST(:a AS uuid)"), {"a": article_id}).first():
            return jerr("Article not found", 404)
        rows = s.execute(sql_text(
            f"SELECT {', '.join('r.' + c for c in _RATING_COLS.split(', '))}, "
            "u.id AS u_id, u.name AS u_name, u.photo_url AS u_photo "
            "FROM article_ratings r LEFT JOIN users u ON u.id = r.user_id "
            "WHERE r.article_id = CAST(:a AS uuid) ORDER BY r.created_at DESC"), {"a": article_id}).mappings().all()
    finally:
        s.close()
    ratings = []
    for r in rows:
        d = with_timestamps(row_json(r, drop=("u_id", "u_name", "u_photo")))
        d["user"] = {"id": iso(r["u_id"]), "name": r["u_name"], "photo_url": r["u_photo"]} if r["u_id"] else None
        ratings.append(d)
    return jsonify({"ratings": ratings, "avg_rating": _avg_rating([r["rating"] for r in ratings]),
                    "total": len(ratings)})


@_rating_routes(["DELETE"])
@pr_auth
@guard
def student_delete_rating(article_id):
    s = db_session()
    try:
        gone = s.execute(sql_text("DELETE FROM article_ratings WHERE user_id = CAST(:u AS uuid) "
                                  "AND article_id = CAST(:a AS uuid) RETURNING id"),
                         {"u": user_id(), "a": article_id}).first()
        s.commit()
    finally:
        s.close()
    if not gone:
        return jerr("You have not rated this article", 404)
    return jsonify({"success": True})


# ═══ Recommendations (utils/recommendationEngine.js) ═════════════════════════

def generate_recommendations(uid: str, limit: int = 10) -> list:
    """Pending articles of the user, best first. Scoring weights:
      +40   is_milestone
      +5×   priority (1-5)
      +0-10 tag gap (low coverage → more points)
      +0-15 avg rating (×3, max 5 stars)
      +0-5  recency (articles ≤5 years old)
    Each item is the article plus `recommendation_score`."""
    s = db_session()
    try:
        uas = s.execute(sql_text("SELECT article_id, status FROM user_articles WHERE user_id = CAST(:u AS uuid)"),
                        {"u": uid}).mappings().all()
        articles = _articles_by_id(s, [ua["article_id"] for ua in uas])
        pending = [articles[str(ua["article_id"])] for ua in uas
                   if ua["status"] == "pending" and str(ua["article_id"]) in articles]
        if not pending:
            return []
        ratings = _ratings_by_article(s, [a["id"] for a in pending])
    finally:
        s.close()

    read_tags: dict = {}                      # tag frequency among the articles already read
    for ua in uas:
        art = articles.get(str(ua["article_id"]))
        if ua["status"] != "pending" and art:
            for tag in art.get("tags") or []:
                read_tags[tag] = read_tags.get(tag, 0) + 1

    current_year = _today().year
    scored = []
    for art in pending:
        score = 40 if art.get("is_milestone") else 0
        score += (art.get("priority") or 1) * 5
        tags = art.get("tags") or []
        if tags:
            score += max(0, 10 - sum(read_tags.get(t, 0) for t in tags) / len(tags))
        values = [r for r, _u in ratings.get(art["id"], [])]
        if values:
            score += sum(values) / len(values) * 3
        score += max(0, 5 - (current_year - (art.get("year") or current_year)))
        scored.append({**art, "recommendation_score": score})
    scored.sort(key=lambda a: a["recommendation_score"], reverse=True)
    return scored[:limit]


# ═══ GET /api/my-dashboard ═══════════════════════════════════════════════════

def _fetch_user_articles(uid: str) -> list:
    """The user's assignments with article title, evaluations and own rating —
    powers stats, recent_activity, progress_by_month and streak."""
    s = db_session()
    try:
        rows = s.execute(sql_text(
            "SELECT ua.id, ua.article_id, ua.status, ua.read_date, ua.summary_date, ua.evaluation_date, "
            "a.title AS article_title, r.rating AS user_rating "
            "FROM user_articles ua LEFT JOIN articles a ON a.id = ua.article_id "
            "LEFT JOIN article_ratings r ON r.article_id = ua.article_id AND r.user_id = ua.user_id "
            "WHERE ua.user_id = CAST(:u AS uuid)"), {"u": uid}).mappings().all()
        out = [dict(r, evaluations=[]) for r in rows]
        by_id = {str(r["id"]): r for r in out}
        if by_id:
            for ev in s.execute(sql_text("SELECT user_article_id, score FROM evaluations "
                                         "WHERE user_article_id = ANY(CAST(:ids AS uuid[]))"),
                                {"ids": list(by_id)}):
                by_id[str(ev[0])]["evaluations"].append(ev[1])
        return out
    finally:
        s.close()


def _lab_comparison(uid: str) -> dict:
    """Lab-wide completion rates, to give a student their relative rank.
    Only aggregate figures — no individual user data is exposed."""
    s = db_session()
    try:
        rows = s.execute(sql_text(
            "SELECT ua.user_id, COUNT(*) AS total, COUNT(*) FILTER (WHERE ua.status = 'evaluated') AS evaluated "
            "FROM user_articles ua JOIN users u ON u.id = ua.user_id "
            "WHERE u.role = 'student' GROUP BY ua.user_id")).all()
    finally:
        s.close()
    rates = [(str(r[0]), _js_round(r[2] / r[1] * 100) if r[1] > 0 else 0) for r in rows]
    rates.sort(key=lambda x: x[1], reverse=True)
    n = len(rates)
    rank = next((i + 1 for i, (u, _rate) in enumerate(rates) if u == uid), None)
    return {
        "rank": rank,
        "total_students": n,
        "my_completion_rate": rates[rank - 1][1] if rank else 0,
        "avg_lab_completion_rate": _js_round(sum(rate for _u, rate in rates) / n) if n > 0 else 0,
        # (a user outside the ranking counts as rank 0 here, as `null - 1` did in JS)
        "percentile": _js_round((1 - ((rank or 0) - 1) / (n - 1)) * 100) if n > 1 else 100,
    }


def _build_stats(uas: list) -> dict:
    counts = {"pending": 0, "read": 0, "summarized": 0, "evaluated": 0}
    scores = []
    for ua in uas:
        counts[ua["status"]] = counts.get(ua["status"], 0) + 1
        # Scores are only counted for status='read' — kept exactly as the Node dashboard did.
        if ua["status"] == "read":
            scores += [sc for sc in ua["evaluations"] if sc is not None]
    total = sum(counts.values())
    return {"total_assigned": total, **counts,
            "avg_score": _round2(sum(scores) / len(scores)) if scores else None,
            "total_evaluations": len(scores),
            "total_hours_estimated": total * HOURS_PER_ARTICLE}


def _build_recent_activity(uas: list) -> list:
    events = []
    for ua in uas:
        title = ua["article_title"] or "Unknown article"
        aid = iso(ua["article_id"]) if ua["article_title"] is not None else None
        if ua["read_date"]:
            events.append({"type": "read", "article_id": aid, "article_title": title,
                           "date": iso(ua["read_date"]), "user_rating": ua["user_rating"]})
        if ua["summary_date"]:
            events.append({"type": "summarized", "article_id": aid, "article_title": title,
                           "date": iso(ua["summary_date"])})
        if ua["evaluation_date"]:
            # The best score among all the evaluations of this article
            scores = [sc for sc in ua["evaluations"] if sc is not None]
            events.append({"type": "evaluated", "article_id": aid, "article_title": title,
                           "score": max(scores) if scores else None, "date": iso(ua["evaluation_date"])})
    events.sort(key=lambda e: e["date"], reverse=True)
    return events[:ACTIVITY_LIMIT]


def _build_progress_by_month(uas: list) -> list:
    months: dict = {}
    for field, key in (("read_date", "read"), ("summary_date", "summarized"), ("evaluation_date", "evaluated")):
        for ua in uas:
            if not ua[field]:
                continue
            month = iso(ua[field])[:7]            # YYYY-MM
            months.setdefault(month, {"month": month, "read": 0, "summarized": 0, "evaluated": 0})[key] += 1
    return sorted(months.values(), key=lambda m: m["month"])


def _calculate_streak(uas: list) -> int:
    """Consecutive days of activity ending today or yesterday."""
    active = {ua[f] for ua in uas for f in ("read_date", "summary_date", "evaluation_date") if ua[f]}
    today = _today()
    cursor = today if today in active else today - _dt.timedelta(days=1)
    streak = 0
    while cursor in active:
        streak += 1
        cursor -= _dt.timedelta(days=1)
    return streak


@prionread_bp.route("/api/my-dashboard", methods=["GET"])
@prionread_bp.route("/api/my-dashboard/", methods=["GET"])
@pr_auth
@guard
def student_dashboard():
    uid = user_id()
    uas = _fetch_user_articles(uid)
    return jsonify({
        "stats": {**_build_stats(uas), "streak": _calculate_streak(uas)},
        "recent_activity": _build_recent_activity(uas),
        "next_recommended": generate_recommendations(uid, RECOMMENDED_LIMIT),
        "progress_by_month": _build_progress_by_month(uas),
        "lab_comparison": _lab_comparison(uid),
    })
