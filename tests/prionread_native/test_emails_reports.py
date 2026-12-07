"""Native PrionRead: e-mails, notification rules/reminders and admin reports.

The e-mail builders need no database; everything else needs PRIONREAD_TEST_DB
(see util.py) and skips without it. SMTP is always monkeypatched.
"""
import datetime as dt
import uuid

import pytest

pytest.importorskip("flask")
pytest.importorskip("sqlalchemy")

from tests.prionread_native.util import make_client, engine  # noqa: E402


@pytest.fixture
def outbox(monkeypatch):
    """Every mail the code "sends": dicts with to/subject/body/html/cc."""
    sent = []

    def fake_send(to, subject, body, html=None, bcc=None, cc=None):
        sent.append({"to": to, "subject": subject, "body": body, "html": html, "cc": cc})
        return True

    import core.smtp_client as smtp
    monkeypatch.setattr(smtp, "send_email", fake_send)
    import config
    monkeypatch.setattr(config, "APP_URL", "https://lab.example.org", raising=False)
    return sent


USER = {"id": str(uuid.uuid4()), "name": "Ana María López", "email": "ana@example.org", "role": "student"}
ADMIN = {"id": str(uuid.uuid4()), "name": "Jefe", "email": "boss@example.org", "role": "admin"}


def _exec(sql, **params):
    from sqlalchemy import text
    eng = engine()
    with eng.begin() as c:
        res = c.execute(text(sql), params)
        rows = res.mappings().all() if res.returns_rows else None
    eng.dispose()
    return rows


def _article(title="Paper", **kw):
    aid = str(uuid.uuid4())
    _exec("INSERT INTO articles (id, title, authors, year, is_milestone, priority, tags) "
          "VALUES (:i, :t, :a, :y, :m, :p, :g)",
          i=aid, t=title, a=kw.get("authors", "Prusiner S, Aguzzi A, Collinge J"), y=kw.get("year", 2020),
          m=kw.get("is_milestone", False), p=kw.get("priority", 3), g=kw.get("tags", []))
    return aid


def _assign(user_id, article_id, status="pending", read_date=None, updated_at=None):
    uaid = str(uuid.uuid4())
    _exec("INSERT INTO user_articles (id, user_id, article_id, status, read_date, updated_at) "
          "VALUES (:i, :u, :a, CAST(:s AS enum_user_articles_status), :r, COALESCE(:up, now()))",
          i=uaid, u=user_id, a=article_id, s=status, r=read_date, up=updated_at)
    return uaid


# ── emails.py (no database) ─────────────────────────────────────────────────

def test_email_exports_match_node_module():
    from tools.prionread.native import emails
    for name in ("build_onboarding_html", "send_welcome_email", "send_onboarding_email",
                 "send_password_reset_email", "send_reminder_email", "send_custom_email",
                 "build_bonus_intro_html", "send_bonus_intro_email", "send_bonus_earned_email",
                 "build_monthly_report_html", "send_monthly_report_email", "send_threshold_alert_email"):
        assert callable(getattr(emails, name)), name


def test_account_emails(outbox):
    from tools.prionread.native import emails
    assert emails.send_welcome_email(USER, "Tmp-1234") is None
    emails.send_onboarding_email(USER, "Tmp-1234")
    emails.send_password_reset_email(USER, "New-9999")
    assert [m["to"] for m in outbox] == ["ana@example.org"] * 3
    assert [m["subject"] for m in outbox] == [
        "🎓 Bienvenido a PrionRead",
        "📚 Bienvenid@ a PrionRead — Tus credenciales y guía de inicio",
        "🔑 Tu contraseña ha sido reseteada",
    ]
    welcome, onboarding, reset = (m["html"] for m in outbox)
    assert "Hola Ana," in welcome and "Tmp-1234" in welcome
    assert 'href="https://lab.example.org/prionread/login"' in welcome
    assert "<strong>Ana</strong>" in onboarding and "Tmp-1234" in onboarding
    assert "CÓMO EMPEZAR — 5 PASOS" in onboarding
    assert "New-9999" in reset
    for html in (welcome, onboarding, reset):        # one account: PrionLab's
        assert "cuenta de PrionLab" in html
    assert all(m["body"].strip() for m in outbox)    # plain-text alternative
    assert "<" not in outbox[0]["body"]

    # preview builder, with and without a temporary password
    assert emails.build_onboarding_html(USER, "ejemplo-contraseña") == onboarding.replace(
        "Tmp-1234", "ejemplo-contraseña")
    no_pw = emails.build_onboarding_html(USER, None)
    assert "Contraseña temporal" not in no_pw and "cuenta de PrionLab" in no_pw


