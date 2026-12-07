"""/prionread/api/admin/reports/* — port of routes/reports.js +
controllers/reportsController.js (+ utils/pdfBuilder.js, drawn with reportlab).

    GET /api/admin/reports/global-summary?format=json|csv|pdf&start_date=&end_date=
    GET /api/admin/reports/student-progress?user_id=&format=json|csv|pdf
    GET /api/admin/reports/reading-recommendations

The Node controller makes no LLM call, so neither does this module.
"""
from __future__ import annotations

import datetime as _dt
import io
import logging
import math
import re

from flask import Response, jsonify, request
from sqlalchemy import text as sql_text

from .. import prionread_bp
from .core import db_session, iso, jerr, pr_admin, row_json

logger = logging.getLogger(__name__)

_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


# ── Helpers ─────────────────────────────────────────────────────────────────

def _jsround(x: float) -> int:
    """Math.round (halves go up)."""
    return math.floor(x + 0.5)


def _round2(x: float) -> float:
    return _jsround(x * 100) / 100


def _today() -> str:
    return _dt.datetime.now(_dt.timezone.utc).date().isoformat()


def _parse_date_range(args):
    """(start, end, label) or raises ValueError with the Node message."""
    start = args.get("start_date") or None
    end = args.get("end_date") or None
    if start and not _DATE.match(start):
        raise ValueError("start_date must be YYYY-MM-DD")
    if end and not _DATE.match(end):
        raise ValueError("end_date must be YYYY-MM-DD")
    label = (f"{start} – {end}" if start and end else
             f"From {start}" if start else
             f"Until {end}" if end else "All time")
    return start, end, label


def _date_filter(start, end, col: str = "read_date") -> str:
    parts = []
    if start:
        parts.append(f"{col} >= CAST(:start AS date)")
    if end:
        parts.append(f"{col} <= CAST(:end AS date)")
    return f"AND {' AND '.join(parts)}" if parts else ""


def _format_arg():
    fmt = (request.args.get("format") or "json").lower()
    return fmt if fmt in ("json", "csv", "pdf") else None


# ── Data loaders ────────────────────────────────────────────────────────────

def _load_global_data(start, end) -> dict:
    df = _date_filter(start, end)
    params = {k: v for k, v in (("start", start), ("end", end)) if v}
    s = db_session()
    try:
        gs = dict(s.execute(sql_text(f"""
            SELECT
              (SELECT COUNT(*)::int FROM users WHERE role = 'student')         AS total_students,
              (SELECT COUNT(*)::int FROM users WHERE role = 'admin')           AS total_admins,
              (SELECT COUNT(*)::int FROM articles)                             AS total_articles,
              (SELECT COUNT(*)::int FROM articles WHERE is_milestone)          AS total_milestones,
              (SELECT COUNT(*)::int FROM user_articles WHERE status != 'pending' {df}) AS total_reads,
              (SELECT ROUND(AVG(score)::numeric,2)
               FROM evaluations e
               JOIN user_articles ua ON ua.id = e.user_article_id
               WHERE e.score IS NOT NULL {df.replace('read_date', 'ua.evaluation_date')})
                                                                               AS avg_evaluation_score,
              (SELECT ROUND(
                 AVG(CASE WHEN total > 0 THEN read_count::numeric / total ELSE 0 END)::numeric, 4
               )
               FROM (
                 SELECT user_id,
                   COUNT(*)                                                     AS total,
                   COUNT(*) FILTER (WHERE status != 'pending' {df})           AS read_count
                 FROM user_articles GROUP BY user_id
               ) sub)                                                           AS avg_completion_rate
            """), params).mappings().first())
        students = s.execute(sql_text("""
            SELECT
              u.id, u.name, u.email,
              COUNT(ua.id)::int                                                 AS total_assigned,
              COUNT(ua.id) FILTER (WHERE ua.status != 'pending')::int          AS total_read,
              COUNT(ua.id) FILTER (WHERE ua.status = 'evaluated')::int         AS total_evaluated,
              ROUND(AVG(e.score)::numeric, 2)                                  AS avg_score,
              ROUND(
                CASE WHEN COUNT(ua.id) > 0
                  THEN COUNT(ua.id) FILTER (WHERE ua.status != 'pending')::numeric / COUNT(ua.id)
                  ELSE 0 END, 2)                                               AS completion_rate
            FROM users u
            LEFT JOIN user_articles ua ON ua.user_id = u.id
            LEFT JOIN evaluations e ON e.user_article_id = ua.id AND e.score IS NOT NULL
            WHERE u.role = 'student'
            GROUP BY u.id, u.name, u.email
            ORDER BY total_read DESC, avg_score DESC NULLS LAST""")).mappings().all()
        top = s.execute(sql_text(f"""
            SELECT
              a.id, a.title, a.year,
              COUNT(ua.id) FILTER (WHERE ua.status != 'pending' {df})::int   AS times_read,
              ROUND(AVG(ar.rating)::numeric, 2)                               AS avg_rating
            FROM articles a
            LEFT JOIN user_articles ua ON ua.article_id = a.id
            LEFT JOIN article_ratings ar ON ar.article_id = a.id
            GROUP BY a.id, a.title, a.year
            ORDER BY times_read DESC
            LIMIT 20"""), params).mappings().all()
    finally:
        s.close()

    gs["avg_evaluation_score"] = (float(gs["avg_evaluation_score"])
                                  if gs["avg_evaluation_score"] is not None else None)
    gs["avg_completion_rate"] = float(gs["avg_completion_rate"]) if gs["avg_completion_rate"] is not None else 0
    return {
        "globalStats": gs,
        "students": [{
            "id": iso(r["id"]), "name": r["name"], "email": r["email"],
            "stats": {
                "total_assigned": r["total_assigned"],
                "total_read": r["total_read"],
                "total_evaluated": r["total_evaluated"],
                "avg_score": float(r["avg_score"]) if r["avg_score"] is not None else None,
                "completion_rate": float(r["completion_rate"]),
            },
        } for r in students],
        "topArticles": [{
            "id": iso(r["id"]), "title": r["title"], "year": r["year"],
            "times_read": r["times_read"],
            "avg_rating": float(r["avg_rating"]) if r["avg_rating"] is not None else None,
        } for r in top],
    }


