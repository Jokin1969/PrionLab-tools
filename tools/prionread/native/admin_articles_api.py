"""/prionread/api/admin/articles/* (+ /admin/sync/backfill-status) — replaces
controllers/adminArticleController.js, articleController.verifyArticlePDFs and
the article routes written inline in routes/admin.js."""
from __future__ import annotations

import datetime as _dt
import io
import logging
import re

from flask import Response, jsonify, request
from sqlalchemy import text as sql_text

from .. import prionread_bp
from . import articles_api as aa
from .articles_api import guard, round2, tx
from .core import is_uuid, jerr, new_id, pr_admin, row_json

logger = logging.getLogger(__name__)

_READ = "ua.status IN ('read','summarized','evaluated')"


# ── GET /api/admin/articles/analytics ───────────────────────────────────────

def _article_filter(q) -> tuple:
    conds, params = [], {}
    if q.get("year"):
        y = aa._parse_int(q["year"])
        if not aa._is_nan(y):
            conds.append("a.year = :f_year")
            params["f_year"] = y
    if q.get("tag"):
        conds.append(":f_tag = ANY(a.tags)")
        params["f_tag"] = q["tag"].strip()
    return " AND ".join(conds), params


@prionread_bp.route("/api/admin/articles/analytics", methods=["GET"])
@pr_admin
@guard()
def admin_articles_analytics():
    cond, params = _article_filter(request.args)
    where = f" WHERE {cond}" if cond else ""
    also = f" AND {cond}" if cond else ""
    rate = (f"CASE WHEN COUNT(ua.id) > 0 THEN COUNT(ua.id) FILTER (WHERE {_READ})::numeric / COUNT(ua.id) "
            "ELSE 0 END")
    with tx() as s:
        def q(sql):
            return s.execute(sql_text(sql), params).mappings().all()
        totals = q("SELECT COUNT(*)::int AS total, COUNT(*) FILTER (WHERE is_milestone)::int AS milestones "
                   f"FROM articles a{where}")[0]
        by_year = q(f"SELECT a.year, COUNT(*)::int AS count FROM articles a{where} "
                    "GROUP BY a.year ORDER BY a.year DESC")
        by_tag = q("SELECT tag, COUNT(*)::int AS count FROM articles a CROSS JOIN LATERAL UNNEST(a.tags) AS tag"
                   f"{where} GROUP BY tag ORDER BY count DESC LIMIT 30")
        completion = q("SELECT a.is_milestone, COUNT(ua.id)::int AS total_assigned, "
                       f"COUNT(ua.id) FILTER (WHERE {_READ})::int AS total_read FROM articles a "
                       f"LEFT JOIN user_articles ua ON ua.article_id = a.id{where} GROUP BY a.is_milestone")
        ratings = q("SELECT a.is_milestone, ROUND(AVG(ar.rating)::numeric, 2) AS avg_rating FROM articles a "
                    f"LEFT JOIN article_ratings ar ON ar.article_id = a.id{where} GROUP BY a.is_milestone")
        unassigned = q("SELECT a.id, a.title, a.authors, a.year, a.is_milestone, a.priority FROM articles a "
                       f"WHERE a.id NOT IN (SELECT DISTINCT article_id FROM user_articles){also} "
                       "ORDER BY a.is_milestone DESC, a.priority DESC")
        under = q("SELECT a.id, a.title, COUNT(ua.id)::int AS times_assigned, "
                  f"COUNT(ua.id) FILTER (WHERE {_READ})::int AS times_read, "
                  f"ROUND({rate}, 2) AS completion_rate, ROUND(AVG(ar.rating)::numeric, 2) AS avg_rating "
                  "FROM articles a LEFT JOIN user_articles ua ON ua.article_id = a.id "
                  f"LEFT JOIN article_ratings ar ON ar.article_id = a.id{where} GROUP BY a.id, a.title "
                  f"HAVING COUNT(ua.id) > 0 AND ({rate} < 0.3 OR AVG(ar.rating) < 3.0) "
                  "ORDER BY completion_rate ASC, avg_rating ASC NULLS LAST LIMIT 10")

    def ratio(r):
        return round2(r["total_read"] / r["total_assigned"]) if r and r["total_assigned"] > 0 else 0
    comp = {bool(r["is_milestone"]): r for r in completion}
    total_assigned = sum(r["total_assigned"] for r in completion)
    total_read = sum(r["total_read"] for r in completion)
    rated = [float(r["avg_rating"]) for r in ratings if r["avg_rating"]]
    rating_map = {bool(r["is_milestone"]): float(r["avg_rating"] or 0) for r in ratings}
    return jsonify({
        "total_articles": totals["total"], "total_milestones": totals["milestones"],
        "articles_by_year": [row_json(r) for r in by_year],
        "articles_by_tag": [row_json(r) for r in by_tag],
        "completion_rates": {"overall": round2(total_read / total_assigned) if total_assigned > 0 else 0,
                             "milestones": ratio(comp.get(True)), "regular": ratio(comp.get(False))},
        "avg_ratings": {"overall": round2(sum(rated) / len(rated)) if rated else None,
                        "milestones": rating_map.get(True) or None,
                        "regular": rating_map.get(False) or None},
        "unassigned_articles": [row_json(r) for r in unassigned],
        "underperforming_articles": [
            {**row_json(r), "completion_rate": float(r["completion_rate"]),
             "avg_rating": float(r["avg_rating"]) if r["avg_rating"] is not None else None}
            for r in under],
    })