def test_reminder_and_custom_emails(outbox):
    from tools.prionread.native import emails
    arts = [{"title": f"Paper {i}", "authors": "A, B", "year": 2000 + i, "is_milestone": i == 0}
            for i in range(7)]
    emails.send_reminder_email(USER, {"total_assigned": 8, "evaluated": 2, "avg_score": 7.25}, arts)
    emails.send_reminder_email(USER, {"total_assigned": 0, "evaluated": 0, "avg_score": None}, [])
    emails.send_custom_email(USER, "Línea 1\nLínea <2>")
    full, empty, custom = outbox
    assert full["subject"] == empty["subject"] == "📚 PrionRead: Tu resumen semanal"
    assert "<strong>25%</strong>" in full["html"]
    assert "<strong>7.3/10</strong>" in full["html"]                    # toFixed(1), as JS rounds it
    assert "5. Paper 4" in full["html"] and "Paper 5" not in full["html"]       # first five only
    assert full["html"].count("⭐ Milestone") == 1
    assert "/prionread/my-articles" in full["html"]
    assert "<strong>—/10</strong>" in empty["html"] and "Próximas Lecturas" not in empty["html"]
    assert custom["subject"] == "📬 Mensaje del Administrador – PrionRead"
    assert "Línea 1<br>Línea &lt;2&gt;" in custom["html"]
    assert custom["to"] == "ana@example.org"


def test_bonus_emails(outbox):
    from tools.prionread.native import emails
    emails.send_bonus_intro_email(USER)                                  # default 200 min
    emails.send_bonus_intro_email(USER, 45)
    emails.send_bonus_earned_email(USER, {"minutes": 50, "articleTitle": "Prions 101", "totalBalance": -75})
    emails.send_bonus_earned_email(USER, {"minutes": 125, "article_title": "Other", "total_balance": 30})
    assert outbox[0]["subject"] == "⚡ ¡Ana, tienes 3h  20min de PrionBonus esperándote!"   # as Node
    assert outbox[1]["subject"] == "⚡ ¡Ana, tienes 45 minutos de PrionBonus esperándote!"
    assert outbox[0]["html"] == emails.build_bonus_intro_html(USER, 200)
    assert "/prionread/bonus" in outbox[0]["html"]
    assert outbox[2]["subject"] == "⚡ ¡Has ganado 50 minutos del tiempo de Jokin!"
    assert "Prions 101" in outbox[2]["html"] and "−1h 15min" in outbox[2]["html"]
    assert outbox[3]["subject"] == "⚡ ¡Has ganado 2h 5min del tiempo de Jokin!"
    assert "Other" in outbox[3]["html"] and "+30 min" in outbox[3]["html"]
    assert {m["to"] for m in outbox} == {"ana@example.org"}


def _monthly_data(**over):
    data = {
        "periodYear": 2026, "periodMonth": 11, "monthName": "Noviembre",
        "articlesThisMonth": [{"article": {"title": "Read one", "authors": "X, Y, Z", "year": 2019,
                                           "is_milestone": True}, "latestScore": 8.5}],
        "totalReadCumulative": 4, "totalAssigned": 10, "completionPct": 40, "avgScoreThisMonth": 8.5,
        "bonusCreditsThisMonth": [{"minutes_earned": 50, "article": {"title": "Read one"}}],
        "minutesEarnedThisMonth": 50,
        "allocationsThisMonth": [{"description": "Reunión de tesis", "minutes": 90}],
        "minutesConsumedThisMonth": 90, "totalBalanceMinutes": -40,
        "pendingArticles": [{"title": "Next one", "authors": "Q", "year": 2021, "is_milestone": False}],
    }
    data.update(over)
    return data