def _load_student_data(user_id: str):
    s = db_session()
    try:
        user = row_json(s.execute(sql_text(
            "SELECT id, name, email, photo_url, year_started FROM users WHERE id = CAST(:u AS uuid)"),
            {"u": user_id}).mappings().first())
        if not user:
            return None
        uas = s.execute(sql_text(
            "SELECT ua.id, ua.status, ua.read_date, ua.summary_date, ua.evaluation_date, ua.created_at, "
            "       a.id AS a_id, a.title, a.authors, a.year, "
            "       EXISTS (SELECT 1 FROM article_summaries sm WHERE sm.user_article_id = ua.id) AS has_summary "
            "FROM user_articles ua LEFT JOIN articles a ON a.id = ua.article_id "
            "WHERE ua.user_id = CAST(:u AS uuid) ORDER BY ua.created_at, ua.id"),
            {"u": user_id}).mappings().all()
        ev_by_ua: dict[str, list] = {}
        for e in s.execute(sql_text(
                "SELECT e.user_article_id, e.score FROM evaluations e "
                "JOIN user_articles ua ON ua.id = e.user_article_id "
                "WHERE ua.user_id = CAST(:u AS uuid) AND e.score IS NOT NULL"), {"u": user_id}).mappings().all():
            ev_by_ua.setdefault(str(e["user_article_id"]), []).append(float(e["score"]))
        rates = s.execute(sql_text(
            "SELECT user_id, "
            "  CASE WHEN COUNT(*) > 0 "
            "    THEN COUNT(*) FILTER (WHERE status != 'pending')::numeric / COUNT(*) "
            "    ELSE 0 END AS rate "
            "FROM user_articles ua "
            "JOIN users u ON u.id = ua.user_id AND u.role = 'student' "
            "GROUP BY user_id ORDER BY rate DESC")).mappings().all()
    finally:
        s.close()

    counts = {"pending": 0, "read": 0, "summarized": 0, "evaluated": 0}
    scores: list[float] = []
    for ua in uas:
        counts[ua["status"]] += 1
        scores.extend(ev_by_ua.get(str(ua["id"]), []))
    total = sum(counts.values())
    total_read = counts["read"] + counts["summarized"] + counts["evaluated"]

    history = []
    for ua in sorted((u for u in uas if u["read_date"]), key=lambda u: u["read_date"], reverse=True):
        ev = ev_by_ua.get(str(ua["id"]), [])
        completed = ua["evaluation_date"] or ua["summary_date"] or ua["read_date"]
        days = None
        if completed:
            created = ua["created_at"]
            if created.tzinfo is None:
                created = created.replace(tzinfo=_dt.timezone.utc)
            done = _dt.datetime(completed.year, completed.month, completed.day, tzinfo=_dt.timezone.utc)
            days = _jsround((done - created).total_seconds() / 86400)
        history.append({
            "article": None if ua["a_id"] is None else {
                "id": iso(ua["a_id"]), "title": ua["title"], "authors": ua["authors"], "year": ua["year"]},
            "read_date": iso(ua["read_date"]),
            "summary_created": bool(ua["has_summary"]),
            "evaluation_score": max(ev) if ev else None,
            "time_to_complete_days": days,
        })

    n = len(rates)
    my_idx = next((i for i, r in enumerate(rates) if str(r["user_id"]) == user["id"]), -1)
    return {
        "student": user,
        "stats": {
            "total_assigned": total,
            "total_read": total_read,
            "total_evaluated": counts["evaluated"],
            "avg_score": _round2(sum(scores) / len(scores)) if scores else None,
            "completion_rate": _round2(total_read / total) if total > 0 else 0,
        },
        "readingHistory": history,
        "labComparison": {
            "rank": my_idx + 1,
            "total_students": n,
            "percentile": _jsround((1 - my_idx / (n - 1)) * 100) if n > 1 else 100,
            "avg_lab_completion_rate": _jsround(sum(float(r["rate"]) for r in rates) / n * 100) if n else 0,
        },
    }