# ── GET /api/admin/articles/assignments-matrix ──────────────────────────────

@prionread_bp.route("/api/admin/articles/assignments-matrix", methods=["GET"])
@pr_admin
@guard()
def admin_articles_assignments_matrix():
    with tx() as s:
        assignments = s.execute(sql_text(
            "SELECT id, article_id, user_id, status::text AS status, summary_date, evaluation_date "
            "FROM user_articles")).mappings().all()
        students = s.execute(sql_text(
            "SELECT id, name FROM users WHERE role = 'student' ORDER BY name ASC")).mappings().all()
    matrix: dict = {}
    for ua in assignments:
        # The dot reflects the phases really completed, even if `status` lags.
        status = ("evaluated" if ua["evaluation_date"] else
                  "summarized" if ua["summary_date"] else ua["status"])
        matrix.setdefault(str(ua["article_id"]), {})[str(ua["user_id"])] = {"id": str(ua["id"]), "status": status}
    return jsonify({"matrix": matrix, "students": [row_json(r) for r in students]})


# ── POST /api/admin/articles/verify-pdfs ────────────────────────────────────

@prionread_bp.route("/api/admin/articles/verify-pdfs", methods=["POST"])
@pr_admin
@guard()
def admin_articles_verify_pdfs():
    """Full scan: linked PDFs still there? unlinked ones waiting in Dropbox?

    Node asked Dropbox about every article in parallel; here the PrionVault
    folder is listed once and each path is looked up in that listing."""
    with tx() as s:
        articles = s.execute(sql_text(
            "SELECT id, title, doi, pubmed_id, year, dropbox_path FROM articles ORDER BY title ASC"
        )).mappings().all()
    try:
        in_dropbox = {f["path"].lower() for f in aa.dbx_list()}
    except Exception:
        in_dropbox = set()

    def exists(path):
        return bool(path) and path.lower() in in_dropbox

    def link(aid, path, clear_link):
        aa._set_columns(aid, {"dropbox_path": path, **({"dropbox_link": None} if clear_link else {})})

    results = []
    for a in articles:
        aid = str(a["id"])
        base = {"id": aid, "title": a["title"], "doi": a["doi"], "pubmed_id": a["pubmed_id"]}
        has_ident = bool(a["doi"] or a["pubmed_id"])
        expected = aa.dropbox_path({**dict(a), "id": aid}) if has_ident else None
        current = a["dropbox_path"]
        if current:
            if not current.startswith(aa.ROOT_FOLDER):          # path from an old folder layout
                if expected and exists(expected):
                    link(aid, expected, True)
                    results.append({**base, "status": "stale_fixed", "old_path": current,
                                    "dropbox_path": expected})
                else:
                    results.append({**base, "status": "stale_path", "dropbox_path": current})
            else:
                results.append({**base, "status": "ok" if exists(current) else "missing",
                                "dropbox_path": current})
        elif has_ident:
            if exists(expected):
                link(aid, expected, False)
                results.append({**base, "status": "linked", "dropbox_path": expected})
            else:
                results.append({**base, "status": "no_pdf", "dropbox_path": None})
        else:
            results.append({**base, "status": "no_identifier", "dropbox_path": None})

    def count(status):
        return sum(1 for r in results if r["status"] == status)
    return jsonify({"results": results, "summary": {
        "ok": count("ok"), "missing": count("missing"), "linked": count("linked"),
        "stale_fixed": count("stale_fixed"), "stale_path": count("stale_path"),
        "no_pdf": count("no_pdf"), "total": len(results)}})


