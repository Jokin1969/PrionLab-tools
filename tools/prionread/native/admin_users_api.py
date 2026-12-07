"""Admin: users, assignments and the global dashboard.

Replaces, in prionread/backend:
  routes/users.js        + controllers/userController.js        /api/users…
  routes/assignments.js  + controllers/assignmentController.js  /api/assignments…
  controllers/adminUserController.js + the user routes of routes/admin.js
                                                                 /api/admin/users…
  controllers/adminDashboardController.js                        /api/admin/dashboard

Accounts: PrionRead has no login of its own any more. The `users` row is
the PrionRead identity; the password lives in the PrionLab account
(core/users.py) that shares its email. Every place where Node set
`user.password` therefore sets the PrionLab password (must_change_pw) and
keeps `users.password` as a mirror of the hash.
"""
from __future__ import annotations

import datetime as _dt
import logging
import math
import re
import secrets
import time
from functools import wraps

from flask import Response, jsonify, request
from sqlalchemy import text as sql_text

from .. import prionread_bp
from .core import ARTICLE_COLS, db_session, is_uuid, iso, jerr, new_id, pr_admin, row_json, user_id

logger = logging.getLogger(__name__)

SAFE_ATTRS = ("id, name, email, role, photo_url, year_started, welcome_email_sent_at, "
              "admin_set_password, created_at, updated_at")
_EMAIL = re.compile(r"^[^\s@]+@[^\s@]+\.[^\s@]+$")
_ROLES = ("admin", "student")
_READ = ("read", "summarized", "evaluated")
_PW_CHARSET = "abcdefghijkmnpqrstuvwxyzABCDEFGHJKLMNPQRSTUVWXYZ23456789!@#$%"
_MISSING = object()
_WELCOME_NOTE = "Bono de bienvenida PrionBonus"


# ── Small helpers ───────────────────────────────────────────────────────────

def _guard(message: str = "Internal server error"):
    """The Node controllers' outer try/catch → 500 {"error": message}."""
    def deco(f):
        @wraps(f)
        def wrapper(*a, **kw):
            try:
                return f(*a, **kw)
            except Exception:
                logger.exception("[prionread %s]", f.__name__)
                return jerr(message, 500)
        return wrapper
    return deco


def _body() -> dict:
    data = request.get_json(silent=True)
    return data if isinstance(data, dict) else {}


def _is_email(v) -> bool:
    return isinstance(v, str) and bool(_EMAIL.match(v))


def _r2(x: float) -> float:
    """Math.round(x * 100) / 100 (half up, as JavaScript)."""
    return math.floor(x * 100 + 0.5) / 100


def _num(v):
    """A number as JSON.stringify would print it (1.0 → 1)."""
    if isinstance(v, float) and v.is_integer():
        return int(v)
    return v


def _parse_int(v, default="200"):
    """JavaScript parseInt(v || default, 10); None when it gives NaN."""
    m = re.match(r"\s*[+-]?\d+", str(v if v else default))
    return int(m.group(0)) if m else None


def _year(v):
    if v is None or v == "" or isinstance(v, bool):
        return None
    return int(v)


def generate_password(length: int = 8) -> str:
    return "".join(secrets.choice(_PW_CHARSET) for _ in range(length))


def _status_stats(s: dict) -> dict:
    p, r, su, e = (s.get(k, 0) for k in ("pending", "read", "summarized", "evaluated"))
    return {"total_assigned": p + r + su + e, "total_pending": p, "total_read": r + su + e,
            "total_summarized": su + e, "total_evaluated": e}


def _find_user(s, uid, cols: str = SAFE_ATTRS):
    if not is_uuid(uid):
        return None
    return row_json(s.execute(sql_text(f"SELECT {cols} FROM users WHERE id = CAST(:id AS uuid)"),
                              {"id": str(uid)}).mappings().first())


def _emails():
    from . import emails
    return emails


# ── The PrionLab account behind a PrionRead user ────────────────────────────

def _lab_role(role: str) -> str:
    return "admin" if role == "admin" else "reader"


def _unique_username(email: str) -> str:
    from core import users as core_users
    base = re.sub(r"[^a-z0-9._-]", "", email.split("@", 1)[0].lower()).strip("._-") or "user"
    if len(base) < 3:
        base = (base + "user")[:40]
    base = base[:36]
    name, n = base, 1
    while core_users.get_user(name):
        n += 1
        name = f"{base}{n}"
    return name


def _create_account(name: str, email: str, role: str, pw_hash: str) -> str:
    from core import users as core_users
    username = _unique_username(email)
    core_users.create_user({
        "username": username, "password_hash": pw_hash, "full_name": name, "email": email,
        "role": _lab_role(role), "language": "es", "active": "true", "must_change_pw": "true",
        "created_at": _dt.date.today().isoformat(), "last_login": "",
    })
    return username


def _set_account_password(row: dict, plain: str) -> str:
    """Give the PrionLab account of this PrionRead user a temporary password
    (created if the person has none yet). Returns the stored hash."""
    from core import auth as core_auth
    from core import users as core_users
    pw_hash = core_auth.hash_password(plain)
    account = core_users.get_user_by_email(row["email"])
    if account:
        core_users.update_user(account["username"],
                               {"password_hash": pw_hash, "must_change_pw": "true"})
    else:
        _create_account(row["name"], row["email"], row.get("role") or "student", pw_hash)
    return pw_hash


def _store_temp_password(s, uid: str, pw_hash: str, plain: str, welcome: bool = False):
    extra = ", welcome_email_sent_at = NOW()" if welcome else ""
    return s.execute(sql_text(
        f"UPDATE users SET password = :h, admin_set_password = :p{extra}, updated_at = NOW() "
        f"WHERE id = CAST(:id AS uuid) RETURNING welcome_email_sent_at"),
        {"h": pw_hash, "p": plain, "id": uid}).first()