def test_monthly_report_email(outbox):
    from tools.prionread.native import emails
    emails.send_monthly_report_email(USER, _monthly_data(), ["boss@example.org", "b2@example.org"])
    emails.send_monthly_report_email(USER, _monthly_data(
        articlesThisMonth=[], avgScoreThisMonth=None, bonusCreditsThisMonth=[], minutesEarnedThisMonth=0,
        allocationsThisMonth=[], minutesConsumedThisMonth=0, totalBalanceMinutes=0, pendingArticles=[]))
    m, empty = outbox
    assert m["to"] == "ana@example.org" and m["cc"] == ["boss@example.org", "b2@example.org"]
    assert m["subject"] == "📊 Tu resumen mensual PrionRead — Noviembre 2026"
    for piece in ("Noviembre 2026", "Read one", "⭐ 8.5/10", "8.5/10", "+50 min", "−1h 30min",
                  "Deuda pendiente", "−40 min", "40% completado", "4 de 10 artículos", "1. Next one",
                  "Tiempo dedicado por Jokin"):
        assert piece in m["html"], piece
    assert not empty["cc"]
    assert "Ningún artículo completado este mes" in empty["html"]
    assert "Tiempo dedicado por Jokin" not in empty["html"] and "Saldo a tu favor" in empty["html"]
    assert emails.build_monthly_report_html(USER, _monthly_data()) == m["html"]


def test_threshold_alert_email(outbox):
    from tools.prionread.native import emails
    rule = {"type": "articles_remaining", "threshold": 3, "label": "Casi terminan"}
    emails.send_threshold_alert_email(ADMIN, USER, rule, {"total": 10, "pending": 1})
    emails.send_threshold_alert_email(ADMIN, USER, {"type": "articles_percentage", "threshold": 25, "label": None},
                                      {"total": 8, "pending": 2})
    a, b = outbox
    assert a["to"] == b["to"] == "boss@example.org"
    assert a["subject"] == "🔔 PrionRead — Ana María López le quedan solo 1 artículo pendientes"
    assert "umbral configurado: ≤ 3)" in a["html"] and "Casi terminan" in a["html"]
    assert "90% completado · 10% pendiente" in a["html"]
    assert b["subject"] == "🔔 PrionRead — Ana María López ha completado el 75% de su lista de lectura"
    assert "<strong>25%</strong>" in b["html"] and "Regla activa" not in b["html"]
    assert "/prionread/admin/dashboard" in b["html"]


def test_send_failure_raises(monkeypatch):
    import core.smtp_client as smtp
    monkeypatch.setattr(smtp, "send_email", lambda *a, **k: False)
    from tools.prionread.native import emails
    with pytest.raises(RuntimeError):
        emails.send_custom_email(USER, "hola")


# ── notification rules ──────────────────────────────────────────────────────

def test_rules_crud(outbox):
    client, ids = make_client("admin")
    assert client.get("/prionread/api/admin/notification-rules").get_json() == {"rules": []}

    for body, msg in (({"type": "nope", "threshold": 2}, "type must be articles_remaining or articles_percentage"),
                      ({"type": "articles_remaining", "threshold": 0}, "threshold must be a positive integer"),
                      ({"type": "articles_remaining", "threshold": "x"}, "threshold must be a positive integer"),
                      ({"type": "articles_percentage", "threshold": 101}, "percentage threshold cannot exceed 100")):
        r = client.post("/prionread/api/admin/notification-rules", json=body)
        assert r.status_code == 400 and r.get_json() == {"error": msg}

    r = client.post("/prionread/api/admin/notification-rules",
                    json={"type": "articles_remaining", "threshold": "2", "target_user_id": ids["student"],
                          "label": "  Pocos  "})
    assert r.status_code == 201
    rule = r.get_json()["rule"]
    assert set(rule) == {"id", "type", "threshold", "target_user_id", "is_active", "label",
                         "created_at", "updated_at"}
    assert (rule["type"], rule["threshold"], rule["target_user_id"], rule["is_active"], rule["label"]) == \
        ("articles_remaining", 2, ids["student"], True, "Pocos")
    assert rule["created_at"].endswith("Z")
    r2 = client.post("/prionread/api/admin/notification-rules",
                     json={"type": "articles_percentage", "threshold": 50, "target_user_id": "", "label": ""})
    rule2 = r2.get_json()["rule"]
    assert rule2["target_user_id"] is None and rule2["label"] is None

    listed = client.get("/prionread/api/admin/notification-rules").get_json()["rules"]
    assert [x["id"] for x in listed] == [rule2["id"], rule["id"]]            # newest first
    by_id = {x["id"]: x for x in listed}
    assert by_id[rule["id"]]["targetUser"] == {"id": ids["student"], "name": "Student User",
                                               "email": "student@example.org"}
    assert by_id[rule2["id"]]["targetUser"] is None
    for x in listed:
        assert (x["last_sent"], x["last_sent_student"], x["trigger_count_30d"]) == (None, None, 0)

    r = client.patch(f"/prionread/api/admin/notification-rules/{rule['id']}",
                     json={"is_active": False, "threshold": 4, "label": "Nuevo", "type": "articles_percentage"})
    patched = r.get_json()["rule"]
    assert r.status_code == 200
    assert (patched["is_active"], patched["threshold"], patched["label"], patched["type"]) == \
        (False, 4, "Nuevo", "articles_remaining")                           # type is not editable
    missing = str(uuid.uuid4())
    assert client.patch(f"/prionread/api/admin/notification-rules/{missing}", json={}).status_code == 404
    r = client.delete(f"/prionread/api/admin/notification-rules/{missing}")
    assert r.status_code == 404 and r.get_json() == {"error": "Rule not found"}

    today = dt.datetime.now(dt.timezone.utc).date().isoformat()
    _exec("INSERT INTO notification_logs (rule_id, user_id, sent_date) VALUES (:r, :u, :d)",
          r=rule["id"], u=ids["other"], d=today)
    _exec("INSERT INTO notification_logs (rule_id, user_id, sent_date) VALUES (:r, :u, :d)",
          r=rule["id"], u=ids["student"], d="2020-01-01")
    listed = {x["id"]: x for x in client.get("/prionread/api/admin/notification-rules").get_json()["rules"]}
    assert (listed[rule["id"]]["last_sent"], listed[rule["id"]]["last_sent_student"],
            listed[rule["id"]]["trigger_count_30d"]) == (today, "Other User", 1)

    r = client.delete(f"/prionread/api/admin/notification-rules/{rule['id']}")
    assert r.status_code == 200 and r.get_json() == {"deleted": True}
    assert _exec("SELECT COUNT(*) AS n FROM notification_logs")[0]["n"] == 0
    assert len(client.get("/prionread/api/admin/notification-rules").get_json()["rules"]) == 1