# ── GET /api/admin/articles/find-duplicates ─────────────────────────────────

def _tokens(value) -> frozenset:
    return frozenset(re.sub(r"[^a-z0-9\s]", " ", (value or "").lower()).split())


def _norm_doi(doi) -> str:
    return re.sub(r"^https?://(dx\.)?doi\.org/", "", (doi or "").strip().lower())


@prionread_bp.route("/api/admin/articles/find-duplicates", methods=["GET"])
@pr_admin
@guard()
def admin_articles_find_duplicates():
    with tx() as s:
        rows = s.execute(sql_text("SELECT id, title, authors, year, journal, doi, pubmed_id FROM articles "
                                  "ORDER BY created_at, id")).mappings().all()
    arts = [row_json(r) for r in rows]
    toks = [_tokens(a["title"]) for a in arts]
    dois = [_norm_doi(a["doi"]) for a in arts]
    pmids = [(a["pubmed_id"] or "").strip() for a in arts]
    pairs = []
    for i in range(len(arts)):
        ta, na = toks[i], len(toks[i])
        for j in range(i + 1, len(arts)):
            reasons, score = [], 0.0
            if dois[i] and dois[i] == dois[j]:
                reasons.append("DOI idéntico")
                score = 1.0
            if pmids[i] and pmids[i] == pmids[j]:
                reasons.append("PMID idéntico")
                score = 1.0
            nb = len(toks[j])
            # Jaccard ≥ 0.75 is impossible when the sizes differ by more than that.
            if na and nb and min(na, nb) >= 0.75 * max(na, nb):
                inter = len(ta & toks[j])
                title_score = inter / (na + nb - inter)
                if title_score >= 0.75:
                    reasons.append(f"Título similar ({int(title_score * 100 + 0.5)}%)")
                    score = max(score, title_score)
            if reasons:
                pairs.append({"a": arts[i], "b": arts[j], "score": round2(score), "reasons": reasons})
    pairs.sort(key=lambda p: -p["score"])
    return jsonify({"pairs": pairs, "total": len(pairs)})


# ── GET /api/admin/articles/<articleId>/engagement ──────────────────────────

@prionread_bp.route("/api/admin/articles/<articleId>/engagement", methods=["GET"])
@pr_admin
@guard()
def admin_articles_engagement(articleId):
    if not is_uuid(articleId):
        return jerr("Article not found", 404)
    p = {"aid": articleId}
    with tx() as s:
        article = s.execute(sql_text(
            "SELECT id, title, authors, year, is_milestone, priority, tags FROM articles "
            "WHERE id = CAST(:aid AS uuid)"), p).mappings().first()
        if not article:
            return jerr("Article not found", 404)
        uas = s.execute(sql_text(
            "SELECT ua.id, ua.user_id, ua.status::text AS status, ua.read_date, "
            "u.id AS u_id, u.name AS u_name, u.photo_url AS u_photo, "
            "(SELECT MAX(e.score) FROM evaluations e WHERE e.user_article_id = ua.id "
            " AND e.score IS NOT NULL) AS best_score "
            "FROM user_articles ua LEFT JOIN users u ON u.id = ua.user_id "
            "WHERE ua.article_id = CAST(:aid AS uuid) ORDER BY ua.created_at DESC"), p).mappings().all()
        ratings = s.execute(sql_text("SELECT user_id, rating, comment FROM article_ratings "
                                     "WHERE article_id = CAST(:aid AS uuid)"), p).mappings().all()
        avg_days = s.execute(sql_text(
            "SELECT ROUND(AVG(EXTRACT(EPOCH FROM (read_date::timestamp - created_at)) / 86400)::numeric, 1) "
            "FROM user_articles WHERE article_id = CAST(:aid AS uuid) AND read_date IS NOT NULL"), p).scalar()
        avg_score = s.execute(sql_text(
            "SELECT ROUND(AVG(e.score)::numeric, 2) FROM evaluations e "
            "JOIN user_articles ua ON ua.id = e.user_article_id "
            "WHERE ua.article_id = CAST(:aid AS uuid) AND e.score IS NOT NULL"), p).scalar()
        distrib = s.execute(sql_text(
            "SELECT rating::int AS rating, COUNT(*)::int AS count FROM article_ratings "
            "WHERE article_id = CAST(:aid AS uuid) GROUP BY rating"), p).all()
    rating_by_user = {str(r["user_id"]): r for r in ratings}
    counts = {"read": 0, "summarized": 0, "evaluated": 0, "pending": 0}
    for ua in uas:
        counts[ua["status"]] = counts.get(ua["status"], 0) + 1
    total = len(uas)
    total_read = counts["read"] + counts["summarized"] + counts["evaluated"]
    dmap = {r[0]: r[1] for r in distrib}
    engagement = []
    for ua in uas:
        ur = rating_by_user.get(str(ua["user_id"]))
        engagement.append({
            "user": ({"id": str(ua["u_id"]), "name": ua["u_name"], "photo_url": ua["u_photo"]}
                     if ua["u_id"] else None),
            "status": ua["status"],
            "read_date": ua["read_date"].isoformat() if ua["read_date"] else None,
            "evaluation_score": float(ua["best_score"]) if ua["best_score"] is not None else None,
            "rating": (ur["rating"] or None) if ur else None,
            "comment": (ur["comment"] or None) if ur else None,
        })
    return jsonify({
        "article": row_json(article),
        "assignment_stats": {"total_assigned": total, "total_read": total_read,
                             "total_evaluated": counts["evaluated"],
                             "completion_rate": round2(total_read / total) if total > 0 else 0},
        "user_engagement": engagement,
        "ratings_distribution": {str(n): dmap.get(n, 0) for n in (5, 4, 3, 2, 1)},
        "avg_time_to_read_days": float(avg_days) if avg_days is not None else None,
        "avg_evaluation_score": float(avg_score) if avg_score is not None else None,
    })