# ── CSV (json2csv defaults: quoted strings, bare numbers/booleans, \n) ──────

def _csv_cell(v) -> str:
    if v is None:
        return ""
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, int):
        return str(v)
    if isinstance(v, float):
        return str(int(v)) if v.is_integer() else repr(v)
    return '"' + str(v).replace('"', '""') + '"'


def _dig(row: dict, path: str):
    cur = row
    for part in path.split("."):
        if not isinstance(cur, dict):
            return None
        cur = cur.get(part)
    return cur


def _to_csv(fields: list[tuple[str, str]], rows: list[dict]) -> str:
    lines = [",".join(_csv_cell(label) for label, _ in fields)]
    for row in rows:
        lines.append(",".join(_csv_cell(_dig(row, path)) for _, path in fields))
    return "\n".join(lines)


def _download(body, mimetype: str, filename: str) -> Response:
    resp = Response(body, content_type=mimetype)
    resp.headers["Content-Disposition"] = f'attachment; filename="{filename}"'
    return resp


# ── PDF (same layout as utils/pdfBuilder.js) ────────────────────────────────

_PRIMARY, _GRAY, _LIGHT, _BLACK = "#1e40af", "#6b7280", "#f3f4f6", "#111827"


class _Pdf:
    """Tiny pdfkit-like cursor over a reportlab canvas (y grows downwards)."""

    def __init__(self):
        from reportlab.lib.pagesizes import A4
        from reportlab.pdfgen import canvas
        self.buf = io.BytesIO()
        self.w, self.h = A4
        self.c = canvas.Canvas(self.buf, pagesize=A4)
        self.c.setTitle("PrionRead")
        self.y = 50.0

    def _fit(self, text: str, font: str, size: float, width: float) -> str:
        from reportlab.pdfbase.pdfmetrics import stringWidth
        if width is None or stringWidth(text, font, size) <= width:
            return text
        while text and stringWidth(text + "…", font, size) > width:
            text = text[:-1]
        return text + "…"

    def text(self, value, x, y, size=10, font="Helvetica", color=_BLACK, width=None, align="left"):
        from reportlab.lib.colors import HexColor
        text = self._fit(str(value), font, size, width)
        self.c.setFont(font, size)
        self.c.setFillColor(HexColor(color))
        base = self.h - y - size * 0.82
        if align == "center" and width:
            self.c.drawCentredString(x + width / 2, base, text)
        else:
            self.c.drawString(x, base, text)

    def rect(self, x, y, w, h, color):
        from reportlab.lib.colors import HexColor
        self.c.setFillColor(HexColor(color))
        self.c.rect(x, self.h - y - h, w, h, stroke=0, fill=1)

    def line(self, y, color, width):
        from reportlab.lib.colors import HexColor
        self.c.setStrokeColor(HexColor(color))
        self.c.setLineWidth(width)
        self.c.line(50, self.h - y, self.w - 50, self.h - y)

    def header(self, title, subtitle):
        self.rect(0, 0, self.w, 70, _PRIMARY)
        self.text("PrionRead", 50, 18, 22, "Helvetica-Bold", "#ffffff")
        self.text(title, 50, 44, 11, "Helvetica", "#ffffff", width=self.w - 100)
        self.y = 90
        if subtitle:
            self.text(subtitle, 50, self.y, 10, color=_GRAY, width=self.w - 100)
            self.y += 17
        self.line(self.y, _LIGHT, 1)
        self.y += 10

    def section(self, title):
        self.y += 7
        self.text(title, 50, self.y, 13, "Helvetica-Bold", _PRIMARY)
        self.y += 19
        self.line(self.y, _PRIMARY, 0.5)
        self.y += 7

    def stat_box(self, x, y, label, value):
        w, h = 115, 48
        self.rect(x, y, w, h, _LIGHT)
        self.text(str(label).upper(), x + 8, y + 7, 8, color=_GRAY, width=w - 16)
        self.text(value, x + 8, y + 20, 18, "Helvetica-Bold", _PRIMARY, width=w - 16)

    def row(self, cols, widths, y, is_header=False):
        if is_header:
            self.rect(50, y, sum(widths), 18, "#e0e7ff")
        cx = 50
        for value, w in zip(cols, widths):
            self.text("—" if value is None else value, cx + 3, y + 5,
                      8 if is_header else 9, "Helvetica-Bold" if is_header else "Helvetica",
                      _PRIMARY if is_header else _BLACK, width=w - 6)
            cx += w
        return y + 18

    def footer(self):
        self.text(f"Generated by PrionRead · {_today()}", 50, self.h - 30, 8, color=_GRAY,
                  width=self.w - 100, align="center")

    def new_page(self):
        self.footer()
        self.c.showPage()

    def finish(self) -> bytes:
        self.footer()
        self.c.showPage()
        self.c.save()
        return self.buf.getvalue()