def test_run_rules_sends_once_per_day(outbox):
    client, ids = make_client("admin")
    assert client.post("/prionread/api/admin/notification-rules/run").get_json() == \
        {"ok": True, "checked": 0, "sent": 0}

    arts = [_article(f"P{i}") for i in range(4)]
    for i, a in enumerate(arts):                      # student: 1 pending of 4 → 25 %
        _assign(ids["student"], a, "pending" if i == 0 else "read")
        _assign(ids["other"], a, "pending")           # other: 4 pending of 4
    client.post("/prionread/api/admin/notification-rules",
                json={"type": "articles_remaining", "threshold": 2, "label": "quedan pocos"})
    client.post("/prionread/api/admin/notification-rules",
                json={"type": "articles_percentage", "threshold": 10})          # nobody is ≤ 10 %
    inactive = client.post("/prionread/api/admin/notification-rules",
                           json={"type": "articles_remaining", "threshold": 50}).get_json()["rule"]
    client.patch(f"/prionread/api/admin/notification-rules/{inactive['id']}", json={"is_active": False})

    res = client.post("/prionread/api/admin/notification-rules/run").get_json()
    assert res == {"ok": True, "checked": 2, "sent": 1, "errors": 0}
    assert len(outbox) == 1                           # one admin, one student over the threshold
    assert outbox[0]["to"] == "admin@example.org"
    assert outbox[0]["subject"] == "🔔 PrionRead — Student User le quedan solo 1 artículo pendientes"
    logs = _exec("SELECT user_id, sent_date FROM notification_logs")
    assert [(str(r["user_id"]), r["sent_date"]) for r in logs] == \
        [(ids["student"], dt.datetime.now(dt.timezone.utc).date())]

    again = client.post("/prionread/api/admin/notification-rules/run").get_json()
    assert again == {"ok": True, "checked": 2, "sent": 0, "errors": 0}
    assert len(outbox) == 1                           # not again the same day

    # a log from Node for yesterday does not block today's alert
    _exec("UPDATE notification_logs SET sent_date = sent_date - 1")
    assert client.post("/prionread/api/admin/notification-rules/run").get_json()["sent"] == 1
    assert len(outbox) == 2


def test_run_rules_counts_send_errors(monkeypatch):
    client, ids = make_client("admin")
    _assign(ids["student"], _article(), "pending")
    client.post("/prionread/api/admin/notification-rules", json={"type": "articles_remaining", "threshold": 5,
                                                                 "target_user_id": ids["student"]})
    import core.smtp_client as smtp
    monkeypatch.setattr(smtp, "send_email", lambda *a, **k: False)
    assert client.post("/prionread/api/admin/notification-rules/run").get_json() == \
        {"ok": True, "checked": 1, "sent": 0, "errors": 1}
    assert _exec("SELECT COUNT(*) AS n FROM notification_logs")[0]["n"] == 0     # will retry


