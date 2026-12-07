"""PrionBonus — replaces prionread/backend/controllers/bonusController.js.

  GET    /api/my-bonus                       (student)
  GET    /api/admin/bonus                    (admin)
  GET    /api/admin/bonus/<userId>           (admin)
  POST   /api/admin/bonus/allocations        (admin)
  DELETE /api/admin/bonus/allocations/<id>   (admin)

`award_bonus_credit(user_id, article_id)` is the helper the student routes
(and the admin "fix statuses" route) call when an article is completed.
"""
from __future__ import annotations

import logging
import re
import threading
from functools import wraps

from flask import jsonify, request
from sqlalchemy import text as sql_text

from .. import prionread_bp
from .core import db_session, iso, jerr, new_id, pr_admin, pr_auth, row_json, user_id

logger = logging.getLogger(__name__)

MINUTES_PER_PAGE = 5
DEFAULT_PAGES = 10
DEBT_THRESHOLD = -120

_CREDIT_COLS = "id, user_id, article_id, pages, minutes_earned, note, notified_at, created_at, updated_at"
_ALLOC_COLS = "id, user_id, task_type, description, minutes, created_by, created_at, updated_at"
_INT = re.compile(r"^\s*[+-]?\d+")


# ── Small shared helpers (also used by student_api) ─────────────────────────

def js_parse_int(value):
    """JavaScript's parseInt(value, 10); None where JS gives NaN."""
    if isinstance(value, bool) or value is None:
        return None
    m = _INT.match(str(value))
    return int(m.group(0)) if m else None


def with_timestamps(d):
    """Sequelize's toJSON() spells the timestamps createdAt / updatedAt; the
    UI reads created_at in places. Carry both spellings."""
    if d is None:
        return None
    if "created_at" in d:
        d["createdAt"] = d["created_at"]
    if "updated_at" in d:
        d["updatedAt"] = d["updated_at"]
    return d


def guard(f):
    """The Node controllers' catch-all: any failure → 500 Internal server error."""
    @wraps(f)
    def wrapper(*a, **kw):
        try:
            return f(*a, **kw)
        except Exception:
            logger.exception("[prionread %s]", f.__name__)
            return jerr("Internal server error", 500)
    return wrapper


def fire_and_forget(fn) -> None:
    """Run `fn` without making the HTTP handler wait (Node did not await it)."""
    def run():
        try:
            fn()
        except Exception:
            logger.exception("[bonus] background task failed")
    threading.Thread(target=run, daemon=True).start()


def _totals(s, uid: str) -> tuple[int, int]:
    earned = s.execute(sql_text("SELECT COALESCE(SUM(minutes_earned), 0) FROM bonus_credits "
                                "WHERE user_id = CAST(:u AS uuid)"), {"u": uid}).scalar()
    spent = s.execute(sql_text("SELECT COALESCE(SUM(minutes), 0) FROM bonus_allocations "
                               "WHERE user_id = CAST(:u AS uuid)"), {"u": uid}).scalar()
    return int(earned or 0), int(spent or 0)


def _credits(s, uid: str, limit=None) -> list[dict]:
    """A user's credits, newest first, each with its `article` {id, title}."""
    sql = (f"SELECT {', '.join('c.' + c for c in _CREDIT_COLS.split(', '))}, "
           "a.id AS art_id, a.title AS art_title "
           "FROM bonus_credits c LEFT JOIN articles a ON a.id = c.article_id "
           "WHERE c.user_id = CAST(:u AS uuid) ORDER BY c.created_at DESC")
    params = {"u": uid}
    if limit:
        sql += " LIMIT :lim"
        params["lim"] = limit
    out = []
    for r in s.execute(sql_text(sql), params).mappings():
        d = with_timestamps(row_json(r, drop=("art_id", "art_title")))
        d["article"] = {"id": iso(r["art_id"]), "title": r["art_title"]} if r["art_id"] else None
        out.append(d)
    return out


def _allocations(s, uid: str, limit=None) -> list[dict]:
    sql = (f"SELECT {_ALLOC_COLS} FROM bonus_allocations WHERE user_id = CAST(:u AS uuid) "
           "ORDER BY created_at DESC")
    params = {"u": uid}
    if limit:
        sql += " LIMIT :lim"
        params["lim"] = limit
    return [with_timestamps(row_json(r)) for r in s.execute(sql_text(sql), params).mappings()]


