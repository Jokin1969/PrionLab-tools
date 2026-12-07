"""PrionRead notifications — port of prionread/backend/services/notificationService.js
and of the notification routes of routes/admin.js.

Routes (admin only):
    GET/POST     /api/admin/notification-rules
    PATCH/DELETE /api/admin/notification-rules/<id>
    POST         /api/admin/notification-rules/run
    POST         /api/admin/notifications/weekly-reminders
    POST         /api/admin/notifications/inactivity-reminders

Service functions (same names as the Node module, snake_case):
    send_weekly_reminder(user), send_weekly_reminders_to_all(),
    send_inactivity_reminders(), check_threshold_rules(),
    get_monthly_report_data(user_id, for_year=None, for_month=None),
    send_monthly_report(user, admin_emails), send_monthly_reports_to_all(),
    start_scheduler(app)   (Node: initializeScheduledTasks)

Scheduled jobs keep the node-cron times (Europe/Madrid). Each one runs
through database.singleton.run_once so a single gunicorn worker executes
it; the reminders/reports, which Node did not de-duplicate at all, also
claim their period in `prionread_job_runs` so a second worker firing late
cannot send them again. Threshold alerts keep Node's de-duplication: one
row in notification_logs per (rule, student, UTC day).
"""
from __future__ import annotations

import datetime as _dt
import logging
import math
from typing import Optional

from flask import jsonify, request
from sqlalchemy import text as sql_text

from .. import prionread_bp
from . import emails
from .core import db_session, is_uuid, iso, jerr, new_id, pr_admin, row_json

logger = logging.getLogger(__name__)

INACTIVITY_DAYS = 14
TIMEZONE = "Europe/Madrid"
MONTH_NAMES_ES = ["Enero", "Febrero", "Marzo", "Abril", "Mayo", "Junio", "Julio", "Agosto",
                  "Septiembre", "Octubre", "Noviembre", "Diciembre"]

_USER_COLS = "id, name, email, role, photo_url, year_started, created_at, updated_at"
_RULE_COLS = "id, type, threshold, target_user_id, is_active, label, created_at, updated_at"


def _utcnow() -> _dt.datetime:
    return _dt.datetime.now(_dt.timezone.utc)


def _today() -> str:
    """Node: new Date().toISOString().slice(0, 10) — the UTC day."""
    return _utcnow().date().isoformat()


def _users(s, role: str, only_id: Optional[str] = None) -> list[dict]:
    sql = f"SELECT {_USER_COLS} FROM users WHERE role = :role"
    params = {"role": role}
    if only_id:
        sql += " AND id = CAST(:id AS uuid)"
        params["id"] = str(only_id)
    return [row_json(r) for r in s.execute(sql_text(sql), params).mappings().all()]


# ── Helpers (Node: getUserStats / getPendingArticles / daysSince) ───────────

def _user_stats(s, user_id: str) -> dict:
    row = s.execute(sql_text(
        "SELECT COUNT(*) AS total, COUNT(*) FILTER (WHERE status = 'evaluated') AS evaluated "
        "FROM user_articles WHERE user_id = CAST(:u AS uuid)"), {"u": user_id}).mappings().first()
    avg = s.execute(sql_text(
        "SELECT AVG(e.score) FROM evaluations e JOIN user_articles ua ON ua.id = e.user_article_id "
        "WHERE ua.user_id = CAST(:u AS uuid) AND e.score IS NOT NULL"), {"u": user_id}).scalar()
    total, evaluated = int(row["total"]), int(row["evaluated"])
    return {
        "total": total, "evaluated": evaluated,
        "completionPct": math.floor(evaluated / total * 100 + 0.5) if total > 0 else 0,
        # what emails.send_reminder_email reads
        "total_assigned": total,
        "avg_score": float(avg) if avg is not None else None,
    }


def _pending_articles(s, user_id: str, limit: int = 5) -> list[dict]:
    rows = s.execute(sql_text(
        "SELECT a.id, a.title, a.authors, a.year, a.priority, a.is_milestone, a.tags "
        "FROM user_articles ua JOIN articles a ON a.id = ua.article_id "
        "WHERE ua.user_id = CAST(:u AS uuid) AND ua.status = 'pending' "
        "ORDER BY a.is_milestone DESC, a.priority DESC, a.year DESC LIMIT :n"),
        {"u": user_id, "n": limit}).mappings().all()
    return [row_json(r) for r in rows]