# ── POST /api/admin/articles/<articleId>/assign-to-all ──────────────────────

@prionread_bp.route("/api/admin/articles/<articleId>/assign-to-all", methods=["POST"])
@pr_admin
@guard()
def admin_articles_assign_to_all(articleId):
    if not is_uuid(articleId):
        return jerr("Article not found", 404)
    with tx() as s:
        if not s.execute(sql_text("SELECT 1 FROM articles WHERE id = CAST(:a AS uuid)"),
                         {"a": articleId}).first():
            return jerr("Article not found", 404)
        students = [str(r[0]) for r in s.execute(sql_text("SELECT id FROM users WHERE role = 'student'"))]
        if not students:
            return jsonify({"assigned_to": 0})
        assigned = {str(r[0]) for r in s.execute(sql_text(
            "SELECT user_id FROM user_articles WHERE article_id = CAST(:a AS uuid) "
            "AND user_id = ANY(CAST(:u AS uuid[]))"), {"a": articleId, "u": students})}
        todo = [u for u in students if u not in assigned]
        for uid in todo:
            s.execute(sql_text(
                "INSERT INTO user_articles (id, user_id, article_id, status, created_at, updated_at) "
                "VALUES (CAST(:i AS uuid), CAST(:u AS uuid), CAST(:a AS uuid), 'pending', now(), now())"),
                {"i": new_id(), "u": uid, "a": articleId})
    return jsonify({"assigned_to": len(todo), "already_assigned": len(assigned)}), 201


# ── POST /api/admin/sync/backfill-status ────────────────────────────────────

_RANK = {"pending": 0, "read": 1, "summarized": 2, "evaluated": 3}


def _award_bonus(user_id: str, article_id: str) -> bool:
    """Credit the bonus minutes of a completed article once; True if created.

    Uses bonus_api's own helper (which also e-mails the student) when that
    module provides one; otherwise only records the credit."""
    try:
        from . import bonus_api
        fn = getattr(bonus_api, "award_bonus_credit", None)
    except ImportError:
        fn = None
    if fn is not None:
        r = fn(user_id, article_id)
        if isinstance(r, dict):
            return bool(r.get("created"))
        if isinstance(r, (tuple, list)):
            return any(x is True for x in r)
        return r is True
    with tx() as s:
        pages = s.execute(sql_text("SELECT pdf_pages FROM articles WHERE id = CAST(:a AS uuid)"),
                          {"a": article_id}).first()
        if pages is None:
            raise LookupError(f"Article {article_id} not found")
        pages = pages[0] or 10                       # DEFAULT_PAGES
        row = s.execute(sql_text(
            "INSERT INTO bonus_credits (id, user_id, article_id, pages, minutes_earned, created_at, updated_at) "
            "VALUES (CAST(:i AS uuid), CAST(:u AS uuid), CAST(:a AS uuid), :p, :m, now(), now()) "
            "ON CONFLICT (user_id, article_id) DO NOTHING RETURNING id"),
            {"i": new_id(), "u": user_id, "a": article_id, "p": pages, "m": pages * 5}).first()
    return row is not None