def _dash(v):
    return "—" if v is None else v


def _global_summary_pdf(label: str, data: dict) -> bytes:
    gs, doc = data["globalStats"], _Pdf()
    doc.header("Global Lab Report", label or "All time")

    doc.section("Lab Overview")
    y = doc.y
    doc.stat_box(50, y, "Students", gs["total_students"])
    doc.stat_box(175, y, "Articles", gs["total_articles"])
    doc.stat_box(300, y, "Total Reads", gs["total_reads"])
    doc.stat_box(425, y, "Avg Score", _dash(gs["avg_evaluation_score"]))
    doc.y = y + 60
    doc.text(f"Avg completion rate: {_jsround((gs['avg_completion_rate'] or 0) * 100)}%", 50, doc.y)
    doc.y += 13
    doc.text(f"Milestones: {gs['total_milestones']}", 50, doc.y)
    doc.y += 19

    doc.section("Student Performance")
    cols = ["Name", "Email", "Assigned", "Read", "Evaluated", "Avg Score", "Completion"]
    widths = [110, 140, 55, 45, 60, 60, 65]
    y = doc.row(cols, widths, doc.y, True)
    for st in data["students"]:
        if y > doc.h - 80:
            doc.new_page()
            y = doc.row(cols, widths, 50, True)
        x = st["stats"]
        y = doc.row([st["name"], st["email"], x["total_assigned"], x["total_read"], x["total_evaluated"],
                     _dash(x["avg_score"]), f"{_jsround((x['completion_rate'] or 0) * 100)}%"], widths, y)
    doc.y = y + 10

    doc.section("Most Read Articles")
    widths = [260, 50, 80, 80]
    y = doc.row(["Title", "Year", "Times Read", "Avg Rating"], widths, doc.y, True)
    for a in (data["topArticles"] or [])[:10]:
        if y > doc.h - 80:
            doc.new_page()
            y = 50
        y = doc.row([a["title"], a["year"] or "—", a["times_read"], _dash(a["avg_rating"])], widths, y)
    return doc.finish()