# ── Helper: award a bonus credit for completing an article ──────────────────

def _send_earned_email(user: dict, minutes: int, article_title, total_balance: int) -> None:
    from . import emails
    emails.send_bonus_earned_email(user, {"minutes": minutes, "articleTitle": article_title,
                                          "totalBalance": total_balance})


def award_bonus_credit(uid: str, article_id: str) -> dict:
    """Idempotent: one credit per (user, article). Returns
    {"credit": {...}, "created": bool, "minutes": int}; raises if the article
    does not exist. The "bonus earned" email is sent in the background."""
    s = db_session()
    try:
        article = s.execute(sql_text("SELECT id, title, pdf_pages FROM articles WHERE id = CAST(:a AS uuid)"),
                            {"a": article_id}).mappings().first()
        if not article:
            raise LookupError(f"Article {article_id} not found")
        pages = article["pdf_pages"] or DEFAULT_PAGES
        minutes = pages * MINUTES_PER_PAGE
        find = sql_text(f"SELECT {_CREDIT_COLS} FROM bonus_credits "
                        "WHERE user_id = CAST(:u AS uuid) AND article_id = CAST(:a AS uuid) LIMIT 1")
        ids = {"u": uid, "a": article_id}
        credit = s.execute(find, ids).mappings().first()
        created = False
        if not credit:
            credit = s.execute(sql_text(
                "INSERT INTO bonus_credits (id, user_id, article_id, pages, minutes_earned, created_at, updated_at) "
                "VALUES (CAST(:id AS uuid), CAST(:u AS uuid), CAST(:a AS uuid), :p, :m, now(), now()) "
                f"ON CONFLICT DO NOTHING RETURNING {_CREDIT_COLS}"),
                {**ids, "id": new_id(), "p": pages, "m": minutes}).mappings().first()
            created = credit is not None
            if not created:                       # another request won the race
                credit = s.execute(find, ids).mappings().first()
        credit = with_timestamps(row_json(credit))
        user = None
        if created:
            user = row_json(s.execute(sql_text("SELECT id, name, email FROM users WHERE id = CAST(:u AS uuid)"),
                                      {"u": uid}).mappings().first())
            if user:
                earned, spent = _totals(s, uid)
                total_balance = earned - spent
                s.execute(sql_text("UPDATE bonus_credits SET notified_at = now(), updated_at = now() "
                                   "WHERE id = CAST(:id AS uuid)"), {"id": credit["id"]})
        s.commit()
    except Exception:
        s.rollback()
        raise
    finally:
        s.close()
    if created and user:
        title = article["title"]
        fire_and_forget(lambda: _send_earned_email(user, minutes, title, total_balance))
    return {"credit": credit, "created": created, "minutes": minutes}


# ── GET /api/my-bonus ────────────────────────────────────────────────────────

@prionread_bp.route("/api/my-bonus", methods=["GET"])
@prionread_bp.route("/api/my-bonus/", methods=["GET"])
@pr_auth
@guard
def bonus_my():
    uid = user_id()
    s = db_session()
    try:
        credits, allocations = _credits(s, uid, 10), _allocations(s, uid, 10)
        earned, spent = _totals(s, uid)
    finally:
        s.close()
    return jsonify({"earned": earned, "spent": spent, "balance": earned - spent,
                    "credits": credits, "allocations": allocations})


# ── GET /api/admin/bonus ─────────────────────────────────────────────────────

@prionread_bp.route("/api/admin/bonus", methods=["GET"])
@pr_admin
@guard
def bonus_admin_overview():
    s = db_session()
    try:
        rows = s.execute(sql_text(
            "SELECT u.id, u.name, u.email, "
            " (SELECT COALESCE(SUM(c.minutes_earned), 0) FROM bonus_credits c WHERE c.user_id = u.id) AS earned, "
            " (SELECT COALESCE(SUM(al.minutes), 0) FROM bonus_allocations al WHERE al.user_id = u.id) AS spent, "
            " (SELECT COUNT(c.id) FROM bonus_credits c WHERE c.user_id = u.id AND c.article_id IS NOT NULL) "
            "   AS credits_count, "
            " (SELECT MAX(c.created_at) FROM bonus_credits c WHERE c.user_id = u.id) AS last_credit_at "
            "FROM users u WHERE u.role = 'student'")).mappings().all()
    finally:
        s.close()
    students = []
    for r in rows:
        earned, spent = int(r["earned"] or 0), int(r["spent"] or 0)
        students.append({"id": iso(r["id"]), "name": r["name"], "email": r["email"],
                         "earned": earned, "spent": spent, "balance": earned - spent,
                         "credits_count": int(r["credits_count"] or 0),
                         "last_credit_at": iso(r["last_credit_at"])})
    students.sort(key=lambda x: x["balance"])
    return jsonify({"students": students})