# ── reminders ───────────────────────────────────────────────────────────────

def test_weekly_reminders_select_students_with_pending(outbox):
    client, ids = make_client("admin")
    a1, a2 = _article("Milestone paper", is_milestone=True), _article("Plain paper", priority=5)
    _assign(ids["student"], a1, "pending")
    _assign(ids["student"], a2, "pending")
    done = _assign(ids["student"], _article("Done"), "evaluated")
    _exec("INSERT INTO evaluations (user_article_id, questions, score) VALUES (:u, '[]', 8)", u=done)
    _assign(ids["other"], a1, "read")                 # nothing pending → skipped
    _assign(ids["admin"], a2, "pending")              # admins get no reminder

    res = client.post("/prionread/api/admin/notifications/weekly-reminders").get_json()
    assert res == {"ok": True, "sent": 1, "skipped": 1, "errors": 0}
    assert [m["to"] for m in outbox] == ["student@example.org"]
    html = outbox[0]["html"]
    assert outbox[0]["subject"] == "📚 PrionRead: Tu resumen semanal"
    assert html.index("1. Milestone paper") < html.index("2. Plain paper")
    assert "Artículos evaluados: <strong>1</strong>" in html and "<strong>33%</strong>" in html
    assert "<strong>8.0/10</strong>" in html


def test_inactivity_reminders_select_inactive_students(outbox):
    client, ids = make_client("admin")
    old = dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=20, hours=1)
    _assign(ids["student"], _article("Old pending"), "pending", updated_at=old)
    _assign(ids["other"], _article("Fresh pending"), "pending")                  # active → skipped

    res = client.post("/prionread/api/admin/notifications/inactivity-reminders").get_json()
    assert res == {"ok": True, "sent": 1, "skipped": 1, "errors": 0}
    assert [m["to"] for m in outbox] == ["student@example.org"]
    assert outbox[0]["subject"] == "📬 Mensaje del Administrador – PrionRead"
    assert "Te echamos de menos en PrionRead" in outbox[0]["html"]
    assert "Llevamos 20 días sin verte por aquí" in outbox[0]["html"]

    # inactive but nothing pending → skipped too
    _exec("UPDATE user_articles SET status = 'read' WHERE user_id = :u", u=ids["student"])
    _exec("UPDATE user_articles SET updated_at = :t WHERE user_id = :u", u=ids["student"], t=old)
    res = client.post("/prionread/api/admin/notifications/inactivity-reminders").get_json()
    assert res == {"ok": True, "sent": 0, "skipped": 2, "errors": 0}


def test_monthly_reports(outbox):
    client, ids = make_client("admin")
    from tools.prionread.native import notifications_api as na
    now = dt.datetime.now(dt.timezone.utc)
    last_month = (now.replace(day=1) - dt.timedelta(days=1)).replace(day=15)
    art = _article("Monthly paper")
    ua = _assign(ids["student"], art, "evaluated", updated_at=last_month)
    _assign(ids["student"], _article("Pending paper"), "pending")
    _exec("INSERT INTO evaluations (user_article_id, questions, score) VALUES (:u, '[]', 9)", u=ua)
    _exec("INSERT INTO bonus_credits (user_id, article_id, pages, minutes_earned, created_at) "
          "VALUES (:u, :a, 10, 50, :t)", u=ids["student"], a=art, t=last_month)
    _exec("INSERT INTO bonus_credits (user_id, article_id, pages, minutes_earned) VALUES (:u, NULL, 0, 200)",
          u=ids["student"])
    _exec("INSERT INTO bonus_allocations (user_id, description, minutes, created_at) VALUES (:u, 'Tesis', 30, :t)",
          u=ids["student"], t=last_month)

    data = na.get_monthly_report_data(ids["student"])
    assert (data["periodYear"], data["periodMonth"]) == (last_month.year, last_month.month)
    assert data["monthName"] == na.MONTH_NAMES_ES[last_month.month - 1]
    assert [a["article"]["title"] for a in data["articlesThisMonth"]] == ["Monthly paper"]
    assert data["articlesThisMonth"][0]["latestScore"] == 9
    assert (data["totalReadCumulative"], data["totalAssigned"], data["completionPct"]) == (1, 2, 50)
    assert (data["avgScoreThisMonth"], data["minutesEarnedThisMonth"], data["minutesConsumedThisMonth"],
            data["totalBalanceMinutes"]) == (9, 50, 30, 220)
    assert data["bonusCreditsThisMonth"][0]["article"]["title"] == "Monthly paper"
    assert [a["title"] for a in data["pendingArticles"]] == ["Pending paper"]

    assert na.send_monthly_reports_to_all() == {"sent": 2, "errors": 0}
    assert sorted(m["to"] for m in outbox) == ["other@example.org", "student@example.org"]
    assert all(m["cc"] == ["admin@example.org"] for m in outbox)
    mine = next(m for m in outbox if m["to"] == "student@example.org")
    assert "Monthly paper" in mine["html"] and "⭐ 9.0/10" in mine["html"]