def _student_progress_pdf(data: dict) -> bytes:
    student, stats, lab = data["student"], data["stats"], data["labComparison"]
    doc = _Pdf()
    doc.header(f"Student Progress Report: {student['name']}", student["email"])

    doc.section("Progress Summary")
    y = doc.y
    doc.stat_box(50, y, "Assigned", stats["total_assigned"])
    doc.stat_box(175, y, "Read", stats["total_read"])
    doc.stat_box(300, y, "Evaluated", stats["total_evaluated"])
    doc.stat_box(425, y, "Avg Score", _dash(stats["avg_score"]))
    doc.y = y + 60
    if lab:
        doc.text(f"Lab rank: #{lab['rank']} of {lab['total_students']} students · "
                 f"Percentile: {lab['percentile']}th · "
                 f"Completion: {_jsround((stats['completion_rate'] or 0) * 100)}% "
                 f"(lab avg: {lab['avg_lab_completion_rate']}%)", 50, doc.y, color=_GRAY, width=doc.w - 100)
        doc.y += 19

    doc.section("Reading History")
    widths = [190, 45, 75, 55, 55, 50]
    y = doc.row(["Title", "Year", "Read Date", "Score", "Summary", "Days"], widths, doc.y, True)
    for entry in data["readingHistory"]:
        if y > doc.h - 80:
            doc.new_page()
            y = 50
        art = entry["article"] or {}
        y = doc.row([art.get("title") or "—", art.get("year") or "—", entry["read_date"] or "—",
                     _dash(entry["evaluation_score"]), "Yes" if entry["summary_created"] else "No",
                     _dash(entry["time_to_complete_days"])], widths, y)
    return doc.finish()


# ── GET /api/admin/reports/global-summary ───────────────────────────────────

@prionread_bp.route("/api/admin/reports/global-summary", methods=["GET"])
@pr_admin
def reports_global_summary():
    try:
        try:
            start, end, label = _parse_date_range(request.args)
        except ValueError as e:
            return jerr(str(e))
        fmt = _format_arg()
        if not fmt:
            return jerr("format must be json, csv, or pdf")
        data = _load_global_data(start, end)
        if fmt == "json":
            return jsonify({"date_range": label, **data})
        if fmt == "csv":
            fields = [("Name", "name"), ("Email", "email"),
                      ("Total Assigned", "stats.total_assigned"), ("Total Read", "stats.total_read"),
                      ("Total Evaluated", "stats.total_evaluated"), ("Avg Score", "stats.avg_score"),
                      ("Completion Rate", "stats.completion_rate")]
            return _download(_to_csv(fields, data["students"]), "text/csv; charset=utf-8",
                             f"prionread-global-summary-{_today()}.csv")
        return _download(_global_summary_pdf(label, data), "application/pdf",
                         f"prionread-global-report-{_today()}.pdf")
    except Exception:
        logger.exception("[generateGlobalSummary]")
        return jerr("Internal server error", 500)


# ── GET /api/admin/reports/student-progress ─────────────────────────────────

@prionread_bp.route("/api/admin/reports/student-progress", methods=["GET"])
@pr_admin
def reports_student_progress():
    try:
        user_id = request.args.get("user_id")
        if not user_id:
            return jerr("user_id query param is required")
        try:
            _start, _end, label = _parse_date_range(request.args)
        except ValueError as e:
            return jerr(str(e))
        fmt = _format_arg()
        if not fmt:
            return jerr("format must be json, csv, or pdf")
        # As in Node, the date range only labels this report; it does not filter it.
        data = _load_student_data(user_id)
        if not data:
            return jerr("User not found", 404)
        if fmt == "json":
            return jsonify({"date_range": label, **data})
        name = data["student"]["name"] or ""
        if fmt == "csv":
            fields = [("Article Title", "article.title"), ("Year", "article.year"),
                      ("Read Date", "read_date"), ("Summary Created", "summary_created"),
                      ("Evaluation Score", "evaluation_score"), ("Days to Complete", "time_to_complete_days")]
            slug = re.sub(r"\s+", "-", name).lower()
            return _download(_to_csv(fields, data["readingHistory"]), "text/csv; charset=utf-8",
                             f"prionread-student-{slug}-{_today()}.csv")
        dashed = re.sub(r"\s+", "-", name)
        return _download(_student_progress_pdf(data), "application/pdf",
                         f"prionread-student-{dashed}-{_today()}.pdf")
    except Exception:
        logger.exception("[generateStudentProgress]")
        return jerr("Internal server error", 500)