def _insert_user(name: str, email: str, role: str, year_started, photo_url, password):
    """Create the `users` row and its PrionLab account.

    Returns (row, temp_password). temp_password is None when a PrionLab
    account with that email already existed: it is reused untouched, so
    there is no new password to hand out."""
    from core import auth as core_auth
    from core import users as core_users
    account = core_users.get_user_by_email(email)
    if account:
        temp, pw_hash = None, account.get("password_hash") or "!prionlab!"
    else:
        temp = password or generate_password(10)
        pw_hash = core_auth.hash_password(temp)
    s = db_session()
    try:
        row = row_json(s.execute(sql_text(
            "INSERT INTO users (id, name, email, password, admin_set_password, role, year_started, "
            "                   photo_url, created_at, updated_at) "
            "VALUES (CAST(:id AS uuid), :name, :email, :pw, :plain, :role, :ys, :photo, NOW(), NOW()) "
            "RETURNING id, name, email, role, year_started, photo_url"),
            {"id": new_id(), "name": name, "email": email, "pw": pw_hash, "plain": temp,
             "role": role, "ys": year_started, "photo": photo_url}).mappings().first())
        if not account:
            _create_account(name, email, role, pw_hash)   # before the commit: a failure undoes the row
        s.commit()
        return row, temp
    except Exception:
        s.rollback()
        raise
    finally:
        s.close()


def _email_registered(email: str) -> bool:
    s = db_session()
    try:
        return s.execute(sql_text("SELECT 1 FROM users WHERE email = :e"), {"e": email}).first() is not None
    finally:
        s.close()


@_guard()
def create_user_from_payload(data: dict):
    """POST /api/auth/register (authController.register)."""
    data = data if isinstance(data, dict) else {}
    name, email, password = data.get("name"), data.get("email"), data.get("password")
    role = data.get("role", "student")
    if not isinstance(name, str) or not name.strip():
        return jerr("Name is required")
    if not email:
        return jerr("Email is required")
    if not _is_email(email):
        return jerr("Invalid email address")
    if role not in _ROLES:
        return jerr("Role must be admin or student")
    if password and len(str(password)) < 6:
        return jerr("Password must be at least 6 characters")
    email = email.lower()
    if _email_registered(email):
        return jerr("Email already registered")

    user, temp = _insert_user(name.strip(), email, role, _year(data.get("year_started")),
                              data.get("photo_url") or None,
                              (str(password).strip() if password else "") or None)
    if temp:
        try:
            _emails().send_welcome_email(user, temp)
        except Exception as exc:
            logger.error("[register] Welcome email failed: %s", exc)
    return jsonify({"user": user, "tempPassword": temp}), 201


# ── /api/users ──────────────────────────────────────────────────────────────

@prionread_bp.route("/api/users", methods=["GET"])
@prionread_bp.route("/api/users/", methods=["GET"])
@pr_admin
@_guard()
def users_list():
    role = request.args.get("role")
    if role and role not in _ROLES:
        return jerr("Role must be admin or student")
    s = db_session()
    try:
        users = [row_json(r) for r in s.execute(sql_text(
            f"SELECT {SAFE_ATTRS} FROM users "
            f"WHERE (CAST(:role AS text) IS NULL OR role::text = :role) ORDER BY name ASC"),
            {"role": role or None}).mappings()]
        stats: dict = {}
        for r in s.execute(sql_text(
                "SELECT user_id, status::text AS status, COUNT(*) AS count "
                "FROM user_articles GROUP BY user_id, status")):
            stats.setdefault(str(r.user_id), {})[r.status] = int(r.count)
    finally:
        s.close()
    for u in users:
        u["stats"] = _status_stats(stats.get(u["id"], {}))
    return jsonify({"users": users})


def _recent_activity(s, uid: str, limit: int = 10) -> list:
    rows = s.execute(sql_text(
        "SELECT ua.id, ua.status::text AS status, ua.updated_at, "
        "       a.id AS a_id, a.title, a.year, a.journal "
        "FROM user_articles ua LEFT JOIN articles a ON a.id = ua.article_id "
        "WHERE ua.user_id = CAST(:u AS uuid) ORDER BY ua.updated_at DESC LIMIT :n"),
        {"u": uid, "n": limit}).mappings().all()
    return [{"user_article_id": str(r["id"]),
             "article": ({"id": str(r["a_id"]), "title": r["title"], "year": r["year"],
                          "journal": r["journal"]} if r["a_id"] else None),
             "status": r["status"], "updated_at": iso(r["updated_at"])} for r in rows]


@prionread_bp.route("/api/users/<uid>", methods=["GET"])
@pr_admin
@_guard()
def users_get(uid):
    s = db_session()
    try:
        user = _find_user(s, uid)
        if not user:
            return jerr("User not found", 404)
        counts = {r.status: int(r.count) for r in s.execute(sql_text(
            "SELECT status::text AS status, COUNT(*) AS count FROM user_articles "
            "WHERE user_id = CAST(:u AS uuid) GROUP BY status"), {"u": user["id"]})}
        recent = _recent_activity(s, user["id"], 10)
    finally:
        s.close()
    return jsonify({"user": user, "stats": _status_stats(counts), "recentActivity": recent})


