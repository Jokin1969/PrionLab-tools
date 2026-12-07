"""/prionread/api/auth/* — replaces prionread/backend/controllers/authController.js.

There is no separate PrionRead account any more: logging in here IS
logging in to PrionLab (same users, same passwords, same session)."""
import re

from flask import jsonify, request, session

from .. import prionread_bp
from .core import current_user, jerr, pr_admin, pr_auth

_EMAIL = re.compile(r"^[^\s@]+@[^\s@]+\.[^\s@]+$")


def _public(u: dict, *keys) -> dict:
    return {k: u.get(k) for k in keys}


@prionread_bp.route("/api", methods=["GET"])
@prionread_bp.route("/api/", methods=["GET"])
def api_root():
    return jsonify({"message": "PrionRead API v1"})


@prionread_bp.route("/api/auth/login", methods=["POST"])
def auth_login():
    """Kept so the UI's own login form still works: it signs in to PrionLab."""
    data = request.get_json(silent=True) or {}
    email = (data.get("email") or "").strip()
    password = data.get("password") or ""
    if not email:
        return jerr("Email is required")
    if not password:
        return jerr("Password is required")
    from core import auth as core_auth
    user = core_auth._authenticate(email, password)
    if not user:
        return jerr("Invalid credentials", 401)
    session["logged_in"] = True
    session["username"] = user.get("username", email)
    session["role"] = user.get("role", "reader")
    session["full_name"] = user.get("full_name", email)
    session["language"] = user.get("language", "es")
    session["is_prionvault_admin"] = user.get("is_prionvault_admin", "false")
    session["pwv"] = core_auth.pw_fingerprint(user.get("password_hash", ""))
    session["pwv_u"] = session["username"]
    uid = core_auth._lookup_db_user_id(session["username"])
    if uid:
        session["user_id"] = uid
    session.permanent = True
    me = current_user()
    if not me:
        return jerr("Invalid credentials", 401)
    return jsonify({"token": "session", "user": _public(me, "id", "name", "email", "role", "photo_url")})


@prionread_bp.route("/api/auth/me", methods=["GET"])
@pr_auth
def auth_me():
    return jsonify({"user": current_user(), "native": True})


@prionread_bp.route("/api/auth/change-password", methods=["POST"])
@pr_auth
def auth_change_password():
    data = request.get_json(silent=True) or {}
    cur, new = data.get("currentPassword") or "", data.get("newPassword") or ""
    if not cur:
        return jerr("Current password is required")
    if not new:
        return jerr("New password is required")
    from core import auth as core_auth
    from core.users import get_user, update_user
    problem = core_auth._password_quality_error(new)
    if problem:
        return jerr(str(problem))
    username = session.get("username")
    user = get_user(username) if username else None
    if not user:
        return jerr("User not found", 404)
    if not core_auth.verify_password(cur, user.get("password_hash", "")):
        return jerr("Current password is incorrect", 401)
    new_hash = core_auth.hash_password(new)
    update_user(username, {"password_hash": new_hash, "must_change_pw": ""})
    session["pwv"] = core_auth.pw_fingerprint(new_hash)   # keep this session alive
    return jsonify({"success": True})


@prionread_bp.route("/api/auth/register", methods=["POST"])
@pr_admin
def auth_register():
    """Accounts are created in PrionLab (Admin → Usuarios); the UI's
    "new user" form is served by admin_users_api.create_user instead."""
    from .admin_users_api import create_user_from_payload
    return create_user_from_payload(request.get_json(silent=True) or {})