# ── Core send functions ─────────────────────────────────────────────────────

def send_weekly_reminder(user: dict) -> dict:
    s = db_session()
    try:
        stats = _user_stats(s, user["id"])
        pending = _pending_articles(s, user["id"], 5)
    finally:
        s.close()
    if not pending:
        return {"skipped": True, "reason": "no pending articles"}
    # Node called sendReminderEmail(user, pendingArticles, completionPct) — the
    # arguments in the wrong places; this passes what the template expects.
    emails.send_reminder_email(user, stats, pending)
    return {"sent": True}


def send_weekly_reminders_to_all() -> dict:
    s = db_session()
    try:
        students = _users(s, "student")
    finally:
        s.close()
    results = {"sent": 0, "skipped": 0, "errors": 0}
    for student in students:
        try:
            outcome = send_weekly_reminder(student)
            results["sent" if outcome.get("sent") else "skipped"] += 1
        except Exception as exc:
            logger.error("prionread: weekly reminder failed for user %s: %s", student["id"], exc)
            results["errors"] += 1
    logger.info("prionread: weekly reminders: sent=%(sent)s skipped=%(skipped)s errors=%(errors)s", results)
    return results


def send_inactivity_reminders() -> dict:
    s = db_session()
    try:
        students = _users(s, "student")
    finally:
        s.close()
    now = _utcnow()
    cutoff = now - _dt.timedelta(days=INACTIVITY_DAYS)
    results = {"sent": 0, "skipped": 0, "errors": 0}
    for student in students:
        try:
            s = db_session()
            try:
                latest = s.execute(sql_text(
                    "SELECT MAX(updated_at) FROM user_articles WHERE user_id = CAST(:u AS uuid)"),
                    {"u": student["id"]}).scalar()
                if latest is not None and latest.tzinfo is None:
                    latest = latest.replace(tzinfo=_dt.timezone.utc)
                if latest is not None and latest >= cutoff:
                    results["skipped"] += 1
                    continue
                pending = _pending_articles(s, student["id"], 5)
            finally:
                s.close()
            if not pending:
                results["skipped"] += 1
                continue
            since = "un tiempo" if latest is None else f"{(now - latest).days} días"
            message = (f"Llevamos {since} sin verte por aquí. "
                       "¡Recuerda que tienes artículos pendientes que te esperan!")
            # Node passed (student, title, message, articles) to a function that
            # takes (user, message), so only the title was ever sent. Send both.
            emails.send_custom_email(student, f"Te echamos de menos en PrionRead\n\n{message}")
            results["sent"] += 1
        except Exception as exc:
            logger.error("prionread: inactivity reminder failed for user %s: %s", student["id"], exc)
            results["errors"] += 1
    logger.info("prionread: inactivity reminders: sent=%(sent)s skipped=%(skipped)s errors=%(errors)s",
                results)
    return results


# ── Monthly report ──────────────────────────────────────────────────────────