@prionread_bp.route("/api/users/<uid>", methods=["PUT"])
@pr_admin
@_guard()
def users_update(uid):
    data = _body()
    name, email, role = (data.get(k, _MISSING) for k in ("name", "email", "role"))
    s = db_session()
    try:
        before = _find_user(s, uid)
        if not before:
            return jerr("User not found", 404)
        from core import users as core_users
        account = core_users.get_user_by_email(before["email"])
        if email is not _MISSING:
            if not _is_email(email):
                return jerr("Invalid email address")
            email = email.lower()
            other = s.execute(sql_text("SELECT id FROM users WHERE email = :e"), {"e": email}).first()
            if other and str(other[0]) != before["id"]:
                return jerr("Email already in use")
            if email != before["email"].lower():
                taken = core_users.get_user_by_email(email)
                if taken and (not account or taken.get("username") != account.get("username")):
                    return jerr("Email already in use")
        if role is not _MISSING and role not in _ROLES:
            return jerr("Role must be admin or student")
        if name is not _MISSING and not isinstance(name, str):
            raise TypeError("name must be a string")

        sets, params = ["updated_at = NOW()"], {"id": before["id"]}
        if name is not _MISSING:
            sets.append("name = :name")
            params["name"] = name.strip()
        if email is not _MISSING:
            sets.append("email = :email")
            params["email"] = email
        if role is not _MISSING:
            sets.append("role = :role")
            params["role"] = role
        if "year_started" in data:
            sets.append("year_started = :ys")
            params["ys"] = _year(data["year_started"])
        if "photo_url" in data:
            sets.append("photo_url = :photo")
            params["photo"] = data["photo_url"]
        user = row_json(s.execute(sql_text(
            f"UPDATE users SET {', '.join(sets)} WHERE id = CAST(:id AS uuid) RETURNING {SAFE_ATTRS}"),
            params).mappings().first())

        # Mirror what changed to the PrionLab account (same person, by email).
        mirror = {}
        if user["name"] != before["name"]:
            mirror["full_name"] = user["name"]
        if user["email"] != before["email"]:
            mirror["email"] = user["email"]
        if user["role"] != before["role"]:
            mirror["role"] = _lab_role(user["role"])
        if account and mirror:
            core_users.update_user(account["username"], mirror)
        s.commit()
    except Exception:
        s.rollback()
        raise
    finally:
        s.close()
    return jsonify({"user": user})


@prionread_bp.route("/api/users/<uid>", methods=["DELETE"])
@pr_admin
@_guard()
def users_delete(uid):
    s = db_session()
    try:
        user = _find_user(s, uid)
        if not user:
            return jerr("User not found", 404)
        if user_id() == user["id"]:
            return jerr("You cannot delete your own account")
        if user["role"] == "admin":
            admins = s.execute(sql_text("SELECT COUNT(*) FROM users WHERE role = 'admin'")).scalar()
            if admins <= 1:
                return jerr("Cannot delete the last admin account")
        # Node relied on the foreign keys Sequelize created (ON DELETE CASCADE).
        # Tables whose key may be missing are emptied explicitly as well.
        for table in ("bonus_credits", "bonus_allocations", "notification_logs"):
            try:
                with s.begin_nested():
                    s.execute(sql_text(f"DELETE FROM {table} WHERE user_id = CAST(:u AS uuid)"),
                              {"u": user["id"]})
            except Exception:
                logger.debug("prionread: could not clean %s for a deleted user", table, exc_info=True)
        s.execute(sql_text("DELETE FROM users WHERE id = CAST(:u AS uuid)"), {"u": user["id"]})
        s.commit()
    except Exception:
        s.rollback()
        raise
    finally:
        s.close()
    # The PrionLab account is never deleted from here, only switched off.
    try:
        from core import users as core_users
        account = core_users.get_user_by_email(user["email"])
        if account:
            core_users.update_user(account["username"], {"active": "false"})
    except Exception:
        logger.exception("prionread: could not deactivate the PrionLab account of a deleted user")
    return jsonify({"success": True})


@prionread_bp.route("/api/users/bulk-create", methods=["POST"])
@pr_admin
@_guard()
def users_bulk_create():
    users = _body().get("users")
    if not isinstance(users, list) or not users:
        return jerr("users must be a non-empty array")
    created, errors = [], []
    for i, item in enumerate(users):
        item = item if isinstance(item, dict) else {}
        name, email = item.get("name"), item.get("email")
        role = item.get("role", "student")

        def fail(reason, i=i, email=email):
            err = {"index": i, "reason": reason}
            if "email" in item:
                err = {"index": i, "email": email, "reason": reason}
            errors.append(err)

        if not isinstance(name, str) or not name.strip():
            fail("Name is required")
            continue
        if not email or not _is_email(email):
            fail("Invalid or missing email")
            continue
        if role not in _ROLES:
            fail("Invalid role")
            continue
        if _email_registered(email.lower()):
            fail("Email already registered")
            continue
        try:
            user, temp = _insert_user(name.strip(), email.lower(), role,
                                      _year(item.get("year_started")), None, None)
            created.append({"id": user["id"], "name": user["name"], "email": user["email"],
                            "role": user["role"], "tempPassword": temp})
        except Exception:
            logger.exception("[bulkCreateUsers] creation failed")
            fail("Creation failed")
    return jsonify({"created": created, "errors": errors}), 207


# ── /api/assignments ────────────────────────────────────────────────────────

def _existing_ids(s, table: str, ids: list) -> list:
    """Those of `ids` that are rows of users/articles (lower-case uuid strings)."""
    wanted = list(dict.fromkeys(str(i).lower() for i in ids if is_uuid(i)))
    if not wanted:
        return []
    assert table in ("users", "articles")
    return [str(r[0]) for r in s.execute(sql_text(
        f"SELECT id FROM {table} WHERE id = ANY(CAST(:ids AS uuid[]))"), {"ids": wanted})]