@prionread_bp.route("/api/admin/sync/backfill-status", methods=["POST"])
@pr_admin
@guard("Error during status backfill")
def admin_sync_backfill_status():
    """Repairs assignments stuck at 'read' that are really summarized/evaluated."""
    with tx() as s:
        candidates = s.execute(sql_text(
            "SELECT ua.id, ua.user_id, ua.article_id, ua.status::text AS status, ua.read_date, "
            "ua.summary_date, ua.evaluation_date, EXISTS (SELECT 1 FROM article_ratings r "
            " WHERE r.user_id = ua.user_id AND r.article_id = ua.article_id) AS rated "
            "FROM user_articles ua WHERE ua.summary_date IS NOT NULL OR ua.evaluation_date IS NOT NULL"
        )).mappings().all()
    fixed = bonus_awarded = 0
    for ua in candidates:
        complete = bool(ua["summary_date"] and ua["evaluation_date"] and ua["rated"])
        target = "evaluated" if complete else "summarized" if ua["summary_date"] else None
        if target and _RANK.get(ua["status"], 0) < _RANK[target]:
            with tx() as s:
                s.execute(sql_text(
                    "UPDATE user_articles SET status = CAST(:st AS enum_user_articles_status), "
                    "read_date = COALESCE(read_date, CURRENT_DATE), updated_at = now() "
                    "WHERE id = CAST(:id AS uuid)"), {"st": target, "id": str(ua["id"])})
            fixed += 1
        if complete:
            try:
                if _award_bonus(str(ua["user_id"]), str(ua["article_id"])):
                    bonus_awarded += 1
            except Exception:
                logger.debug("backfill: bonus not awarded", exc_info=True)
    return jsonify({"ok": True, "checked": len(candidates), "fixed": fixed, "bonus_awarded": bonus_awarded})


# ── POST /api/admin/articles/export-word ────────────────────────────────────

_C_TITLE, _C_META, _C_JOURNAL, _C_ABST, _C_BORDER = "0F3460", "2563EB", "64748B", "374151", "E2E8F0"


def _truncate(text, words: int = 60):
    if not text:
        return None
    parts = str(text).strip().split()
    return str(text).strip() if len(parts) <= words else " ".join(parts[:words]) + "…"