def get_monthly_report_data(user_id: str, for_year: Optional[int] = None,
                            for_month: Optional[int] = None) -> dict:
    """Same object as Node's getMonthlyReportData (camelCase keys); default
    period: the previous calendar month."""
    now = _utcnow()
    year = for_year if for_year is not None else (now.year - 1 if now.month == 1 else now.year)
    month = for_month if for_month is not None else (12 if now.month == 1 else now.month - 1)
    start = _dt.datetime(year, month, 1, tzinfo=_dt.timezone.utc)
    end = _dt.datetime(year + (month == 12), month % 12 + 1, 1, tzinfo=_dt.timezone.utc)
    p = {"u": str(user_id), "start": start, "end": end}

    s = db_session()
    try:
        ua_rows = s.execute(sql_text(
            "SELECT ua.id, ua.user_id, ua.article_id, ua.status, ua.read_date, ua.summary_date, "
            "       ua.evaluation_date, ua.created_at, ua.updated_at, "
            "       a.id AS a_id, a.title, a.authors, a.year, a.journal, a.is_milestone, a.pdf_pages "
            "FROM user_articles ua LEFT JOIN articles a ON a.id = ua.article_id "
            "WHERE ua.user_id = CAST(:u AS uuid) AND ua.status IN ('read','summarized','evaluated') "
            "  AND ua.updated_at >= :start AND ua.updated_at < :end"), p).mappings().all()
        evals: dict[str, list] = {}
        if ua_rows:
            for e in s.execute(sql_text(
                    "SELECT e.user_article_id, e.score, e.created_at FROM evaluations e "
                    "JOIN user_articles ua ON ua.id = e.user_article_id "
                    "WHERE ua.user_id = CAST(:u AS uuid) AND ua.updated_at >= :start AND ua.updated_at < :end "
                    "ORDER BY e.created_at DESC"), p).mappings().all():
                evals.setdefault(str(e["user_article_id"]), []).append(e)
        counts = s.execute(sql_text(
            "SELECT COUNT(*) AS total, "
            "       COUNT(*) FILTER (WHERE status IN ('read','summarized','evaluated')) AS read_n "
            "FROM user_articles WHERE user_id = CAST(:u AS uuid)"), p).mappings().first()
        credit_rows = s.execute(sql_text(
            "SELECT bc.id, bc.user_id, bc.article_id, bc.pages, bc.minutes_earned, bc.note, bc.notified_at, "
            "       bc.created_at, bc.updated_at, a.id AS a_id, a.title AS a_title "
            "FROM bonus_credits bc LEFT JOIN articles a ON a.id = bc.article_id "
            "WHERE bc.user_id = CAST(:u AS uuid) AND bc.article_id IS NOT NULL "
            "  AND bc.created_at >= :start AND bc.created_at < :end"), p).mappings().all()
        all_credits = s.execute(sql_text(
            "SELECT COALESCE(SUM(minutes_earned), 0) FROM bonus_credits WHERE user_id = CAST(:u AS uuid)"),
            p).scalar()
        allocation_rows = s.execute(sql_text(
            "SELECT id, user_id, task_type, description, minutes, created_by, created_at, updated_at "
            "FROM bonus_allocations WHERE user_id = CAST(:u AS uuid) "
            "  AND created_at >= :start AND created_at < :end"), p).mappings().all()
        all_allocations = s.execute(sql_text(
            "SELECT COALESCE(SUM(minutes), 0) FROM bonus_allocations WHERE user_id = CAST(:u AS uuid)"),
            p).scalar()
        pending_rows = s.execute(sql_text(
            "SELECT a.id, a.title, a.authors, a.year, a.is_milestone, a.priority "
            "FROM user_articles ua JOIN articles a ON a.id = ua.article_id "
            "WHERE ua.user_id = CAST(:u AS uuid) AND ua.status = 'pending' "
            "ORDER BY a.is_milestone DESC, a.priority DESC LIMIT 3"), p).mappings().all()
    finally:
        s.close()

    articles_this_month = []
    for r in ua_rows:
        ev = evals.get(str(r["id"]), [])
        item = {k: iso(r[k]) for k in ("id", "user_id", "article_id", "status", "read_date", "summary_date",
                                       "evaluation_date", "created_at", "updated_at")}
        item["article"] = None if r["a_id"] is None else {
            "id": iso(r["a_id"]), "title": r["title"], "authors": r["authors"], "year": r["year"],
            "journal": r["journal"], "is_milestone": r["is_milestone"], "pdf_pages": r["pdf_pages"]}
        item["evaluations"] = [{"score": e["score"], "created_at": iso(e["created_at"])} for e in ev]
        item["latestScore"] = ev[0]["score"] if ev else None
        articles_this_month.append(item)

    scores = [a["latestScore"] for a in articles_this_month if a["latestScore"] is not None]
    bonus_credits = []
    for r in credit_rows:
        item = row_json(r, drop=("a_id", "a_title"))
        item["article"] = None if r["a_id"] is None else {"id": iso(r["a_id"]), "title": r["a_title"]}
        bonus_credits.append(item)
    allocations = [row_json(r) for r in allocation_rows]
    total_assigned, total_read = int(counts["total"]), int(counts["read_n"])

    return {
        "periodYear": year,
        "periodMonth": month,
        "monthName": MONTH_NAMES_ES[month - 1],
        "articlesThisMonth": articles_this_month,
        "totalReadCumulative": total_read,
        "totalAssigned": total_assigned,
        "completionPct": math.floor(total_read / total_assigned * 100 + 0.5) if total_assigned > 0 else 0,
        "avgScoreThisMonth": sum(scores) / len(scores) if scores else None,
        "bonusCreditsThisMonth": bonus_credits,
        "minutesEarnedThisMonth": sum(int(c["minutes_earned"] or 0) for c in bonus_credits),
        "allocationsThisMonth": allocations,
        "minutesConsumedThisMonth": sum(int(a["minutes"] or 0) for a in allocations),
        "totalBalanceMinutes": int(all_credits or 0) - int(all_allocations or 0),
        "pendingArticles": [row_json(r) for r in pending_rows],
    }