def _insert_assignments(s, pairs: list) -> None:
    for u, a in pairs:
        s.execute(sql_text(
            "INSERT INTO user_articles (id, user_id, article_id, status, created_at, updated_at) "
            "VALUES (CAST(:id AS uuid), CAST(:u AS uuid), CAST(:a AS uuid), 'pending', NOW(), NOW()) "
            "ON CONFLICT (user_id, article_id) DO NOTHING"),
            {"id": new_id(), "u": u, "a": a})


def _missing(given: list, valid: list) -> list:
    return [i for i in given if str(i).lower() not in valid]


@prionread_bp.route("/api/assignments", methods=["POST"])
@prionread_bp.route("/api/assignments/", methods=["POST"])
@pr_admin
@_guard()
def assignments_assign():
    data = _body()
    uid, article_ids = data.get("user_id"), data.get("article_ids")
    if not uid:
        return jerr("user_id is required")
    if not isinstance(article_ids, list) or not article_ids:
        return jerr("article_ids must be a non-empty array")
    s = db_session()
    try:
        user = _find_user(s, uid, "id")
        if not user:
            return jerr("User not found", 404)
        valid = _existing_ids(s, "articles", article_ids)
        already = set()
        if valid:
            already = {str(r[0]) for r in s.execute(sql_text(
                "SELECT article_id FROM user_articles WHERE user_id = CAST(:u AS uuid) "
                "AND article_id = ANY(CAST(:ids AS uuid[]))"), {"u": user["id"], "ids": valid})}
        to_create = [(user["id"], a) for a in valid if a not in already]
        _insert_assignments(s, to_create)
        s.commit()
    except Exception:
        s.rollback()
        raise
    finally:
        s.close()
    return jsonify({"assigned": len(to_create), "skipped": len(already),
                    "not_found": _missing(article_ids, valid)}), 201


@prionread_bp.route("/api/assignments/bulk", methods=["POST"])
@pr_admin
@_guard()
def assignments_bulk():
    data = _body()
    user_ids, article_ids = data.get("user_ids"), data.get("article_ids")
    if not isinstance(user_ids, list) or not user_ids:
        return jerr("user_ids must be a non-empty array")
    if not isinstance(article_ids, list) or not article_ids:
        return jerr("article_ids must be a non-empty array")
    s = db_session()
    try:
        valid_users = _existing_ids(s, "users", user_ids)
        valid_articles = _existing_ids(s, "articles", article_ids)
        existing = set()
        if valid_users and valid_articles:
            existing = {(str(r[0]), str(r[1])) for r in s.execute(sql_text(
                "SELECT user_id, article_id FROM user_articles "
                "WHERE user_id = ANY(CAST(:us AS uuid[])) AND article_id = ANY(CAST(:ars AS uuid[]))"),
                {"us": valid_users, "ars": valid_articles})}
        pairs = [(u, a) for u in valid_users for a in valid_articles if (u, a) not in existing]
        _insert_assignments(s, pairs)
        s.commit()
    except Exception:
        s.rollback()
        raise
    finally:
        s.close()
    return jsonify({"assigned": len(pairs), "skipped": len(existing),
                    "invalid_users": _missing(user_ids, valid_users),
                    "invalid_articles": _missing(article_ids, valid_articles)}), 201


@prionread_bp.route("/api/assignments/user/<uid>", methods=["GET"])
@pr_admin
@_guard()
def assignments_by_user(uid):
    a_cols = ", ".join(f"a.{c.strip()} AS a__{c.strip()}" for c in ARTICLE_COLS.split(","))
    s = db_session()
    try:
        user = _find_user(s, uid, "id, name, email, role, year_started")
        if not user:
            return jerr("User not found", 404)
        rows = s.execute(sql_text(
            f"SELECT ua.id, ua.status::text AS status, ua.read_date, ua.summary_date, "
            f"       ua.evaluation_date, ua.created_at, {a_cols}, "
            f"       (SELECT AVG(r.rating)::float8 FROM article_ratings r WHERE r.article_id = a.id) AS avg_rating "
            f"FROM user_articles ua LEFT JOIN articles a ON a.id = ua.article_id "
            f"WHERE ua.user_id = CAST(:u AS uuid) ORDER BY ua.created_at DESC"),
            {"u": user["id"]}).mappings().all()
    finally:
        s.close()
    out = []
    for r in rows:
        article = None
        if r["a__id"] is not None:
            article = {k[3:]: iso(v) for k, v in r.items() if k.startswith("a__")}
            article["avg_rating"] = _r2(r["avg_rating"]) if r["avg_rating"] is not None else None
        out.append({"id": str(r["id"]), "status": r["status"], "read_date": iso(r["read_date"]),
                    "summary_date": iso(r["summary_date"]), "evaluation_date": iso(r["evaluation_date"]),
                    "assigned_at": iso(r["created_at"]), "article": article})
    return jsonify({"user": user, "assignments": out})


@prionread_bp.route("/api/assignments/<aid>", methods=["DELETE"])
@pr_admin
@_guard()
def assignments_remove(aid):
    if not is_uuid(aid):
        return jerr("Assignment not found", 404)
    s = db_session()
    try:
        n = s.execute(sql_text("DELETE FROM user_articles WHERE id = CAST(:id AS uuid)"),
                      {"id": str(aid)}).rowcount
        s.commit()
    except Exception:
        s.rollback()
        raise
    finally:
        s.close()
    if not n:
        return jerr("Assignment not found", 404)
    return jsonify({"success": True})


# ── /api/admin/users… (adminUserController.js) ──────────────────────────────