def test_scheduler_registers_node_schedules(monkeypatch):
    make_client("admin")
    _exec("DROP TABLE IF EXISTS prionread_job_runs")        # claims of an earlier test run
    from tools.prionread.native import notifications_api as na

    class App:
        import logging
        logger = logging.getLogger("test")

    app = App()
    sched = na.start_scheduler(app)
    try:
        assert sched is not None and na.start_scheduler(app) is sched
        assert str(sched.timezone) == "Europe/Madrid"
        jobs = {j.id: j for j in sched.get_jobs()}
        assert set(jobs) == {"prionread_weekly_reminders", "prionread_inactivity_reminders",
                             "prionread_threshold_alerts", "prionread_monthly_reports"}

        def fields(job_id):
            return {f.name: str(f) for f in jobs[job_id].trigger.fields if not f.is_default}

        assert fields("prionread_weekly_reminders") == {"day_of_week": "mon", "hour": "9", "minute": "0"}
        assert fields("prionread_inactivity_reminders") == {"day_of_week": "wed", "hour": "10", "minute": "0"}
        assert fields("prionread_threshold_alerts") == {"hour": "8", "minute": "0"}
        assert fields("prionread_monthly_reports") == {"day": "1-7", "day_of_week": "mon", "hour": "9",
                                                       "minute": "0"}
        assert all(str(j.trigger.timezone) == "Europe/Madrid" for j in jobs.values())
        assert all(j.misfire_grace_time for j in jobs.values())
    finally:
        sched.shutdown(wait=False)

    # a period is claimed once, whichever worker asks
    period = "test-" + uuid.uuid4().hex
    assert na._claim_period("weekly-reminders", period) is True
    assert na._claim_period("weekly-reminders", period) is False

    # the scheduled bodies: each sends once per period
    calls = []
    monkeypatch.setattr(na, "send_weekly_reminders_to_all", lambda: calls.append("weekly"))
    monkeypatch.setattr(na, "send_monthly_reports_to_all", lambda: calls.append("monthly"))
    monkeypatch.setattr(na, "_madrid_today", lambda: dt.date(2031, 3, 3))
    for _ in range(2):
        na._guarded("prionread_weekly_reminders", na._job_weekly)()
        na._guarded("prionread_monthly_reports", na._job_monthly)()
    assert calls == ["weekly", "monthly"]

    monkeypatch.setattr(na, "send_inactivity_reminders", lambda: calls.append("inactivity"))
    monkeypatch.setattr(na, "_madrid_today", lambda: dt.date(2031, 3, 5))      # week 1 of the month: odd
    na._job_inactivity()
    monkeypatch.setattr(na, "_madrid_today", lambda: dt.date(2031, 3, 12))     # week 2: runs
    na._job_inactivity()
    na._job_inactivity()
    assert calls == ["weekly", "monthly", "inactivity"]


# ── reports ─────────────────────────────────────────────────────────────────

def _seed_reports(ids):
    a1 = _article("Alpha", is_milestone=True, priority=5, tags=["prp", "structure"])
    a2 = _article("Beta", priority=4, tags=["therapy"])
    a3 = _article("Gamma", priority=2, tags=["prp"])
    a4 = _article("Delta", priority=1, tags=["diagnosis"])
    ua1 = _assign(ids["student"], a1, "evaluated", read_date="2026-03-10")
    _exec("UPDATE user_articles SET evaluation_date = '2026-03-12', summary_date = '2026-03-11', "
          "created_at = '2026-03-02T00:00:00Z' WHERE id = :i", i=ua1)
    _assign(ids["student"], a2, "pending")
    _assign(ids["other"], a1, "pending")
    _exec("INSERT INTO evaluations (user_article_id, questions, score) VALUES (:u, '[]', 6), (:u, '[]', 9)",
          u=ua1)
    _exec("INSERT INTO article_summaries (user_article_id, content) VALUES (:u, 'resumen')", u=ua1)
    _exec("INSERT INTO article_ratings (user_id, article_id, rating) VALUES (:u, :a, 5)", u=ids["student"], a=a1)
    _exec("INSERT INTO article_ratings (user_id, article_id, rating) VALUES (:u, :a, 4)", u=ids["other"], a=a3)
    return a1, a2, a3, a4