def send_monthly_report(user: dict, admin_emails: Optional[list] = None) -> dict:
    data = get_monthly_report_data(user["id"])
    emails.send_monthly_report_email(user, data, admin_emails or [])
    return {"sent": True}


def send_monthly_reports_to_all() -> dict:
    s = db_session()
    try:
        students = _users(s, "student")
        admin_emails = [a["email"] for a in _users(s, "admin")]
    finally:
        s.close()
    results = {"sent": 0, "errors": 0}
    for student in students:
        try:
            send_monthly_report(student, admin_emails)
            results["sent"] += 1
        except Exception as exc:
            logger.error("prionread: monthly report failed for user %s: %s", student["id"], exc)
            results["errors"] += 1
    logger.info("prionread: monthly reports: sent=%(sent)s errors=%(errors)s", results)
    return results


# ── Threshold alert check ───────────────────────────────────────────────────

def check_threshold_rules() -> dict:
    today = _today()
    s = db_session()
    try:
        rules = [row_json(r) for r in s.execute(sql_text(
            f"SELECT {_RULE_COLS} FROM notification_rules WHERE is_active = true")).mappings().all()]
        if not rules:
            return {"checked": 0, "sent": 0}
        admins = _users(s, "admin")
        if not admins:
            logger.warning("prionread: no admin users found for threshold alerts")
            return {"checked": len(rules), "sent": 0}

        sent = errors = 0
        for rule in rules:
            students = _users(s, "student", rule.get("target_user_id"))
            for student in students:
                try:
                    row = s.execute(sql_text(
                        "SELECT COUNT(*) AS total, COUNT(*) FILTER (WHERE status = 'pending') AS pending "
                        "FROM user_articles WHERE user_id = CAST(:u AS uuid)"),
                        {"u": student["id"]}).mappings().first()
                    total, pending = int(row["total"]), int(row["pending"])
                    if total == 0:
                        continue
                    if rule["type"] == "articles_remaining":
                        met = pending <= rule["threshold"]
                    else:
                        met = (pending / total) * 100 <= rule["threshold"]
                    if not met:
                        continue
                    already = s.execute(sql_text(
                        "SELECT 1 FROM notification_logs WHERE rule_id = CAST(:r AS uuid) "
                        "AND user_id = CAST(:u AS uuid) AND sent_date = CAST(:d AS date) LIMIT 1"),
                        {"r": rule["id"], "u": student["id"], "d": today}).first()
                    if already:
                        continue
                    for admin in admins:
                        emails.send_threshold_alert_email(admin, student, rule,
                                                          {"total": total, "pending": pending})
                    s.execute(sql_text(
                        "INSERT INTO notification_logs (id, rule_id, user_id, sent_date, created_at, updated_at) "
                        "VALUES (CAST(:id AS uuid), CAST(:r AS uuid), CAST(:u AS uuid), CAST(:d AS date), "
                        "        now(), now())"),
                        {"id": new_id(), "r": rule["id"], "u": student["id"], "d": today})
                    s.commit()
                    sent += 1
                except Exception as exc:
                    s.rollback()
                    logger.error("prionread: threshold rule %s student %s: %s",
                                 rule["id"], student["id"], exc)
                    errors += 1
        logger.info("prionread: threshold alerts: sent=%s errors=%s", sent, errors)
        return {"checked": len(rules), "sent": sent, "errors": errors}
    finally:
        s.close()


_THRESHOLD_JOB = "prionread_threshold_alerts"


def _run_threshold_rules_once() -> Optional[dict]:
    """check_threshold_rules under the job lock: the "already sent today?"
    look-up and the log row are not atomic, so two runs must not overlap
    (scheduler in the other worker, or a double click on «run»)."""
    from database.singleton import run_once
    return run_once(_THRESHOLD_JOB, check_threshold_rules)