def _user_articles_full(s, uid: str) -> list:
    """The user's assignments with article, evaluations and summary flag."""
    uas = [dict(r) for r in s.execute(sql_text(
        "SELECT ua.id, ua.status::text AS status, ua.read_date, ua.summary_date, ua.evaluation_date, "
        "       ua.created_at, a.id AS a_id, a.title, a.authors, a.year, a.tags, "
        "       EXISTS (SELECT 1 FROM article_summaries su WHERE su.user_article_id = ua.id) AS has_summary "
        "FROM user_articles ua LEFT JOIN articles a ON a.id = ua.article_id "
        "WHERE ua.user_id = CAST(:u AS uuid) ORDER BY ua.created_at, ua.id"), {"u": uid}).mappings()]
    by_id = {r["id"]: r for r in uas}
    for r in uas:
        r["evaluations"] = []
    for e in s.execute(sql_text(
            "SELECT e.user_article_id, e.score, e.passed FROM evaluations e "
            "JOIN user_articles ua ON ua.id = e.user_article_id "
            "WHERE ua.user_id = CAST(:u AS uuid) ORDER BY e.created_at, e.id"), {"u": uid}).mappings():
        by_id[e["user_article_id"]]["evaluations"].append(
            {"score": float(e["score"]) if e["score"] is not None else None, "passed": e["passed"]})
    return uas


_DATE_FIELDS = ("read_date", "summary_date", "evaluation_date")


def _streak(uas: list) -> int:
    active = {ua[f] for ua in uas for f in _DATE_FIELDS if ua[f]}
    cursor = _dt.datetime.now(_dt.timezone.utc).date()
    streak = 0
    while cursor in active:
        streak += 1
        cursor -= _dt.timedelta(days=1)
    return streak


def _favorite_topics(uas: list) -> list:
    counts: dict = {}
    for ua in uas:
        if ua["status"] == "pending":
            continue
        for tag in ua["tags"] or []:
            counts[tag] = counts.get(tag, 0) + 1
    top = sorted(counts.items(), key=lambda kv: -kv[1])[:5]
    return [{"tag": t, "count": c} for t, c in top]


def _avg2(scores: list):
    return _r2(sum(scores) / len(scores)) if scores else None


@prionread_bp.route("/api/admin/users/<uid>/detailed-stats", methods=["GET"])
@pr_admin
@_guard()
def admin_user_detailed_stats(uid):
    s = db_session()
    try:
        user = _find_user(s, uid, "id, name, email, photo_url, year_started, created_at")
        if not user:
            return jerr("User not found", 404)
        uas = _user_articles_full(s, user["id"])
    finally:
        s.close()

    counts = {"pending": 0, "read": 0, "summarized": 0, "evaluated": 0}
    all_scores, last_activity = [], None
    for ua in uas:
        counts[ua["status"]] = counts.get(ua["status"], 0) + 1
        for f in _DATE_FIELDS:
            if ua[f] and (last_activity is None or ua[f] > last_activity):
                last_activity = ua[f]
        all_scores += [e["score"] for e in ua["evaluations"] if e["score"] is not None]
    total = sum(counts.values())
    total_read = sum(1 for ua in uas
                     if ua["evaluation_date"] or ua["summary_date"] or ua["status"] == "read")
    stats = {
        "total_assigned": total,
        "total_read": total_read,
        "total_summarized": sum(1 for ua in uas if ua["summary_date"]),
        "total_evaluated": sum(1 for ua in uas if ua["evaluation_date"]),
        "avg_score": _avg2(all_scores),
        "completion_rate": _r2(total_read / total) if total > 0 else 0,
        "last_activity_date": last_activity.isoformat() if last_activity else None,
        "active_streak_days": _streak(uas),
        "favorite_topics": _favorite_topics(uas),
    }

    history = []
    for ua in sorted((u for u in uas if u["read_date"]), key=lambda u: u["read_date"], reverse=True):
        scores = [e["score"] for e in ua["evaluations"] if e["score"] is not None]
        done = ua["evaluation_date"] or ua["summary_date"] or ua["read_date"]
        created = ua["created_at"]
        if created.tzinfo is None:
            created = created.replace(tzinfo=_dt.timezone.utc)
        done_at = _dt.datetime(done.year, done.month, done.day, tzinfo=_dt.timezone.utc)
        history.append({
            "article": ({"id": str(ua["a_id"]), "title": ua["title"], "authors": ua["authors"],
                         "year": ua["year"]} if ua["a_id"] else None),
            "read_date": ua["read_date"].isoformat(),
            "summary_created": bool(ua["has_summary"]),
            "evaluation_score": max(scores) if scores else None,
            "time_to_complete_days": math.floor((done_at - created).total_seconds() / 86400 + 0.5),
        })

    months: dict = {}
    for ua in uas:
        if not ua["read_date"]:
            continue
        m = months.setdefault(ua["read_date"].isoformat()[:7], {"articles_read": 0, "scores": []})
        m["articles_read"] += 1
        m["scores"] += [e["score"] for e in ua["evaluations"] if e["score"] is not None]
    performance = [{"month": k, "articles_read": v["articles_read"], "avg_score": _avg2(v["scores"])}
                   for k, v in sorted(months.items())]

    return jsonify({"user": user, "stats": stats, "reading_history": history,
                    "performance_over_time": performance})


def _csv_cell(v) -> str:
    """json2csv defaults: strings quoted (quotes doubled), numbers bare."""
    if v is None:
        return ""
    if isinstance(v, str):
        return '"' + v.replace('"', '""') + '"'
    return str(_num(v))