# ── GET /api/admin/reports/reading-recommendations ──────────────────────────

@prionread_bp.route("/api/admin/reports/reading-recommendations", methods=["GET"])
@pr_admin
def reports_reading_recommendations():
    try:
        s = db_session()
        try:
            students = s.execute(sql_text(
                "SELECT id, name, email FROM users WHERE role = 'student'")).mappings().all()
            assignments = s.execute(sql_text(
                "SELECT user_id, article_id, status FROM user_articles")).mappings().all()
            articles = [row_json(r) for r in s.execute(sql_text(
                "SELECT id, title, authors, year, is_milestone, priority, tags FROM articles")).mappings().all()]
            rating_map = {str(r["article_id"]): float(r["avg_rating"]) for r in s.execute(sql_text(
                "SELECT article_id, ROUND(AVG(rating)::numeric, 2) AS avg_rating "
                "FROM article_ratings GROUP BY article_id")).mappings().all()}
        finally:
            s.close()

        for a in articles:
            a["tags"] = list(a["tags"] or [])
        by_user: dict[str, dict] = {}
        for ua in assignments:
            u = by_user.setdefault(str(ua["user_id"]), {"assigned": set(), "read": set()})
            u["assigned"].add(str(ua["article_id"]))
            if ua["status"] != "pending":
                u["read"].add(str(ua["article_id"]))

        corpus_tags = list(dict.fromkeys(t for a in articles for t in a["tags"]))
        prio = lambda a: a["priority"] or 0                      # noqa: E731

        out = []
        for student in students:
            sid = str(student["id"])
            ua = by_user.get(sid, {"assigned": set(), "read": set()})
            covered = {t for a in articles if a["id"] in ua["read"] for t in a["tags"]}
            gap_tags = [t for t in corpus_tags if t not in covered]
            gap_set = set(gap_tags)
            seen, ranked = set(), []

            def add(article, reason, score):
                if article["id"] in seen:
                    return
                seen.add(article["id"])
                ranked.append({
                    "id": article["id"], "title": article["title"], "authors": article["authors"],
                    "year": article["year"], "is_milestone": article["is_milestone"],
                    "priority": article["priority"], "tags": article["tags"],
                    "avg_rating": rating_map.get(article["id"]) or None,
                    "reason": reason, "priority_score": score,
                })

            # 1. Milestone not yet assigned
            for a in articles:
                if a["is_milestone"] and a["id"] not in ua["assigned"]:
                    add(a, "unassigned_milestone", 10)
            # 2. Assigned but still pending
            for a in sorted((a for a in articles if a["id"] in ua["assigned"] and a["id"] not in ua["read"]),
                            key=lambda a: -prio(a)):
                add(a, "pending_assignment", 8)
            # 3. Highly rated, not yet assigned (avg ≥ 4.0)
            for a in sorted((a for a in articles if a["id"] not in ua["assigned"]
                             and rating_map.get(a["id"], 0) >= 4.0),
                            key=lambda a: -rating_map.get(a["id"], 0)):
                add(a, "highly_rated", 7)
            # 4. Covers a gap tag, not yet assigned
            for a in sorted((a for a in articles if a["id"] not in ua["assigned"]
                             and any(t in gap_set for t in a["tags"])), key=lambda a: -prio(a)):
                add(a, "tag_gap", 5)

            ranked.sort(key=lambda r: (-r["priority_score"], -(r["priority"] or 0)))
            out.append({
                "user": {"id": sid, "name": student["name"], "email": student["email"]},
                "recommendations": ranked[:10],
                "coverage_summary": {
                    "total_articles": len(articles),
                    "assigned": len(ua["assigned"]),
                    "read": len(ua["read"]),
                    "coverage_rate": _round2(len(ua["read"]) / len(articles)) if articles else 0,
                    "tag_gaps": gap_tags[:10],
                },
            })
        return jsonify({"recommendations": out})
    except Exception:
        logger.exception("[generateReadingRecommendations]")
        return jerr("Internal server error", 500)