# ── Scheduler (Node: initializeScheduledTasks) ──────────────────────────────

def _claim_period(job: str, period: str) -> bool:
    """True the first time (job, period) is claimed. Node had no such guard
    for reminders/reports; with one scheduler per gunicorn worker a late
    second firing would send everything twice."""
    s = db_session()
    try:
        s.execute(sql_text(
            "CREATE TABLE IF NOT EXISTS prionread_job_runs ("
            " job text NOT NULL, period text NOT NULL, created_at timestamptz NOT NULL DEFAULT now(),"
            " PRIMARY KEY (job, period))"))
        got = s.execute(sql_text(
            "INSERT INTO prionread_job_runs (job, period) VALUES (:j, :p) "
            "ON CONFLICT DO NOTHING RETURNING job"), {"j": job, "p": period}).first()
        s.commit()
        return got is not None
    except Exception:
        s.rollback()
        logger.exception("prionread: could not claim %s/%s — job skipped", job, period)
        return False
    finally:
        s.close()


def _madrid_today() -> _dt.date:
    from zoneinfo import ZoneInfo
    return _dt.datetime.now(ZoneInfo(TIMEZONE)).date()


def _job_weekly():
    if _claim_period("weekly-reminders", _madrid_today().isoformat()):
        logger.info("prionread: running weekly reminders")
        return send_weekly_reminders_to_all()


def _job_inactivity():
    day = _madrid_today()
    if math.ceil(day.day / 7) % 2 != 0:        # Node: only on "even weeks" of the month
        return None
    if _claim_period("inactivity-reminders", day.isoformat()):
        logger.info("prionread: running inactivity reminders")
        return send_inactivity_reminders()


def _job_threshold():
    logger.info("prionread: running threshold alerts")
    return check_threshold_rules()


def _job_monthly():
    if _claim_period("monthly-reports", _madrid_today().strftime("%Y-%m")):
        logger.info("prionread: running monthly reports")
        return send_monthly_reports_to_all()


def _guarded(name: str, fn):
    def job():
        from database.singleton import run_once
        try:
            run_once(name, fn)
        except Exception:
            logger.exception("prionread: scheduled job %s failed", name)
    job.__name__ = name
    return job


# (id, run_once name, body, cron fields) — node-cron: '0 9 * * 1', '0 10 * * 3',
# '0 8 * * *', '0 9 1-7 * 1', all Europe/Madrid.
SCHEDULES = (
    ("prionread_weekly_reminders", "prionread_weekly_reminders", _job_weekly,
     {"day_of_week": "mon", "hour": 9, "minute": 0}),
    ("prionread_inactivity_reminders", "prionread_inactivity_reminders", _job_inactivity,
     {"day_of_week": "wed", "hour": 10, "minute": 0}),
    ("prionread_threshold_alerts", _THRESHOLD_JOB, _job_threshold,
     {"hour": 8, "minute": 0}),
    ("prionread_monthly_reports", "prionread_monthly_reports", _job_monthly,
     {"day": "1-7", "day_of_week": "mon", "hour": 9, "minute": 0}),
)


def start_scheduler(app):
    """Register the PrionRead jobs. Only when PrionRead is native: otherwise
    the Node backend still runs them and every mail would go out twice."""
    from . import NATIVE
    if not NATIVE:
        return None
    if getattr(app, "_prionread_scheduler", None) is not None:
        return app._prionread_scheduler
    try:
        from apscheduler.schedulers.background import BackgroundScheduler
        from apscheduler.triggers.cron import CronTrigger

        scheduler = BackgroundScheduler(daemon=True, misfire_grace_time=900, timezone=TIMEZONE)
        for job_id, lock_name, fn, fields in SCHEDULES:
            scheduler.add_job(_guarded(lock_name, fn),
                              trigger=CronTrigger(timezone=TIMEZONE, **fields),
                              id=job_id, replace_existing=True, coalesce=True, max_instances=1)
        scheduler.start()
        app._prionread_scheduler = scheduler
        app.logger.info("PrionRead notification scheduler started (%d jobs, %s)", len(SCHEDULES), TIMEZONE)
        return scheduler
    except Exception as e:
        app.logger.warning("PrionRead notification scheduler not started: %s", e)
        return None


# ── Routes: notification rules ──────────────────────────────────────────────