@prionread_bp.route("/api/admin/users/export", methods=["GET"])
@pr_admin
@_guard()
def admin_users_export():
    s = db_session()
    try:
        students = s.execute(sql_text(
            "SELECT id, name, email, year_started FROM users WHERE role = 'student' "
            "ORDER BY name ASC")).mappings().all()
        by_user: dict = {}
        for r in s.execute(sql_text(
                "SELECT user_id, status::text AS status, COUNT(*) AS n FROM user_articles "
                "GROUP BY user_id, status")).mappings():
            by_user.setdefault(str(r["user_id"]), {"uas": {}, "scores": []})["uas"][r["status"]] = int(r["n"])
        for r in s.execute(sql_text(
                "SELECT ua.user_id, e.score FROM evaluations e "
                "JOIN user_articles ua ON ua.id = e.user_article_id "
                "WHERE e.score IS NOT NULL ORDER BY e.created_at, e.id")).mappings():
            by_user[str(r["user_id"])]["scores"].append(float(r["score"]))
    finally:
        s.close()

    lines = [",".join(_csv_cell(h) for h in (
        "Name", "Email", "PhD Start Year", "Total Assigned", "Total Read", "Total Evaluated",
        "Avg Score", "Completion Rate"))]
    for u in students:
        d = by_user.get(str(u["id"]), {"uas": {}, "scores": []})
        total = sum(d["uas"].values())
        read = sum(d["uas"].get(k, 0) for k in _READ)
        avg = _avg2(d["scores"])
        lines.append(",".join(_csv_cell(v) for v in (
            u["name"], u["email"], u["year_started"] or "", total, read, d["uas"].get("evaluated", 0),
            avg if avg is not None else "", _r2(read / total) if total > 0 else 0)))
    date = _dt.datetime.now(_dt.timezone.utc).date().isoformat()
    return Response("\n".join(lines), headers={
        "Content-Type": "text/csv; charset=utf-8",
        "Content-Disposition": f'attachment; filename="prionread-users-{date}.csv"'})


@prionread_bp.route("/api/admin/users/<uid>/reset-password", methods=["POST"])
@pr_admin
@_guard()
def admin_user_reset_password(uid):
    if user_id() == str(uid).lower():
        return jerr("Use /auth/change-password to update your own password")
    s = db_session()
    try:
        user = _find_user(s, uid)
        if not user:
            return jerr("User not found", 404)
        given = _body().get("password")
        temp = str(given) if given else generate_password(10)
        pw_hash = _set_account_password(user, temp)
        _store_temp_password(s, user["id"], pw_hash, temp)
        s.commit()
    except Exception:
        s.rollback()
        raise
    finally:
        s.close()
    user["admin_set_password"] = temp
    email_sent = False
    try:
        _emails().send_password_reset_email(user, temp)
        email_sent = True
    except Exception as exc:
        logger.error("[resetUserPassword] Email failed: %s", exc)
    return jsonify({"tempPassword": temp, "email_sent": email_sent})


def _user_stats(s, uid: str) -> dict:
    """utils/userStats.js calculateUserStats."""
    uas = _user_articles_full(s, uid)
    by_status = {"pending": 0, "read": 0, "summarized": 0, "evaluated": 0}
    for ua in uas:
        by_status[ua["status"]] = by_status.get(ua["status"], 0) + 1
    evals = [e for ua in uas for e in ua["evaluations"] if e["score"] is not None]
    return {
        "total_assigned": len(uas),
        "by_status": by_status,
        "total_read": by_status["read"] + by_status["summarized"] + by_status["evaluated"],
        "total_evaluated": by_status["evaluated"],
        "avg_score": _avg2([e["score"] for e in evals]),
        "total_evaluations": len(evals),
        "total_passed": sum(1 for e in evals if e["passed"]),
    }


@prionread_bp.route("/api/admin/users/<uid>/send-reminder", methods=["POST"])
@pr_admin
@_guard()
def admin_user_send_reminder(uid):
    message = _body().get("message")
    custom = (message.strip() if isinstance(message, str) else "") or None
    s = db_session()
    try:
        user = _find_user(s, uid, "id, name, email")
        if not user:
            return jerr("User not found", 404)
        pending = s.execute(sql_text(
            "SELECT COUNT(*) FROM user_articles WHERE user_id = CAST(:u AS uuid) AND status = 'pending'"),
            {"u": user["id"]}).scalar()
        email_sent = False
        try:
            if custom:
                _emails().send_custom_email(user, custom)
            else:
                stats = _user_stats(s, user["id"])
                a_cols = ", ".join("a." + c.strip() for c in ARTICLE_COLS.split(","))
                next_articles = [row_json(r) for r in s.execute(sql_text(
                    f"SELECT {a_cols} FROM articles a JOIN user_articles ua ON ua.article_id = a.id "
                    f"WHERE ua.user_id = CAST(:u AS uuid) AND ua.status = 'pending' "
                    f"ORDER BY a.priority DESC, a.year DESC LIMIT 5"), {"u": user["id"]}).mappings()]
                _emails().send_reminder_email(user, stats, next_articles)
            email_sent = True
        except Exception as exc:
            s.rollback()
            logger.error("[sendReminderToUser] Email failed: %s", exc)
    finally:
        s.close()
    return jsonify({"email_sent": email_sent, "pending_articles": int(pending)})


# ── Welcome / PrionBonus intro e-mails (inline routes of routes/admin.js) ───

@prionread_bp.route("/api/admin/users/<uid>/welcome-preview", methods=["GET"])
@pr_admin
@_guard("Error generando vista previa")
def admin_user_welcome_preview(uid):
    s = db_session()
    try:
        user = _find_user(s, uid)
    finally:
        s.close()
    if not user:
        return jerr("Usuario no encontrado", 404)
    return jsonify({"html": _emails().build_onboarding_html(user, "ejemplo-contraseña")})