def test_global_summary_report():
    client, ids = make_client("admin")
    a1, *_ = _seed_reports(ids)
    r = client.get("/prionread/api/admin/reports/global-summary")
    assert r.status_code == 200
    body = r.get_json()
    assert set(body) == {"date_range", "globalStats", "students", "topArticles"}
    assert body["date_range"] == "All time"
    assert body["globalStats"] == {"total_students": 2, "total_admins": 1, "total_articles": 4,
                                   "total_milestones": 1, "total_reads": 1, "avg_evaluation_score": 7.5,
                                   "avg_completion_rate": 0.25}
    first = body["students"][0]
    assert first == {"id": ids["student"], "name": "Student User", "email": "student@example.org",
                     "stats": {"total_assigned": 3, "total_read": 2, "total_evaluated": 2, "avg_score": 7.5,
                               "completion_rate": 0.67}}       # same SQL as Node: the join on evaluations
    #                                                            counts an article once per evaluation
    assert body["students"][1]["stats"] == {"total_assigned": 1, "total_read": 0, "total_evaluated": 0,
                                            "avg_score": None, "completion_rate": 0}
    top = body["topArticles"][0]
    assert set(top) == {"id", "title", "year", "times_read", "avg_rating"}
    assert (top["id"], top["title"], top["avg_rating"]) == (a1, "Alpha", 5)

    r = client.get("/prionread/api/admin/reports/global-summary?start_date=2026-04-01&end_date=2026-04-30")
    body = r.get_json()
    assert body["date_range"] == "2026-04-01 – 2026-04-30"
    assert body["globalStats"]["total_reads"] == 0 and body["globalStats"]["avg_evaluation_score"] is None
    assert client.get("/prionread/api/admin/reports/global-summary?start_date=2026-03-01").get_json()[
        "date_range"] == "From 2026-03-01"

    for qs, msg in (("start_date=1-2-3", "start_date must be YYYY-MM-DD"),
                    ("end_date=tomorrow", "end_date must be YYYY-MM-DD"),
                    ("format=xml", "format must be json, csv, or pdf")):
        r = client.get(f"/prionread/api/admin/reports/global-summary?{qs}")
        assert r.status_code == 400 and r.get_json() == {"error": msg}

    r = client.get("/prionread/api/admin/reports/global-summary?format=csv")
    assert r.status_code == 200 and r.headers["Content-Type"] == "text/csv; charset=utf-8"
    today = dt.datetime.now(dt.timezone.utc).date().isoformat()
    assert r.headers["Content-Disposition"] == f'attachment; filename="prionread-global-summary-{today}.csv"'
    lines = r.get_data(as_text=True).split("\n")
    assert lines[0] == ('"Name","Email","Total Assigned","Total Read","Total Evaluated","Avg Score",'
                        '"Completion Rate"')
    assert lines[1] == '"Student User","student@example.org",3,2,2,7.5,0.67'
    assert lines[2] == '"Other User","other@example.org",1,0,0,,0'

    r = client.get("/prionread/api/admin/reports/global-summary?format=PDF")
    assert r.status_code == 200 and r.headers["Content-Type"] == "application/pdf"
    assert r.headers["Content-Disposition"] == f'attachment; filename="prionread-global-report-{today}.pdf"'
    assert r.data.startswith(b"%PDF")