def _get_rule(s, rule_id: str) -> Optional[dict]:
    return row_json(s.execute(sql_text(
        f"SELECT {_RULE_COLS} FROM notification_rules WHERE id = CAST(:id AS uuid)"),
        {"id": rule_id}).mappings().first())


def _js_int(value) -> Optional[int]:
    """parseInt(value, 10): leading integer of the value, or None for NaN."""
    import re
    m = re.match(r"\s*([+-]?\d+)", str(value) if value is not None else "")
    return int(m.group(1)) if m else None


@prionread_bp.route("/api/admin/notification-rules", methods=["GET"])
@pr_admin
def notification_rules_list():
    s = db_session()
    try:
        rows = s.execute(sql_text(
            "SELECT r.id, r.type, r.threshold, r.target_user_id, r.is_active, r.label, "
            "       r.created_at, r.updated_at, u.id AS tu_id, u.name AS tu_name, u.email AS tu_email, "
            "       (SELECT COUNT(*) FROM notification_logs l WHERE l.rule_id = r.id "
            "          AND l.sent_date >= CAST(:since AS date)) AS trigger_count_30d, "
            "       ll.sent_date AS last_sent, lu.name AS last_sent_student "
            "FROM notification_rules r "
            "LEFT JOIN users u ON u.id = r.target_user_id "
            "LEFT JOIN LATERAL (SELECT l.sent_date, l.user_id FROM notification_logs l "
            "                   WHERE l.rule_id = r.id ORDER BY l.sent_date DESC LIMIT 1) ll ON true "
            "LEFT JOIN users lu ON lu.id = ll.user_id "
            "ORDER BY r.created_at DESC"),
            {"since": (_utcnow() - _dt.timedelta(days=30)).date().isoformat()}).mappings().all()
        rules = []
        for r in rows:
            rule = row_json(r, drop=("tu_id", "tu_name", "tu_email"))
            rule["trigger_count_30d"] = int(rule["trigger_count_30d"])
            rule["targetUser"] = None if r["tu_id"] is None else {
                "id": iso(r["tu_id"]), "name": r["tu_name"], "email": r["tu_email"]}
            rules.append(rule)
        return jsonify({"rules": rules})
    except Exception:
        logger.exception("[GET /admin/notification-rules]")
        return jerr("Internal server error", 500)
    finally:
        s.close()


@prionread_bp.route("/api/admin/notification-rules", methods=["POST"])
@pr_admin
def notification_rules_create():
    data = request.get_json(silent=True) or {}
    rtype = data.get("type")
    if rtype not in ("articles_remaining", "articles_percentage"):
        return jerr("type must be articles_remaining or articles_percentage")
    n = _js_int(data.get("threshold"))
    if n is None or n < 1:
        return jerr("threshold must be a positive integer")
    if rtype == "articles_percentage" and n > 100:
        return jerr("percentage threshold cannot exceed 100")
    target = data.get("target_user_id") or None
    label = data.get("label")
    label = (label.strip() if isinstance(label, str) else None) or None
    s = db_session()
    try:
        row = s.execute(sql_text(
            "INSERT INTO notification_rules (id, type, threshold, target_user_id, is_active, label, "
            "                                created_at, updated_at) "
            "VALUES (CAST(:id AS uuid), CAST(:type AS enum_notification_rules_type), :threshold, "
            "        CAST(:target AS uuid), true, :label, now(), now()) "
            f"RETURNING {_RULE_COLS}"),
            {"id": new_id(), "type": rtype, "threshold": n,
             "target": str(target) if target else None, "label": label}).mappings().first()
        s.commit()
        return jsonify({"rule": row_json(row)}), 201
    except Exception:
        s.rollback()
        logger.exception("[POST /admin/notification-rules]")
        return jerr("Internal server error", 500)
    finally:
        s.close()