@prionread_bp.route("/api/admin/users/<uid>/send-welcome", methods=["POST"])
@pr_admin
@_guard("Error guardando usuario")
def admin_user_send_welcome(uid):
    s = db_session()
    try:
        user = _find_user(s, uid)
        if not user:
            return jerr("Usuario no encontrado", 404)
        temp = secrets.token_hex(5)
        pw_hash = _set_account_password(user, temp)
        sent_at = iso(_store_temp_password(s, user["id"], pw_hash, temp, welcome=True)[0])
        s.commit()
    except Exception:
        s.rollback()
        raise
    finally:
        s.close()
    user.update(admin_set_password=temp, welcome_email_sent_at=sent_at)
    # The password is changed whatever happens to the e-mail: always 200.
    out = {"ok": True, "welcome_email_sent_at": sent_at, "tempPassword": temp, "email_sent": False}
    try:
        _emails().send_onboarding_email(user, temp)
        out["email_sent"] = True
    except Exception as exc:
        out["email_error"] = str(exc)
        logger.error("[send-welcome] email failed: %s", exc)
    return jsonify(out)


@prionread_bp.route("/api/admin/users/<uid>/bonus-intro-preview", methods=["GET"])
@pr_admin
@_guard("Error generando vista previa")
def admin_user_bonus_intro_preview(uid):
    s = db_session()
    try:
        user = _find_user(s, uid)
    finally:
        s.close()
    if not user:
        return jerr("Usuario no encontrado", 404)
    minutes = _parse_int(request.args.get("minutes"))
    return jsonify({"html": _emails().build_bonus_intro_html(user, minutes)})


@prionread_bp.route("/api/admin/users/<uid>/send-bonus-intro", methods=["POST"])
@pr_admin
@_guard("Error enviando PrionBonus intro")
def admin_user_send_bonus_intro(uid):
    s = db_session()
    try:
        user = _find_user(s, uid)
        if not user:
            return jerr("Usuario no encontrado", 404)
        minutes = _parse_int(_body().get("minutes"))
        if minutes is None:
            raise ValueError("minutes is not a number")
        # The gift credit: a bonus_credits row without article.
        credit = s.execute(sql_text(
            "SELECT id FROM bonus_credits WHERE user_id = CAST(:u AS uuid) AND article_id IS NULL "
            "AND note = :note LIMIT 1"), {"u": user["id"], "note": _WELCOME_NOTE}).first()
        if credit:
            s.execute(sql_text(
                "UPDATE bonus_credits SET minutes_earned = :m, notified_at = NOW(), updated_at = NOW() "
                "WHERE id = :id"), {"m": minutes, "id": credit[0]})
        else:
            s.execute(sql_text(
                "INSERT INTO bonus_credits (id, user_id, article_id, pages, minutes_earned, note, "
                "                           notified_at, created_at, updated_at) "
                "VALUES (CAST(:id AS uuid), CAST(:u AS uuid), NULL, 0, :m, :note, NOW(), NOW(), NOW())"),
                {"id": new_id(), "u": user["id"], "m": minutes, "note": _WELCOME_NOTE})
        s.commit()
    except Exception:
        s.rollback()
        raise
    finally:
        s.close()
    out = {"ok": True, "minutes": minutes, "email_sent": False}
    try:
        _emails().send_bonus_intro_email(user, minutes)
        out["email_sent"] = True
    except Exception as exc:
        out["email_error"] = str(exc)
        logger.error("[send-bonus-intro] email failed: %s", exc)
    return jsonify(out)


# ── /api/admin/dashboard (adminDashboardController.js) ──────────────────────

_CACHE_TTL = 300          # seconds, as the Node NodeCache (per worker process)
_cache: dict = {"at": 0.0, "data": None}


def _f(v):
    """`v ? parseFloat(v) : null`."""
    return float(v) if v is not None else None


def _global_stats(s) -> dict:
    by_role = {r.role: r.count for r in s.execute(sql_text(
        "SELECT role::text AS role, COUNT(*)::int AS count FROM users GROUP BY role"))}
    art = s.execute(sql_text(
        "SELECT COUNT(*)::int AS total, COUNT(*) FILTER (WHERE is_milestone)::int AS milestones "
        "FROM articles")).first()
    reads = s.execute(sql_text(
        "SELECT COUNT(*)::int FROM user_articles WHERE status IN ('read','summarized','evaluated')")).scalar()
    completion = s.execute(sql_text(
        "SELECT ROUND(AVG(CASE WHEN total > 0 THEN read_count::numeric / total ELSE 0 END)::numeric, 4) "
        "FROM (SELECT user_id, COUNT(*) AS total, "
        "             COUNT(*) FILTER (WHERE status IN ('read','summarized','evaluated')) AS read_count "
        "      FROM user_articles GROUP BY user_id) sub")).scalar()
    avg_score = s.execute(sql_text(
        "SELECT ROUND(AVG(score)::numeric, 2) FROM evaluations WHERE score IS NOT NULL")).scalar()
    return {
        "total_users": sum(by_role.values()),
        "total_students": by_role.get("student", 0),
        "total_admins": by_role.get("admin", 0),
        "total_articles": art.total,
        "total_milestones": art.milestones,
        "total_reads": reads,
        "avg_completion_rate": _num(float(completion or 0)),
        "avg_evaluation_score": _num(float(avg_score or 0)),
    }


def _top_performers(s) -> list:
    rows = s.execute(sql_text(
        "SELECT u.id AS user_id, u.name, u.photo_url, "
        "  COUNT(ua.id) FILTER (WHERE ua.status IN ('read','summarized','evaluated'))::int AS articles_read, "
        "  COUNT(ua.id)::int AS total_assigned, "
        "  ROUND(AVG(e.score)::numeric, 2) AS avg_score, "
        "  ROUND(CASE WHEN COUNT(ua.id) > 0 "
        "    THEN COUNT(ua.id) FILTER (WHERE ua.status IN ('read','summarized','evaluated'))::numeric "
        "         / COUNT(ua.id) ELSE 0 END, 2) AS completion_rate "
        "FROM users u "
        "LEFT JOIN user_articles ua ON ua.user_id = u.id "
        "LEFT JOIN evaluations e ON e.user_article_id = ua.id AND e.score IS NOT NULL "
        "WHERE u.role = 'student' "
        "GROUP BY u.id, u.name, u.photo_url "
        "ORDER BY articles_read DESC, avg_score DESC NULLS LAST LIMIT 5")).mappings().all()
    return [{"user_id": str(r["user_id"]), "name": r["name"], "photo_url": r["photo_url"],
             "articles_read": r["articles_read"], "total_assigned": r["total_assigned"],
             "avg_score": _num(_f(r["avg_score"])),
             "completion_rate": _num(float(r["completion_rate"]))} for r in rows]