# ── POST /api/admin/bonus/allocations ────────────────────────────────────────
# (declared before /bonus/<userId>; the methods differ anyway)

@prionread_bp.route("/api/admin/bonus/allocations", methods=["POST"])
@pr_admin
@guard
def bonus_admin_add_allocation():
    data = request.get_json(silent=True) or {}
    target, description, minutes = data.get("user_id"), data.get("description"), data.get("minutes")
    if not target:
        return jerr("user_id is required", 400)
    if not description or not description.strip():
        return jerr("description is required", 400)
    mins = js_parse_int(minutes)
    if not minutes or mins is None or mins <= 0:
        return jerr("minutes must be a positive integer", 400)
    s = db_session()
    try:
        if not s.execute(sql_text("SELECT 1 FROM users WHERE id = CAST(:u AS uuid)"), {"u": target}).first():
            return jerr("User not found", 404)
        row = s.execute(sql_text(
            "INSERT INTO bonus_allocations (id, user_id, task_type, description, minutes, created_by, "
            " created_at, updated_at) "
            "VALUES (CAST(:id AS uuid), CAST(:u AS uuid), :t, :d, :m, CAST(:by AS uuid), now(), now()) "
            f"RETURNING {_ALLOC_COLS}"),
            {"id": new_id(), "u": target, "t": data.get("task_type") or "other",
             "d": description.strip(), "m": mins, "by": user_id()}).mappings().first()
        allocation = with_timestamps(row_json(row))
        s.commit()
    finally:
        s.close()
    return jsonify({"allocation": allocation}), 201


# ── DELETE /api/admin/bonus/allocations/:id ──────────────────────────────────

@prionread_bp.route("/api/admin/bonus/allocations/<alloc_id>", methods=["DELETE"])
@pr_admin
@guard
def bonus_admin_delete_allocation(alloc_id):
    s = db_session()
    try:
        gone = s.execute(sql_text("DELETE FROM bonus_allocations WHERE id = CAST(:id AS uuid) RETURNING id"),
                         {"id": alloc_id}).first()
        s.commit()
    finally:
        s.close()
    if not gone:
        return jerr("Allocation not found", 404)
    return jsonify({"deleted": True})


# ── GET /api/admin/bonus/:userId ─────────────────────────────────────────────

@prionread_bp.route("/api/admin/bonus/<target_id>", methods=["GET"])
@pr_admin
@guard
def bonus_admin_student_detail(target_id):
    s = db_session()
    try:
        student = row_json(s.execute(sql_text("SELECT id, name, email FROM users WHERE id = CAST(:u AS uuid)"),
                                     {"u": target_id}).mappings().first())
        if not student:
            return jerr("User not found", 404)
        credits, allocations = _credits(s, target_id), _allocations(s, target_id)
        earned, spent = _totals(s, target_id)
    finally:
        s.close()
    transactions = [{"type": "credit", "id": c["id"], "minutes": c["minutes_earned"], "pages": c["pages"],
                     "article": c["article"], "note": c["note"], "created_at": c["created_at"]}
                    for c in credits]
    transactions += [{"type": "allocation", "id": a["id"], "minutes": -a["minutes"],
                      "task_type": a["task_type"], "description": a["description"],
                      "created_by": a["created_by"], "created_at": a["created_at"]}
                     for a in allocations]
    transactions.sort(key=lambda t: t["created_at"] or "", reverse=True)   # ISO strings sort by time
    return jsonify({"student": student, "earned": earned, "spent": spent,
                    "balance": earned - spent, "transactions": transactions})