def test_student_progress_report():
    client, ids = make_client("admin")
    a1, *_ = _seed_reports(ids)
    base = "/prionread/api/admin/reports/student-progress"
    r = client.get(base)
    assert r.status_code == 400 and r.get_json() == {"error": "user_id query param is required"}
    r = client.get(f"{base}?user_id={uuid.uuid4()}")
    assert r.status_code == 404 and r.get_json() == {"error": "User not found"}
    assert client.get(f"{base}?user_id={ids['student']}&format=doc").status_code == 400

    body = client.get(f"{base}?user_id={ids['student']}").get_json()
    assert set(body) == {"date_range", "student", "stats", "readingHistory", "labComparison"}
    assert body["student"] == {"id": ids["student"], "name": "Student User", "email": "student@example.org",
                               "photo_url": None, "year_started": 2024}
    assert body["stats"] == {"total_assigned": 2, "total_read": 1, "total_evaluated": 1, "avg_score": 7.5,
                             "completion_rate": 0.5}
    assert body["readingHistory"] == [{
        "article": {"id": a1, "title": "Alpha", "authors": "Prusiner S, Aguzzi A, Collinge J", "year": 2020},
        "read_date": "2026-03-10", "summary_created": True, "evaluation_score": 9,
        "time_to_complete_days": 10}]
    assert body["labComparison"] == {"rank": 1, "total_students": 2, "percentile": 100,
                                     "avg_lab_completion_rate": 25}

    r = client.get(f"{base}?user_id={ids['student']}&format=csv")
    today = dt.datetime.now(dt.timezone.utc).date().isoformat()
    assert r.headers["Content-Disposition"] == f'attachment; filename="prionread-student-student-user-{today}.csv"'
    assert r.get_data(as_text=True) == (
        '"Article Title","Year","Read Date","Summary Created","Evaluation Score","Days to Complete"\n'
        '"Alpha",2020,"2026-03-10",true,9,10')

    r = client.get(f"{base}?user_id={ids['student']}&format=pdf")
    assert r.headers["Content-Type"] == "application/pdf" and r.data.startswith(b"%PDF")
    assert r.headers["Content-Disposition"] == f'attachment; filename="prionread-student-Student-User-{today}.pdf"'


def test_reading_recommendations_report():
    client, ids = make_client("admin")
    a1, a2, a3, a4 = _seed_reports(ids)
    body = client.get("/prionread/api/admin/reports/reading-recommendations?format=pdf").get_json()
    assert set(body) == {"recommendations"}
    recs = {x["user"]["id"]: x for x in body["recommendations"]}
    assert set(recs) == {ids["student"], ids["other"]}

    mine = recs[ids["student"]]
    assert mine["user"] == {"id": ids["student"], "name": "Student User", "email": "student@example.org"}
    assert [(x["id"], x["reason"], x["priority_score"]) for x in mine["recommendations"]] == [
        (a2, "pending_assignment", 8), (a3, "highly_rated", 7), (a4, "tag_gap", 5)]
    assert set(mine["recommendations"][0]) == {"id", "title", "authors", "year", "is_milestone", "priority",
                                               "tags", "avg_rating", "reason", "priority_score"}
    assert mine["recommendations"][1]["avg_rating"] == 4 and mine["recommendations"][0]["avg_rating"] is None
    cov = mine["coverage_summary"]
    assert (cov["total_articles"], cov["assigned"], cov["read"], cov["coverage_rate"]) == (4, 2, 1, 0.25)
    assert sorted(cov["tag_gaps"]) == ["diagnosis", "therapy"]

    other = recs[ids["other"]]
    assert [(x["id"], x["reason"]) for x in other["recommendations"]][:2] == [
        (a1, "pending_assignment"), (a3, "highly_rated")]
    assert other["coverage_summary"]["coverage_rate"] == 0
    assert sorted(other["coverage_summary"]["tag_gaps"]) == ["diagnosis", "prp", "structure", "therapy"]


# ── permissions ─────────────────────────────────────────────────────────────

def test_students_get_403(outbox):
    client, _ = make_client("student")
    rid = str(uuid.uuid4())
    calls = [("get", "/admin/notification-rules"), ("post", "/admin/notification-rules"),
             ("patch", f"/admin/notification-rules/{rid}"), ("delete", f"/admin/notification-rules/{rid}"),
             ("post", "/admin/notification-rules/run"), ("post", "/admin/notifications/weekly-reminders"),
             ("post", "/admin/notifications/inactivity-reminders"), ("get", "/admin/reports/global-summary"),
             ("get", "/admin/reports/student-progress"), ("get", "/admin/reports/reading-recommendations")]
    for method, path in calls:
        r = getattr(client, method)("/prionread/api" + path, json={} if method != "get" else None)
        assert r.status_code == 403, (method, path)
        assert r.get_json() == {"error": "Admin access required"}
    assert outbox == []


def test_anonymous_gets_401():
    client, _ = make_client("student")
    with client.session_transaction() as s:
        s.clear()
    r = client.get("/prionread/api/admin/reports/global-summary")
    assert r.status_code == 401