def _recent_activity_global(s) -> list:
    rows = s.execute(sql_text(
        "SELECT ua.read_date, ua.summary_date, ua.evaluation_date, u.name, u.photo_url, "
        "       a.id AS article_id, a.title, "
        "       (SELECT MAX(e.score) FROM evaluations e "
        "         WHERE e.user_article_id = ua.id AND e.score IS NOT NULL) AS best "
        "FROM user_articles ua "
        "LEFT JOIN users u ON u.id = ua.user_id "
        "LEFT JOIN articles a ON a.id = ua.article_id "
        "WHERE ua.read_date IS NOT NULL OR ua.summary_date IS NOT NULL OR ua.evaluation_date IS NOT NULL "
        "ORDER BY ua.updated_at DESC LIMIT 80")).mappings().all()
    events = []
    for r in rows:
        base = {"user_name": r["name"] or "Unknown", "user_photo": r["photo_url"] or None,
                "article_id": str(r["article_id"]) if r["article_id"] else None,
                "article_title": r["title"] or "Unknown article"}
        if r["read_date"]:
            events.append({**base, "action": "read", "score": None, "date": r["read_date"]})
        if r["summary_date"]:
            events.append({**base, "action": "summarized", "score": None, "date": r["summary_date"]})
        if r["evaluation_date"]:
            events.append({**base, "action": "evaluated", "score": _num(_f(r["best"])),
                           "date": r["evaluation_date"]})
    events.sort(key=lambda e: e["date"], reverse=True)   # stable, like Array.prototype.sort
    return [{**e, "date": e["date"].isoformat()} for e in events[:20]]


def _article_read_stats(s) -> dict:
    rows = s.execute(sql_text(
        "SELECT a.id AS article_id, a.title, "
        "  COUNT(DISTINCT ua.id) FILTER (WHERE ua.status IN ('read','summarized','evaluated'))::int AS times_read, "
        "  ROUND(AVG(ar.rating)::numeric, 2) AS avg_rating "
        "FROM articles a "
        "LEFT JOIN user_articles ua ON ua.article_id = a.id "
        "LEFT JOIN article_ratings ar ON ar.article_id = a.id "
        "GROUP BY a.id, a.title")).mappings().all()
    items = [{"article_id": str(r["article_id"]), "title": r["title"], "times_read": r["times_read"],
              "avg_rating": _num(_f(r["avg_rating"]))} for r in rows]
    by_reads = sorted(items, key=lambda a: -a["times_read"])
    return {"most": [a for a in by_reads if a["times_read"] > 0][:10],
            "least": by_reads[-10:][::-1]}


def _monthly_progress(s) -> list:
    rows = s.execute(sql_text("""
        WITH months AS (
          SELECT generate_series(
            DATE_TRUNC('month', NOW() - INTERVAL '11 months'),
            DATE_TRUNC('month', NOW()),
            '1 month'
          )::date AS month
        ),
        reads AS (
          SELECT DATE_TRUNC('month',
                   COALESCE(read_date, evaluation_date, summary_date, updated_at)
                 )::date AS month,
                 COUNT(*)::int AS cnt
          FROM user_articles
          WHERE status IN ('read','summarized','evaluated')
          GROUP BY 1
        ),
        evals AS (
          SELECT DATE_TRUNC('month', COALESCE(ua.evaluation_date, ua.updated_at))::date AS month,
                 COUNT(*)::int AS cnt,
                 ROUND(AVG(e.score)::numeric, 2) AS avg_score
          FROM user_articles ua
          LEFT JOIN evaluations e ON e.user_article_id = ua.id AND e.score IS NOT NULL
          WHERE ua.status = 'evaluated'
          GROUP BY 1
        )
        SELECT TO_CHAR(m.month, 'YYYY-MM') AS month,
               COALESCE(r.cnt, 0)          AS total_reads,
               COALESCE(ev.cnt, 0)         AS total_evaluations,
               ev.avg_score
        FROM months m
        LEFT JOIN reads r  ON r.month  = m.month
        LEFT JOIN evals ev ON ev.month = m.month
        ORDER BY m.month ASC""")).mappings().all()
    return [{"month": r["month"], "total_reads": r["total_reads"],
             "total_evaluations": r["total_evaluations"],
             "avg_score": _num(_f(r["avg_score"]))} for r in rows]


@prionread_bp.route("/api/admin/dashboard", methods=["GET"])
@pr_admin
@_guard()
def admin_dashboard():
    if request.args.get("refresh") != "true":
        if _cache["data"] is not None and time.time() - _cache["at"] < _CACHE_TTL:
            return jsonify({**_cache["data"], "_cached": True})
    s = db_session()
    try:
        articles = _article_read_stats(s)
        result = {
            "global_stats": _global_stats(s),
            "top_performers": _top_performers(s),
            "recent_activity_global": _recent_activity_global(s),
            "articles_most_read": articles["most"],
            "articles_least_read": articles["least"],
            "monthly_progress": _monthly_progress(s),
        }
    finally:
        s.close()
    _cache.update(at=time.time(), data=result)
    return jsonify(result)