@prionread_bp.route("/api/admin/notification-rules/<rule_id>", methods=["PATCH"])
@pr_admin
def notification_rules_update(rule_id):
    data = request.get_json(silent=True) or {}
    s = db_session()
    try:
        if not is_uuid(rule_id):
            return jerr("Internal server error", 500)      # Node: Postgres rejected the id
        rule = _get_rule(s, rule_id)
        if not rule:
            return jerr("Rule not found", 404)
        sets, params = [], {"id": rule_id}
        if "is_active" in data:
            if not isinstance(data["is_active"], bool) and data["is_active"] is not None:
                return jerr("Internal server error", 500)
            sets.append("is_active = :is_active")
            params["is_active"] = data["is_active"]
        if "threshold" in data:
            try:
                n = int(data["threshold"])
            except (TypeError, ValueError):
                return jerr("Internal server error", 500)
            if n < 1 or isinstance(data["threshold"], bool):   # model: validate { min: 1 }
                return jerr("Internal server error", 500)
            sets.append("threshold = :threshold")
            params["threshold"] = n
        if "label" in data:
            sets.append("label = :label")
            params["label"] = None if data["label"] is None else str(data["label"])[:255]
        if sets:
            s.execute(sql_text(f"UPDATE notification_rules SET {', '.join(sets)}, updated_at = now() "
                               "WHERE id = CAST(:id AS uuid)"), params)
            s.commit()
            rule = _get_rule(s, rule_id)
        return jsonify({"rule": rule})
    except Exception:
        s.rollback()
        logger.exception("[PATCH /admin/notification-rules/:id]")
        return jerr("Internal server error", 500)
    finally:
        s.close()


@prionread_bp.route("/api/admin/notification-rules/<rule_id>", methods=["DELETE"])
@pr_admin
def notification_rules_delete(rule_id):
    s = db_session()
    try:
        if not is_uuid(rule_id):
            return jerr("Internal server error", 500)
        if not _get_rule(s, rule_id):
            return jerr("Rule not found", 404)
        s.execute(sql_text("DELETE FROM notification_logs WHERE rule_id = CAST(:id AS uuid)"), {"id": rule_id})
        s.execute(sql_text("DELETE FROM notification_rules WHERE id = CAST(:id AS uuid)"), {"id": rule_id})
        s.commit()
        return jsonify({"deleted": True})
    except Exception:
        s.rollback()
        logger.exception("[DELETE /admin/notification-rules/:id]")
        return jerr("Internal server error", 500)
    finally:
        s.close()


@prionread_bp.route("/api/admin/notification-rules/run", methods=["POST"])
@pr_admin
def notification_rules_run():
    try:
        result = _run_threshold_rules_once()
        if result is None:      # another run holds the lock right now; it is doing the sending
            result = {"checked": 0, "sent": 0, "errors": 0}
        return jsonify({"ok": True, **result})
    except Exception:
        logger.exception("[POST /admin/notification-rules/run]")
        return jerr("Internal server error", 500)


# ── Routes: legacy scheduled notifications ──────────────────────────────────

@prionread_bp.route("/api/admin/notifications/weekly-reminders", methods=["POST"])
@pr_admin
def notifications_weekly_reminders():
    try:
        return jsonify({"ok": True, **send_weekly_reminders_to_all()})
    except Exception:
        logger.exception("[POST /notifications/weekly-reminders]")
        return jerr("Failed to send weekly reminders", 500)


@prionread_bp.route("/api/admin/notifications/inactivity-reminders", methods=["POST"])
@pr_admin
def notifications_inactivity_reminders():
    try:
        return jsonify({"ok": True, **send_inactivity_reminders()})
    except Exception:
        logger.exception("[POST /notifications/inactivity-reminders]")
        return jerr("Failed to send inactivity reminders", 500)


# ── Routes: monthly report (the SPA service calls them; Node never had them) ─

@prionread_bp.route("/api/admin/monthly-report/run", methods=["POST"])
@pr_admin
def monthly_report_run():
    try:
        return jsonify({"ok": True, **send_monthly_reports_to_all()})
    except Exception:
        logger.exception("[POST /monthly-report/run]")
        return jerr("Failed to send monthly reports", 500)


@prionread_bp.route("/api/admin/monthly-report/preview/<user_id>", methods=["GET"])
@pr_admin
def monthly_report_preview(user_id):
    from .core import is_uuid
    if not is_uuid(user_id):
        return jerr("User not found", 404)
    s = db_session()
    try:
        found = _users(s, "student", only_id=user_id) or _users(s, "admin", only_id=user_id)
    finally:
        s.close()
    if not found:
        return jerr("User not found", 404)
    html = emails.build_monthly_report_html(found[0], get_monthly_report_data(user_id))
    return html, 200, {"Content-Type": "text/html; charset=utf-8"}