def _build_docx(articles: list) -> bytes:
    """The article-selection checklist, laid out as the Node `docx` version:
    title with a blue rule, a subtitle, and a borderless two-column table
    (☐ | title, authors, journal · year, abstract cut at 60 words)."""
    from docx import Document
    from docx.enum.table import WD_CELL_VERTICAL_ALIGNMENT
    from docx.enum.text import WD_ALIGN_PARAGRAPH
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn
    from docx.shared import Inches, Pt, RGBColor, Twips

    def run(par, text, half_points, color, bold=False, italic=False):
        r = par.add_run(text)
        r.font.size = Pt(half_points / 2)
        r.font.color.rgb = RGBColor.from_string(color)
        r.bold = bold or None
        r.italic = italic or None
        return r

    def spacing(par, before=0, after=0):
        par.paragraph_format.space_before = Twips(before)
        par.paragraph_format.space_after = Twips(after)

    def edge(tag, style, size, color, space=None):
        el = OxmlElement(f"w:{tag}")
        el.set(qn("w:val"), style)
        el.set(qn("w:sz"), str(size))
        el.set(qn("w:color"), color)
        el.set(qn("w:space"), str(space or 0))
        return el

    def cell_format(cell, width, separator, margins):
        tc_pr = cell._tc.get_or_add_tcPr()
        cell.width = Twips(width)
        borders = OxmlElement("w:tcBorders")
        for side in ("top", "left", "bottom", "right"):
            if side == "bottom" and separator:
                borders.append(edge(side, "single", 1, _C_BORDER))
            else:
                borders.append(edge(side, "none", 0, "FFFFFF"))
        tc_pr.append(borders)
        mar = OxmlElement("w:tcMar")
        for side, inches in zip(("top", "left", "bottom", "right"), margins):
            el = OxmlElement(f"w:{side}")
            el.set(qn("w:w"), str(int(round(inches * 1440))))
            el.set(qn("w:type"), "dxa")
            mar.append(el)
        tc_pr.append(mar)

    doc = Document()
    sec = doc.sections[0]
    sec.top_margin = sec.bottom_margin = Inches(1)
    sec.left_margin = sec.right_margin = Inches(1.1)

    title = doc.add_paragraph()
    run(title, "Selección de artículos", 36, _C_TITLE, bold=True)
    spacing(title, after=80)
    p_bdr = OxmlElement("w:pBdr")
    p_bdr.append(edge("bottom", "single", 4, _C_META, space=6))
    title._p.get_or_add_pPr().append(p_bdr)

    n = len(articles)
    sub = doc.add_paragraph()
    run(sub, f"{n} artículo{'s' if n != 1 else ''} — marca los que seleccionas y devuelve el documento",
        18, _C_JOURNAL, italic=True)
    spacing(sub, after=240)

    table = doc.add_table(rows=n, cols=2)
    table.autofit = False
    tbl_pr = table._tbl.tblPr
    tbl_w = tbl_pr.find(qn("w:tblW"))
    if tbl_w is None:
        tbl_w = OxmlElement("w:tblW")
        tbl_pr.append(tbl_w)
    tbl_w.set(qn("w:w"), "5000")
    tbl_w.set(qn("w:type"), "pct")
    tbl_borders = OxmlElement("w:tblBorders")
    for side in ("top", "left", "bottom", "right", "insideH", "insideV"):
        tbl_borders.append(edge(side, "none", 0, "FFFFFF"))
    tbl_pr.append(tbl_borders)

    for idx, a in enumerate(articles):
        last = idx == n - 1
        authors = a.get("authors")
        authors = ", ".join(str(x) for x in authors) if isinstance(authors, list) else (authors or "")
        journal = " · ".join(str(x) for x in (a.get("journal"), a.get("year")) if x)
        abstract = _truncate(a.get("abstract"))
        box, content = table.rows[idx].cells

        par = box.paragraphs[0]
        run(par, "☐", 28, "374151")
        par.alignment = WD_ALIGN_PARAGRAPH.CENTER
        spacing(par, before=40)
        box.vertical_alignment = WD_CELL_VERTICAL_ALIGNMENT.TOP
        cell_format(box, 420, not last, (0.05, 0.05, 0.1, 0.05))

        par = content.paragraphs[0]
        run(par, str(a.get("title") or "(Sin título)"), 24, _C_TITLE, bold=True)
        spacing(par, after=40)
        if authors:
            par = content.add_paragraph()
            run(par, str(authors), 19, _C_META)
            spacing(par, after=30)
        if journal:
            par = content.add_paragraph()
            run(par, journal, 18, _C_JOURNAL, italic=True)
            spacing(par, after=50 if abstract else 0)
        if abstract:
            par = content.add_paragraph()
            run(par, abstract, 17, _C_ABST)
            spacing(par, after=0)
        cell_format(content, 9060, not last, (0.08, 0.1, 0.12, 0.1))

    buf = io.BytesIO()
    doc.save(buf)
    return buf.getvalue()


@prionread_bp.route("/api/admin/articles/export-word", methods=["POST"])
@pr_admin
def admin_articles_export_word():
    try:
        body = request.get_json(silent=True)
        body = body if isinstance(body, dict) else {}
        ids = body.get("articleIds") if isinstance(body.get("articleIds"), list) else None
        if ids is not None:
            # IDs are preferred (small request); the page's ordering is kept.
            wanted = [str(i) for i in ids if is_uuid(i)]
            with tx() as s:
                rows = s.execute(sql_text(
                    "SELECT id, title, authors, journal, year, abstract FROM articles "
                    "WHERE id = ANY(CAST(:ids AS uuid[])) ORDER BY title ASC"), {"ids": wanted}).mappings().all()
            order = {i: n for n, i in enumerate(wanted)}
            articles = sorted((row_json(r) for r in rows), key=lambda a: order.get(a["id"], 0))
        else:
            articles = [a for a in body.get("articles") or [] if isinstance(a, dict)] \
                if isinstance(body.get("articles"), list) else []
        if not articles:
            return jerr("No articles provided", 400)
        data = _build_docx(articles)
        stamp = _dt.datetime.utcnow().strftime("%Y-%m-%d")
        return Response(data, headers={
            "Content-Type": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            "Content-Disposition": f'attachment; filename="seleccion_articulos_{stamp}.docx"'})
    except Exception as exc:
        logger.exception("[POST /admin/articles/export-word]")
        return jerr("Error generando el Word: " + str(exc), 500)
