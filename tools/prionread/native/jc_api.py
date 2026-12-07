"""/prionread/api/articles/<articleId>/jc and /prionread/api/jc/files/<fileId>/url
— replaces routes/jc.js + controllers/jcController.js.

Read-only view of PrionVault's Journal Club tables
(prionvault_jc_presentation / prionvault_jc_file) so students can browse
the slides the lab presented for an article."""
from __future__ import annotations

import logging

from flask import jsonify
from sqlalchemy import text as sql_text

from .. import prionread_bp
from . import articles_api as aa
from .articles_api import guard, tx
from .core import is_uuid, iso, jerr, pr_auth

logger = logging.getLogger(__name__)

_tables_ready = None        # memo: a deployment without PrionVault's migrations has no JC tables


def _ensure_tables() -> bool:
    global _tables_ready
    if _tables_ready is None:
        try:
            with tx() as s:
                _tables_ready = s.execute(sql_text(
                    "SELECT 1 FROM information_schema.columns WHERE table_schema = 'public' "
                    "AND table_name = 'prionvault_jc_presentation' AND column_name = 'id' LIMIT 1"
                )).first() is not None
        except Exception:
            _tables_ready = False
    return _tables_ready


@prionread_bp.route("/api/articles/<articleId>/jc", methods=["GET"], strict_slashes=False)
@pr_auth
@guard()
def jc_for_article(articleId):
    if not _ensure_tables() or not is_uuid(articleId):
        return jsonify({"items": []})
    with tx() as s:
        pres = s.execute(sql_text(
            "SELECT id, presented_at, presenter_name, created_at FROM prionvault_jc_presentation "
            "WHERE article_id = CAST(:aid AS uuid) ORDER BY presented_at DESC, created_at DESC"),
            {"aid": articleId}).mappings().all()
        if not pres:
            return jsonify({"items": []})
        files = s.execute(sql_text(
            "SELECT id, presentation_id, filename, size_bytes, kind, uploaded_at FROM prionvault_jc_file "
            "WHERE presentation_id = ANY(CAST(:pids AS uuid[])) ORDER BY uploaded_at ASC"),
            {"pids": [str(p["id"]) for p in pres]}).mappings().all()
    by_pres: dict = {}
    for f in files:
        by_pres.setdefault(str(f["presentation_id"]), []).append({
            "id": str(f["id"]), "filename": f["filename"],
            "size_bytes": int(f["size_bytes"]) if f["size_bytes"] else None,
            "kind": f["kind"], "uploaded_at": iso(f["uploaded_at"])})
    return jsonify({"items": [{
        "id": str(p["id"]), "presented_at": iso(p["presented_at"]), "presenter_name": p["presenter_name"],
        "created_at": iso(p["created_at"]), "files": by_pres.get(str(p["id"]), [])} for p in pres]})


@prionread_bp.route("/api/jc/files/<fileId>/url", methods=["GET"])
@pr_auth
@guard()
def jc_file_url(fileId):
    if not _ensure_tables():
        return jerr("JC not available", 404)
    if not is_uuid(fileId):
        return jerr("File not found", 404)
    with tx() as s:
        row = s.execute(sql_text("SELECT dropbox_path FROM prionvault_jc_file WHERE id = CAST(:f AS uuid)"),
                        {"f": fileId}).first()
    if not row:
        return jerr("File not found", 404)
    try:
        return jsonify({"url": aa.dbx_link(row[0])})
    except Exception as exc:
        logger.error("[jc:getJcFileUrl] Dropbox link failed: %s", exc)
        return jerr("Dropbox unavailable", 502)
