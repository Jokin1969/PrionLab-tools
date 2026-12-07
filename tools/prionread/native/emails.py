"""PrionRead e-mails — port of prionread/backend/services/emailService.js.

One snake_case function per function exported by the Node module, same
parameters in the same order:

    build_onboarding_html(user, temp_password)            -> str
    send_welcome_email(user, temp_password)
    send_onboarding_email(user, temp_password)
    send_password_reset_email(user, temp_password)
    send_reminder_email(user, stats, next_articles)
    send_custom_email(user, message)
    build_bonus_intro_html(user, bonus_minutes=200)       -> str
    send_bonus_intro_email(user, bonus_minutes=200)
    send_bonus_earned_email(user, info)        info: minutes, articleTitle, totalBalance
    build_monthly_report_html(user, data)                 -> str
    send_monthly_report_email(user, data, admin_emails=None)
    send_threshold_alert_email(admin, student, rule, stats)

`user` (and admin/student/rule/article) are plain dicts with the columns of
their table. The send_* functions return None and RAISE when the message
could not be sent, as the Node ones rejected — callers that must not fail
wrap them in try/except exactly where the Node code had try/catch.

Dict arguments that came from JS objects (`info`, `data`) are read by their
Node key (camelCase) and, failing that, by the snake_case spelling, so a
caller may use either.

Mail goes out through core.smtp_client.send_email (the app's only SMTP
layer). Links point at <APP_URL>/prionread/...
"""
from __future__ import annotations

import datetime as _dt
import html as _html
import logging
import math
import re
from typing import Any, Optional

logger = logging.getLogger(__name__)


# ── helpers ─────────────────────────────────────────────────────────────────

def _app_url() -> str:
    """Public base of the PrionRead UI (Node: FRONTEND_URL + PRIONREAD_BASE)."""
    try:
        from config import APP_URL
        return (APP_URL or "").rstrip("/") + "/prionread"
    except Exception:
        return "/prionread"


def _first_name(name: Any) -> str:
    parts = str(name or "").strip().split()
    return parts[0] if parts else ""


def _e(value: Any) -> str:
    """Escape a value typed by a person (names, labels, free text)."""
    return _html.escape("" if value is None else str(value), quote=False)


def _get(d: Any, key: str, default: Any = None) -> Any:
    """d[key] by its Node (camelCase) name or its snake_case spelling."""
    if d is None:
        return default
    if not isinstance(d, dict):
        if hasattr(d, "_mapping"):
            d = d._mapping
        else:
            return getattr(d, key, default)
    if key in d:
        return d[key]
    snake = re.sub(r"(?<!^)(?=[A-Z])", "_", key).lower()
    if snake in d:
        return d[snake]
    return default


def _num(v: Any) -> float:
    try:
        return float(v or 0)
    except (TypeError, ValueError):
        return 0.0


def _fixed(v: Any, digits: int = 1) -> str:
    """Number.prototype.toFixed: exact value, ties away from zero."""
    from decimal import Decimal, ROUND_HALF_UP
    return str(Decimal(float(v)).quantize(Decimal(1).scaleb(-digits), rounding=ROUND_HALF_UP))


def _int(v: Any) -> int:
    return int(_num(v))


def _authors2(authors: Any, split_string: bool) -> str:
    if isinstance(authors, (list, tuple)):
        return ", ".join(str(a) for a in authors[:2])
    if not authors:
        return ""
    if split_string:
        return ", ".join(str(authors).split(",")[:2])
    return str(authors)


def _to_text(html: str) -> str:
    """Plain-text alternative of an HTML body (the Node mails were HTML only)."""
    t = re.sub(r"(?is)<!--.*?-->", "", html)
    t = re.sub(r'(?is)<a\b[^>]*href="([^"]+)"[^>]*>(.*?)</a>',
               lambda m: f"{re.sub(r'<[^>]+>', '', m.group(2)).strip()} ({m.group(1)})", t)
    t = re.sub(r"(?i)<br\s*/?>|</(p|div|h[1-6]|li|tr|table)>", "\n", t)
    t = re.sub(r"(?s)<[^>]+>", "", t)
    t = _html.unescape(t)
    lines = [re.sub(r"[ \t\r\f\v]+", " ", ln).strip() for ln in t.split("\n")]
    out, blank = [], False
    for ln in lines:
        if ln:
            out.append(ln)
            blank = False
        elif out and not blank:
            out.append("")
            blank = True
    return "\n".join(out).strip() + "\n"


def _send(to: str, subject: str, html: str, cc: Optional[list] = None) -> None:
    from core import smtp_client
    if not to:
        raise RuntimeError("No recipients defined")
    ok = smtp_client.send_email(to=to, subject=subject, body=_to_text(html), html=html,
                                cc=[c for c in (cc or []) if c] or None)
    if not ok:
        raise RuntimeError(f"El envío del email a {to} falló (revisa el servidor SMTP).")


def _base(content: str) -> str:
    return f"""
  <div style="font-family: Arial, sans-serif; max-width: 600px; margin: 0 auto; color: #111827;">
    {content}
    <hr style="margin: 30px 0; border: none; border-top: 1px solid #e5e7eb;">
    <p style="color: #6b7280; font-size: 12px; text-align: center;">
      PrionRead – Sistema de Gestión de Lectura Científica
    </p>
  </div>
"""


def _step_html(n: int, text: str) -> str:
    return f"""
  <table style="width:100%;border-collapse:collapse;margin-bottom:12px;">
    <tr>
      <td style="width:36px;vertical-align:top;">
        <div style="background:#4F46E5;color:white;width:28px;height:28px;border-radius:50%;text-align:center;line-height:28px;font-weight:bold;font-size:13px;">{n}</div>
      </td>
      <td style="vertical-align:top;padding-left:10px;color:#374151;font-size:14px;padding-top:4px;">{text}</td>
    </tr>
  </table>
"""


_SAME_ACCOUNT = ("PrionRead usa tu cuenta de PrionLab: entras con las mismas credenciales "
                 "(el mismo email y la misma contraseña).")


# ── Onboarding / welcome / password ─────────────────────────────────────────

def build_onboarding_html(user: dict, temp_password: Any) -> str:
    """Onboarding e-mail HTML — shared by send_onboarding_email and the preview endpoint."""
    app_url = _app_url()
    if temp_password:
        pw_block = f"""<p style="margin:6px 0 8px;color:#374151;"><strong>Contraseña temporal:</strong></p>
          <div style="background:#fff;border:2px dashed #4F46E5;padding:12px 16px;border-radius:6px;text-align:center;">
            <code style="font-size:22px;letter-spacing:4px;color:#1e1b4b;font-weight:bold;">{_e(temp_password)}</code>
          </div>
          <p style="margin:10px 0 0;color:#374151;font-size:13px;">{_SAME_ACCOUNT}</p>
          <p style="margin:10px 0 0;color:#6b7280;font-size:12px;">⚠️ Cambia esta contraseña en tu perfil después de tu primer acceso.</p>"""
        step1 = ('Entra con tu cuenta de PrionLab (el mismo email y la contraseña temporal) → '
                 '<strong>cámbiala en tu perfil</strong> nada más acceder.')
    else:
        pw_block = f"""<p style="margin:6px 0 0;color:#374151;"><strong>Contraseña:</strong> la de tu cuenta de PrionLab.</p>
          <p style="margin:10px 0 0;color:#374151;font-size:13px;">{_SAME_ACCOUNT}</p>"""
        step1 = ('Entra con tu cuenta de PrionLab (las mismas credenciales: el mismo email y '
                 'la misma contraseña).')
    return f"""
    <div style="font-family:Arial,sans-serif;max-width:600px;margin:0 auto;color:#111827;">

      <!-- Header -->
      <div style="background:#4F46E5;padding:32px 24px;text-align:center;border-radius:12px 12px 0 0;">
        <p style="color:rgba(255,255,255,0.85);font-size:12px;margin:0 0 8px;letter-spacing:2px;text-transform:uppercase;">Laboratorio de Investigación</p>
        <h1 style="color:#ffffff;margin:0;font-size:26px;">📚 Bienvenid@ a PrionRead</h1>
        <p style="color:rgba(255,255,255,0.8);margin:8px 0 0;font-size:14px;">Tu plataforma de lectura científica</p>
      </div>

      <!-- Body -->
      <div style="background:#ffffff;padding:32px 24px;border:1px solid #e5e7eb;border-top:none;">

        <p style="font-size:16px;margin-top:0;">Hola <strong>{_e(_first_name(user.get("name")))}</strong>,</p>
        <p style="color:#374151;line-height:1.6;">Tu cuenta en PrionRead está lista. Aquí tienes todo lo que necesitas para empezar.</p>

        <!-- Credentials -->
        <div style="background:#f8fafc;border:1px solid #e2e8f0;border-left:4px solid #4F46E5;padding:20px;border-radius:0 8px 8px 0;margin:24px 0;">
          <h3 style="margin:0 0 12px;color:#4F46E5;font-size:14px;letter-spacing:1px;">🔑 TUS CREDENCIALES DE ACCESO</h3>
          <p style="margin:6px 0;color:#374151;"><strong>Email:</strong> {_e(user.get("email"))}</p>
          {pw_block}
        </div>

        <!-- Why PrionRead -->
        <div style="background:#faf5ff;border-left:4px solid #7C3AED;padding:20px;border-radius:0 8px 8px 0;margin:24px 0;">
          <h3 style="margin:0 0 14px;color:#7C3AED;font-size:14px;letter-spacing:1px;">💡 POR QUÉ EXISTE PRIONREAD</h3>
          <ol style="margin:0;padding-left:18px;color:#374151;line-height:1.9;font-size:14px;">
            <li style="margin-bottom:8px;">PrionRead convierte la lectura científica en un hábito estructurado con artículos ya seleccionados para ti — no pierdes tiempo buscando qué leer.</li>
            <li style="margin-bottom:8px;">Leer, resumir y autoevaluarte no es una obligación: es construir la <strong>munición intelectual</strong> que alimenta tu creatividad científica futura.</li>
            <li style="margin-bottom:8px;">No hay ideas nuevas sin conocimiento previo — los papers de PrionRead son la materia prima de tus futuros descubrimientos.</li>
            <li style="margin-bottom:8px;">Tu supervisor verá tu progreso: no para vigilar, sino para <strong>acompañarte</strong> y animarte cuando te estanques.</li>
            <li>El compromiso es real (2–3 artículos/semana), pero es la inversión que más fruto da: base sólida, criterio lector y confianza científica para toda tu carrera.</li>
          </ol>
        </div>

        <!-- Mini-guide -->
        <div style="background:#f0fdf4;border-left:4px solid #10B981;padding:20px;border-radius:0 8px 8px 0;margin:24px 0;">
          <h3 style="margin:0 0 16px;color:#047857;font-size:14px;letter-spacing:1px;">🚀 CÓMO EMPEZAR — 5 PASOS</h3>
          {_step_html(1, step1)}
          {_step_html(2, 'En <strong>Mis Artículos</strong> verás los que tienes asignados — empieza por los <span style="background:#FEF3C7;color:#92400E;padding:2px 5px;border-radius:3px;font-size:12px;">⭐ Milestones</span>, son los cimientos del campo.')}
          {_step_html(3, 'Lee el PDF completo → escribe tu <strong>resumen</strong>. Hay asistencia de IA disponible, pero úsala <em>después</em> de leer, no antes.')}
          {_step_html(4, 'Realiza la <strong>autoevaluación</strong> del artículo para consolidar lo aprendido. Es el gimnasio de tu comprensión científica.')}
          {_step_html(5, 'Consulta tu <strong>Dashboard</strong> para ver tu progreso, logros y recomendaciones personalizadas según tus gaps de conocimiento.')}
        </div>

        <!-- CTA -->
        <div style="text-align:center;margin:32px 0 16px;">
          <a href="{app_url}/login"
             style="display:inline-block;background:#4F46E5;color:white;padding:14px 36px;
                    text-decoration:none;border-radius:8px;font-weight:bold;font-size:16px;">
            Entrar en PrionRead →
          </a>
        </div>

        <p style="color:#6b7280;font-size:13px;text-align:center;margin-top:8px;">
          ¿Dudas o sugerencias? Escríbeme directamente o usa los comentarios dentro de la app.
        </p>

      </div>

      <!-- Footer -->
      <div style="background:#f9fafb;padding:16px 24px;border:1px solid #e5e7eb;border-top:none;border-radius:0 0 12px 12px;text-align:center;">
        <p style="color:#9ca3af;font-size:12px;margin:0;">PrionRead – Sistema de Gestión de Lectura Científica</p>
      </div>

    </div>
  """


def send_welcome_email(user: dict, temp_password: Any) -> None:
    if temp_password:
        creds = f"""<p><strong>Contraseña temporal:</strong>
            <code style="background-color: #fff; padding: 5px 10px; border-radius: 4px;">{_e(temp_password)}</code>
          </p>"""
        warn = "<p>⚠️ Por favor, <strong>cambia tu contraseña</strong> después de tu primer inicio de sesión.</p>"
    else:
        creds = "<p><strong>Contraseña:</strong> la de tu cuenta de PrionLab.</p>"
        warn = ""
    _send(user.get("email"), "🎓 Bienvenido a PrionRead", _base(f"""
        <h1 style="color: #4F46E5;">¡Bienvenido a PrionRead!</h1>
        <p>Hola {_e(_first_name(user.get("name")))},</p>
        <p>Tu cuenta ha sido creada. Aquí están tus credenciales de acceso:</p>
        <div style="background-color: #f3f4f6; padding: 20px; border-radius: 8px; margin: 20px 0;">
          <p><strong>Email:</strong> {_e(user.get("email"))}</p>
          {creds}
        </div>
        <p>{_SAME_ACCOUNT}</p>
        {warn}
        <p>
          <a href="{_app_url()}/login"
             style="display: inline-block; background-color: #4F46E5; color: white; padding: 12px 24px;
                    text-decoration: none; border-radius: 6px; margin-top: 20px;">
            Iniciar Sesión
          </a>
        </p>
      """))
    logger.info("prionread: bienvenida enviada a %s", user.get("email"))


def send_onboarding_email(user: dict, temp_password: Any) -> None:
    _send(user.get("email"), "📚 Bienvenid@ a PrionRead — Tus credenciales y guía de inicio",
          build_onboarding_html(user, temp_password))
    logger.info("prionread: onboarding enviado a %s", user.get("email"))


def send_password_reset_email(user: dict, temp_password: Any) -> None:
    _send(user.get("email"), "🔑 Tu contraseña ha sido reseteada", _base(f"""
        <h1 style="color: #4F46E5;">Contraseña Reseteada</h1>
        <p>Hola {_e(_first_name(user.get("name")))},</p>
        <p>Tu contraseña ha sido reseteada por el administrador.</p>
        <div style="background-color: #f3f4f6; padding: 20px; border-radius: 8px; margin: 20px 0;">
          <p><strong>Nueva contraseña temporal:</strong></p>
          <code style="background-color: #fff; padding: 10px 15px; border-radius: 4px;
                       font-size: 18px; display: inline-block;">{_e(temp_password)}</code>
        </div>
        <p>Es la contraseña de tu cuenta de PrionLab: PrionRead usa esas mismas credenciales.</p>
        <p>⚠️ Por favor, cambia esta contraseña lo antes posible desde tu perfil.</p>
        <p>
          <a href="{_app_url()}/login"
             style="display: inline-block; background-color: #4F46E5; color: white; padding: 12px 24px;
                    text-decoration: none; border-radius: 6px; margin-top: 20px;">
            Iniciar Sesión
          </a>
        </p>
      """))
    logger.info("prionread: reset de contraseña enviado a %s", user.get("email"))


# ── Reminders ───────────────────────────────────────────────────────────────

def send_reminder_email(user: dict, stats: dict, next_articles: Optional[list]) -> None:
    stats = stats or {}
    total_assigned = _num(_get(stats, "total_assigned"))
    evaluated = _get(stats, "evaluated") or 0
    completion_pct = _fixed((_num(evaluated) / total_assigned) * 100, 0) if total_assigned else "0"
    avg = _get(stats, "avg_score")
    avg_txt = _fixed(avg) if avg is not None else "—"

    items = []
    for idx, a in enumerate((next_articles or [])[:5]):
        milestone = bool(_get(a, "is_milestone"))
        tag = ('<br><span style="background-color: #FEF3C7; color: #92400E; padding: 2px 8px; '
               'border-radius: 3px; font-size: 12px;">⭐ Milestone</span>') if milestone else ""
        items.append(f"""
      <li style="background-color: #f9fafb; padding: 15px; margin: 10px 0; border-radius: 6px;
                 border-left: 3px solid {'#F59E0B' if milestone else '#4F46E5'};">
        <strong style="color: #111827;">{idx + 1}. {_get(a, "title") or ""}</strong><br>
        <span style="color: #6b7280; font-size: 14px;">
          {_e(_authors2(_get(a, "authors"), False))} ({_get(a, "year") or ""})
        </span>
        {tag}
      </li>
    """)
    next_block = f"""
          <h3 style="color: #4F46E5;">🎯 Próximas Lecturas Recomendadas</h3>
          <ul style="list-style: none; padding: 0;">{''.join(items)}</ul>
        """ if next_articles else ""

    _send(user.get("email"), "📚 PrionRead: Tu resumen semanal", _base(f"""
        <h1 style="color: #4F46E5;">📚 Tu Resumen Semanal</h1>
        <p>Hola {_e(_first_name(user.get("name")))},</p>
        <div style="background-color: #f0fdf4; border-left: 4px solid #10B981; padding: 15px; margin: 20px 0;">
          <h3 style="margin-top: 0; color: #047857;">Tu Progreso</h3>
          <p style="margin: 5px 0;">✅ Artículos evaluados: <strong>{evaluated}</strong></p>
          <p style="margin: 5px 0;">📊 Puntuación media: <strong>{avg_txt}/10</strong></p>
          <p style="margin: 5px 0;">📈 Completitud: <strong>{completion_pct}%</strong></p>
        </div>
        {next_block}
        <p>
          <a href="{_app_url()}/my-articles"
             style="display: inline-block; background-color: #10B981; color: white; padding: 12px 24px;
                    text-decoration: none; border-radius: 6px; margin-top: 20px;">
            Ver Mis Artículos
          </a>
        </p>
      """))
    logger.info("prionread: recordatorio enviado a %s", user.get("email"))


def send_custom_email(user: dict, message: str) -> None:
    body = _e(message).replace("\n", "<br>")
    _send(user.get("email"), "📬 Mensaje del Administrador – PrionRead", _base(f"""
        <h1 style="color: #4F46E5;">Mensaje del Administrador</h1>
        <p>Hola {_e(_first_name(user.get("name")))},</p>
        <div style="background-color: #f3f4f6; padding: 20px; border-radius: 8px; margin: 20px 0;">
          {body}
        </div>
        <p>
          <a href="{_app_url()}/dashboard"
             style="display: inline-block; background-color: #4F46E5; color: white; padding: 12px 24px;
                    text-decoration: none; border-radius: 6px; margin-top: 20px;">
            Ir a PrionRead
          </a>
        </p>
      """))
    logger.info("prionread: email personalizado enviado a %s", user.get("email"))


# ── PrionBonus ──────────────────────────────────────────────────────────────

def _bonus_intro_time(bonus_minutes: Any) -> str:
    m = _int(bonus_minutes)
    hours, mins = m // 60, m % 60
    if hours > 0:
        # Same string the Node template produced (it leaves two spaces).
        return (f"{hours}h " + (f" {mins}min" if mins > 0 else "")).strip()
    return f"{mins} minutos"


def build_bonus_intro_html(user: dict, bonus_minutes: int = 200) -> str:
    first = _e(_first_name(user.get("name")))
    time_str = _bonus_intro_time(bonus_minutes)
    return f"""
      <div style="font-family:Arial,sans-serif;max-width:600px;margin:0 auto;color:#111827;">

        <!-- Header -->
        <div style="background:linear-gradient(135deg,#0F3460 0%,#16213E 100%);padding:40px 24px;text-align:center;border-radius:12px 12px 0 0;">
          <div style="font-size:52px;margin-bottom:10px;">⚡</div>
          <h1 style="color:#ffffff;margin:0;font-size:30px;font-weight:900;letter-spacing:-0.5px;">PrionBonus</h1>
          <p style="color:rgba(255,255,255,0.75);margin:8px 0 0;font-size:13px;letter-spacing:2px;text-transform:uppercase;">
            Tu tiempo · Tu esfuerzo · Tu recompensa
          </p>
        </div>

        <!-- Gift badge -->
        <div style="background:#fffbeb;padding:32px 28px;text-align:center;border-left:1px solid #fde68a;border-right:1px solid #fde68a;border-top:none;">
          <p style="color:#374151;font-size:17px;margin:0 0 6px;font-weight:600;">
            ¡Hola <span style="color:#0F3460;">{first}</span>! 🎉
          </p>
          <p style="color:#6b7280;font-size:14px;margin:0 0 24px;line-height:1.6;">
            Como parte del PrionLab, ahora formas parte del sistema <strong>PrionBonus</strong>.<br>
            Jokin te regala un bono de bienvenida por registrarte en PrionRead:
          </p>

          <div style="background:#0F3460;border-radius:20px;padding:28px 40px;display:inline-block;margin:0 auto;">
            <p style="color:rgba(255,255,255,0.65);font-size:11px;text-transform:uppercase;letter-spacing:3px;margin:0 0 6px;">Bono de bienvenida</p>
            <p style="color:#FBBF24;font-size:60px;font-weight:900;margin:0;line-height:1;letter-spacing:-2px;">+{time_str}</p>
            <p style="color:rgba(255,255,255,0.65);font-size:12px;margin:8px 0 0;">del tiempo de Jokin</p>
          </div>
        </div>

        <!-- Explanation -->
        <div style="background:#ffffff;padding:28px 28px 8px;border-left:1px solid #e5e7eb;border-right:1px solid #e5e7eb;">
          <h2 style="color:#0F3460;font-size:16px;font-weight:700;margin:0 0 16px;">¿Cómo funciona PrionBonus?</h2>

          <div style="display:flex;align-items:flex-start;gap:14px;margin-bottom:14px;">
            <div style="width:36px;height:36px;min-width:36px;background:#EFF6FF;border-radius:50%;display:flex;align-items:center;justify-content:center;font-size:18px;">📄</div>
            <div>
              <p style="margin:0;font-size:14px;font-weight:600;color:#1f2937;">Lees un artículo completo</p>
              <p style="margin:4px 0 0;font-size:13px;color:#6b7280;line-height:1.5;">
                Cuando completes un artículo (resumen + evaluación + valoración), ganas <strong>5 minutos por página</strong> de PDF.
                Un artículo de 10 páginas = 50 minutos del tiempo de Jokin.
              </p>
            </div>
          </div>

          <div style="display:flex;align-items:flex-start;gap:14px;margin-bottom:14px;">
            <div style="width:36px;height:36px;min-width:36px;background:#F0FDF4;border-radius:50%;display:flex;align-items:center;justify-content:center;font-size:18px;">⚡</div>
            <div>
              <p style="margin:0;font-size:14px;font-weight:600;color:#1f2937;">Acumulas tiempo de Jokin</p>
              <p style="margin:4px 0 0;font-size:13px;color:#6b7280;line-height:1.5;">
                Cada minuto ganado es tiempo real que Jokin te debe: reuniones, nuevas ideas para tu tesis,
                revisión de datos, feedback de resultados, …
              </p>
            </div>
          </div>

          <div style="display:flex;align-items:flex-start;gap:14px;margin-bottom:24px;">
            <div style="width:36px;height:36px;min-width:36px;background:#FFF7ED;border-radius:50%;display:flex;align-items:center;justify-content:center;font-size:18px;">⚖️</div>
            <div>
              <p style="margin:0;font-size:14px;font-weight:600;color:#1f2937;">El sistema lleva la cuenta</p>
              <p style="margin:4px 0 0;font-size:13px;color:#6b7280;line-height:1.5;">
                Cuando Jokin te dedica tiempo a tareas relacionadas con tu tesis, lo descuenta de tu saldo.
                El balance neto te muestra si vas 'al día' con la lectura científica.
              </p>
            </div>
          </div>
        </div>

        <!-- Notification note -->
        <div style="background:#f8fafc;padding:16px 28px;border-left:1px solid #e5e7eb;border-right:1px solid #e5e7eb;border-top:1px solid #f3f4f6;">
          <p style="margin:0;font-size:13px;color:#6b7280;line-height:1.6;text-align:center;">
            📬 Cada vez que termines un artículo recibirás un email con los minutos ganados<br>
            y tu saldo actualizado. ¡Empieza a leer y acumula tiempo!
          </p>
        </div>

        <!-- CTA -->
        <div style="background:#ffffff;padding:20px 28px 32px;text-align:center;border-left:1px solid #e5e7eb;border-right:1px solid #e5e7eb;">
          <a href="{_app_url()}/bonus"
             style="display:inline-block;background:#0F3460;color:#fff;padding:14px 40px;
                    text-decoration:none;border-radius:10px;font-weight:700;font-size:15px;letter-spacing:0.3px;">
            Ver mi saldo PrionBonus ⚡
          </a>
        </div>

        <!-- Footer -->
        <div style="background:#f9fafb;padding:16px 24px;border:1px solid #e5e7eb;border-top:none;border-radius:0 0 12px 12px;text-align:center;">
          <p style="color:#9ca3af;font-size:12px;margin:0;">PrionRead · PrionBonus — Sistema de recompensa por lectura científica</p>
        </div>

      </div>
    """


def send_bonus_intro_email(user: dict, bonus_minutes: int = 200) -> None:
    first = _first_name(user.get("name"))
    time_str = _bonus_intro_time(bonus_minutes)
    _send(user.get("email"), f"⚡ ¡{first}, tienes {time_str} de PrionBonus esperándote!",
          build_bonus_intro_html(user, bonus_minutes))
    logger.info("prionread: PrionBonus intro enviado a %s (%s min)", user.get("email"), bonus_minutes)


def send_bonus_earned_email(user: dict, info: Optional[dict] = None, **kwargs) -> None:
    """info: {"minutes", "articleTitle", "totalBalance"} (snake_case also accepted)."""
    info = {**(info or {}), **kwargs}
    minutes = _int(_get(info, "minutes"))
    article_title = _get(info, "articleTitle") or ""
    total_balance = _int(_get(info, "totalBalance"))

    first = _e(_first_name(user.get("name")))
    hours, mins = minutes // 60, minutes % 60
    time_str = f"{hours}h {mins}min" if hours > 0 else f"{mins} minutos"

    bal_abs = abs(total_balance)
    bal_hours, bal_mins = bal_abs // 60, bal_abs % 60
    bal_str = f"{bal_hours}h {bal_mins}min" if bal_hours > 0 else f"{bal_abs} min"
    bal_color = "#10B981" if total_balance >= 0 else "#EF4444"
    bal_sign = "+" if total_balance >= 0 else "−"

    html = f"""
      <div style="font-family:Arial,sans-serif;max-width:600px;margin:0 auto;color:#111827;">

        <!-- Header -->
        <div style="background:#0F3460;padding:36px 24px;text-align:center;border-radius:12px 12px 0 0;">
          <div style="font-size:48px;margin-bottom:8px;">⚡</div>
          <h1 style="color:#ffffff;margin:0;font-size:28px;font-weight:800;letter-spacing:-0.5px;">¡PrionBonus!</h1>
          <p style="color:rgba(255,255,255,0.75);margin:8px 0 0;font-size:14px;letter-spacing:1px;text-transform:uppercase;">
            Tiempo del supervisor desbloqueado
          </p>
        </div>

        <!-- Reward badge -->
        <div style="background:#f0fdf4;padding:32px 24px;text-align:center;border-left:1px solid #e5e7eb;border-right:1px solid #e5e7eb;">
          <p style="color:#374151;font-size:16px;margin:0 0 16px;">
            Hola <strong>{first}</strong>, has ganado tiempo de Jokin por completar:
          </p>
          <div style="background:#fff;border:1px solid #e2e8f0;border-radius:12px;padding:16px 24px;display:inline-block;margin-bottom:20px;max-width:440px;width:100%;">
            <p style="margin:0;color:#0F3460;font-size:14px;font-weight:600;line-height:1.5;">
              📄 {article_title}
            </p>
          </div>

          <div style="background:#0F3460;border-radius:16px;padding:24px 32px;display:inline-block;margin:0 auto;">
            <p style="color:rgba(255,255,255,0.7);font-size:12px;text-transform:uppercase;letter-spacing:2px;margin:0 0 4px;">Has ganado</p>
            <p style="color:#ffffff;font-size:52px;font-weight:900;margin:0;line-height:1;letter-spacing:-1px;">+{time_str}</p>
            <p style="color:rgba(255,255,255,0.7);font-size:12px;margin:6px 0 0;">de tiempo de Jokin</p>
          </div>
        </div>

        <!-- Balance -->
        <div style="background:#ffffff;padding:24px;border-left:1px solid #e5e7eb;border-right:1px solid #e5e7eb;">
          <div style="background:#f8fafc;border:1px solid #e2e8f0;border-radius:10px;padding:16px 20px;display:flex;align-items:center;justify-content:space-between;">
            <span style="color:#6b7280;font-size:14px;">Saldo acumulado total</span>
            <span style="color:{bal_color};font-size:20px;font-weight:800;">{bal_sign}{bal_str}</span>
          </div>
          <p style="color:#6b7280;font-size:13px;text-align:center;margin:16px 0 0;line-height:1.6;">
            Sigue leyendo para acumular más tiempo —<br>
            <strong style="color:#0F3460;">cada artículo vale 5 min por página.</strong>
          </p>
        </div>

        <!-- CTA -->
        <div style="background:#ffffff;padding:16px 24px 32px;text-align:center;border-left:1px solid #e5e7eb;border-right:1px solid #e5e7eb;">
          <a href="{_app_url()}/bonus"
             style="display:inline-block;background:#0F3460;color:#fff;padding:14px 36px;
                    text-decoration:none;border-radius:8px;font-weight:700;font-size:15px;">
            Ver mi saldo ⚡
          </a>
        </div>

        <!-- Footer -->
        <div style="background:#f9fafb;padding:16px 24px;border:1px solid #e5e7eb;border-top:none;border-radius:0 0 12px 12px;text-align:center;">
          <p style="color:#9ca3af;font-size:12px;margin:0;">PrionRead · PrionBonus — Sistema de recompensa por lectura científica</p>
        </div>

      </div>
    """
    _send(user.get("email"), f"⚡ ¡Has ganado {time_str} del tiempo de Jokin!", html)
    logger.info("prionread: PrionBonus enviado a %s (+%s min)", user.get("email"), minutes)


# ── Monthly report ──────────────────────────────────────────────────────────

def _fmt_min(m: Any) -> str:
    m = abs(_int(m))
    h, mins = m // 60, m % 60
    if h > 0 and mins > 0:
        return f"{h}h {mins}min"
    if h > 0:
        return f"{h}h"
    return f"{mins} min"


def _cut55(text: Any) -> str:
    text = str(text or "")
    return text[:55] + "…" if len(text) > 55 else text


def build_monthly_report_html(user: dict, data: dict) -> str:
    month_name = _get(data, "monthName") or ""
    period_year = _get(data, "periodYear") or ""
    articles_this_month = list(_get(data, "articlesThisMonth") or [])
    total_read_cumulative = _get(data, "totalReadCumulative") or 0
    total_assigned = _get(data, "totalAssigned") or 0
    completion_pct = _get(data, "completionPct") or 0
    avg_score_this_month = _get(data, "avgScoreThisMonth")
    minutes_earned = _int(_get(data, "minutesEarnedThisMonth"))
    bonus_credits = list(_get(data, "bonusCreditsThisMonth") or [])
    minutes_consumed = _int(_get(data, "minutesConsumedThisMonth"))
    allocations = list(_get(data, "allocationsThisMonth") or [])
    total_balance = _int(_get(data, "totalBalanceMinutes"))
    pending_articles = list(_get(data, "pendingArticles") or [])

    first = _e(_first_name(user.get("name")))
    balance_sign = "+" if total_balance >= 0 else "−"
    balance_label = "Saldo a tu favor" if total_balance >= 0 else "Deuda pendiente"

    article_rows = []
    for ua in articles_this_month:
        a = _get(ua, "article") or {}
        score = _get(ua, "latestScore")
        milestone = bool(_get(a, "is_milestone"))
        milestone_tag = ('<div style="margin-top:5px;"><span style="background:#FEF3C7;color:#92400E;'
                         'padding:2px 8px;border-radius:3px;font-size:11px;">★ Milestone</span></div>'
                         ) if milestone else ""
        score_badge = (
            '<td style="padding-left:10px;vertical-align:middle;white-space:nowrap;"><span style="'
            'background:#f0fdf4;color:#059669;border:1px solid #bbf7d0;border-radius:20px;padding:4px 10px;'
            f'font-size:12px;font-weight:700;">⭐ {_fixed(score)}/10</span></td>'
        ) if score is not None else "<td></td>"
        year = _get(a, "year")
        article_rows.append(f"""
        <tr>
          <td colspan="2" style="padding:0 0 10px;">
            <div style="border-left:3px solid {'#FBBF24' if milestone else '#4F46E5'};padding:10px 14px;background:#f9fafb;border-radius:0 8px 8px 0;">
              <table style="width:100%;border-collapse:collapse;"><tr>
                <td style="vertical-align:top;">
                  <p style="margin:0 0 3px;font-size:13px;font-weight:700;color:#111827;">{_get(a, "title") or ""}</p>
                  <p style="margin:0;font-size:11px;color:#6b7280;">{_e(_authors2(_get(a, "authors"), True))}{f' · {year}' if year else ''}</p>
                  {milestone_tag}
                </td>
                {score_badge}
              </tr></table>
            </div>
          </td>
        </tr>""")
    article_rows_html = "".join(article_rows)

    credit_rows = []
    for bc in bonus_credits:
        title = _get(_get(bc, "article") or {}, "title") or "Artículo"
        credit_rows.append(f"""
        <tr>
          <td style="padding:6px 0;font-size:13px;color:#374151;border-bottom:1px solid #f1f5f9;">📄 {_cut55(title)}</td>
          <td style="padding:6px 0;font-size:13px;font-weight:700;color:#FBBF24;text-align:right;border-bottom:1px solid #f1f5f9;white-space:nowrap;">+{_fmt_min(_get(bc, "minutes_earned"))}</td>
        </tr>""")
    credit_rows_html = "".join(credit_rows)

    allocation_rows_html = "".join(f"""
      <tr>
        <td style="padding:6px 0;font-size:13px;color:#374151;border-bottom:1px solid #f1f5f9;">🕐 {_e(_cut55(_get(al, "description")))}</td>
        <td style="padding:6px 0;font-size:13px;font-weight:700;color:#DC2626;text-align:right;border-bottom:1px solid #f1f5f9;white-space:nowrap;">−{_fmt_min(_get(al, "minutes"))}</td>
      </tr>""" for al in allocations)

    pending_rows = []
    for i, a in enumerate(pending_articles[:3]):
        milestone = bool(_get(a, "is_milestone"))
        year = _get(a, "year")
        tag = ('<span style="background:#FEF3C7;color:#92400E;padding:2px 7px;border-radius:3px;font-size:11px;'
               'display:inline-block;margin-top:4px;">★ Milestone</span>') if milestone else ""
        pending_rows.append(f"""
        <div style="border-left:3px solid {'#FBBF24' if milestone else '#6366F1'};padding:10px 14px;margin-bottom:8px;background:#f9fafb;border-radius:0 8px 8px 0;">
          <p style="margin:0 0 2px;font-size:13px;font-weight:700;color:#111827;">{i + 1}. {_get(a, "title") or ""}</p>
          <p style="margin:0;font-size:11px;color:#6b7280;">{_e(_authors2(_get(a, "authors"), True))}{f' · {year}' if year else ''}</p>
          {tag}
        </div>""")
    pending_rows_html = "".join(pending_rows)

    no_read_msg = ('<div style="padding:20px;text-align:center;color:#6b7280;font-size:14px;font-style:italic;">'
                   'Ningún artículo completado este mes — ¡aún estás a tiempo!</div>'
                   ) if not articles_this_month else ""

    if minutes_consumed > 0 or allocations:
        if allocations:
            jokin_inner = f"""
          <table style="width:100%;border-collapse:collapse;margin-bottom:14px;">
            {allocation_rows_html}
            <tr>
              <td style="padding:10px 0 0;font-size:13px;font-weight:700;color:#374151;">Total consumido</td>
              <td style="padding:10px 0 0;font-size:15px;font-weight:900;color:#DC2626;text-align:right;">−{_fmt_min(minutes_consumed)}</td>
            </tr>
          </table>"""
        else:
            jokin_inner = ('<p style="font-size:13px;color:#6b7280;margin:0 0 14px;">'
                           'No se ha consumido tiempo de Jokin este mes.</p>')
        jokin_section = f"""
      <div style="background:#fff;padding:24px 24px 8px;border-left:1px solid #e5e7eb;border-right:1px solid #e5e7eb;">
        <h2 style="color:#0F3460;font-size:13px;font-weight:700;margin:0 0 14px;text-transform:uppercase;letter-spacing:1px;">
          ⏱️ Tiempo dedicado por Jokin este mes
        </h2>
        {jokin_inner}
      </div>"""
    else:
        jokin_section = ""

    box = ('<td style="width:50%;padding:6px;"><div style="background:#fff;border:1px solid #e5e7eb;'
           'border-radius:10px;padding:14px;text-align:center;">')
    if avg_score_this_month is not None:
        avg_score_line = (f'{box}<div style="font-size:26px;font-weight:900;color:#7C3AED;">'
                          f'{_fixed(avg_score_this_month)}/10</div><div style="font-size:11px;color:#6b7280;'
                          'margin-top:2px;">Nota media</div></div></td>')
    else:
        shown = f"{completion_pct}%" if _num(total_assigned) > 0 else "—"
        avg_score_line = (f'{box}<div style="font-size:26px;font-weight:900;color:#6366F1;">{shown}</div>'
                          '<div style="font-size:11px;color:#6b7280;margin-top:2px;">Completitud</div></div></td>')

    motivations = [
        "¡Cada artículo que lees es munición intelectual para tu tesis!",
        "La constancia es la clave del éxito científico. ¡Sigue así!",
        "Tu progreso es real y se nota. ¡El conocimiento se acumula!",
        "Cada paper leído te acerca a convertirte en experto. ¡No pares!",
    ]
    motivation_msg = motivations[_dt.date.today().day % len(motivations)]

    articles_table = (f'<table style="width:100%;border-collapse:collapse;">{article_rows_html}</table>'
                      if articles_this_month else "")
    if bonus_credits:
        bonus_block = f"""
            <table style="width:100%;border-collapse:collapse;margin-bottom:16px;">
              {credit_rows_html}
              <tr>
                <td style="padding:10px 0 0;font-size:13px;font-weight:700;color:rgba(255,255,255,0.85);">Total ganado este mes</td>
                <td style="padding:10px 0 0;font-size:16px;font-weight:900;color:#FBBF24;text-align:right;">+{_fmt_min(minutes_earned)}</td>
              </tr>
            </table>"""
    else:
        bonus_block = ('<p style="font-size:13px;color:rgba(255,255,255,0.55);margin:0 0 16px;">'
                       'No se han generado créditos bonus este mes.</p>')
    next_up = f"""
        <!-- Next up -->
        <div style="background:#faf5ff;padding:24px;border-left:1px solid #e9d5ff;border-right:1px solid #e9d5ff;border-top:1px solid #f3e8ff;">
          <h2 style="color:#7C3AED;font-size:13px;font-weight:700;margin:0 0 14px;text-transform:uppercase;letter-spacing:1px;">
            🎯 Próximas lecturas recomendadas
          </h2>
          {pending_rows_html}
        </div>""" if pending_articles else ""
    app_url = _app_url()

    return f"""
      <div style="font-family:Arial,sans-serif;max-width:600px;margin:0 auto;color:#111827;">

        <!-- Header -->
        <div style="background:#0F3460;padding:40px 28px;text-align:center;border-radius:12px 12px 0 0;">
          <p style="color:rgba(255,255,255,0.65);font-size:11px;text-transform:uppercase;letter-spacing:3px;margin:0 0 8px;">Resumen mensual · PrionRead</p>
          <h1 style="color:#ffffff;font-size:34px;font-weight:900;margin:0;letter-spacing:-1px;">{month_name} {period_year}</h1>
          <p style="color:rgba(255,255,255,0.8);font-size:15px;margin:10px 0 0;">Hola <strong>{first}</strong>, aquí está tu progreso del mes</p>
        </div>

        <!-- Stats grid -->
        <div style="background:#f0f4ff;padding:16px;border-left:1px solid #e5e7eb;border-right:1px solid #e5e7eb;">
          <table style="width:100%;border-collapse:collapse;">
            <tr>
              <td style="width:50%;padding:6px;">
                <div style="background:#fff;border:1px solid #e5e7eb;border-radius:10px;padding:14px;text-align:center;">
                  <div style="font-size:30px;font-weight:900;color:#0F3460;">{len(articles_this_month)}</div>
                  <div style="font-size:11px;color:#6b7280;margin-top:2px;">Artículos este mes</div>
                </div>
              </td>
              <td style="width:50%;padding:6px;">
                <div style="background:#fff;border:1px solid #e5e7eb;border-radius:10px;padding:14px;text-align:center;">
                  <div style="font-size:30px;font-weight:900;color:#059669;">{total_read_cumulative}</div>
                  <div style="font-size:11px;color:#6b7280;margin-top:2px;">Total acumulado</div>
                </div>
              </td>
            </tr>
            <tr>
              {avg_score_line}
              <td style="width:50%;padding:6px;">
                <div style="background:#0F3460;border:1px solid #0F3460;border-radius:10px;padding:14px;text-align:center;">
                  <div style="font-size:26px;font-weight:900;color:#FBBF24;">{'+' + _fmt_min(minutes_earned) if minutes_earned > 0 else '0 min'}</div>
                  <div style="font-size:11px;color:rgba(255,255,255,0.7);margin-top:2px;">Bonus ganado</div>
                </div>
              </td>
            </tr>
          </table>
        </div>

        <!-- Articles this month -->
        <div style="background:#fff;padding:24px 24px 4px;border-left:1px solid #e5e7eb;border-right:1px solid #e5e7eb;">
          <h2 style="color:#0F3460;font-size:13px;font-weight:700;margin:0 0 14px;text-transform:uppercase;letter-spacing:1px;">
            📚 Artículos leídos en {month_name}
          </h2>
          {no_read_msg}
          {articles_table}
        </div>

        <!-- PrionBonus section -->
        <div style="background:#16213E;padding:24px;border-left:1px solid #0a1628;border-right:1px solid #0a1628;">
          <h2 style="color:#FBBF24;font-size:13px;font-weight:700;margin:0 0 14px;text-transform:uppercase;letter-spacing:1px;">
            ⚡ PrionBonus — {month_name}
          </h2>
          {bonus_block}
          <!-- Global balance -->
          <div style="background:rgba(255,255,255,0.07);border-radius:10px;padding:14px 18px;">
            <table style="width:100%;border-collapse:collapse;"><tr>
              <td style="font-size:13px;color:rgba(255,255,255,0.7);">{balance_label} (saldo global)</td>
              <td style="font-size:20px;font-weight:900;color:{'#34D399' if total_balance >= 0 else '#F87171'};text-align:right;">{balance_sign}{_fmt_min(total_balance)}</td>
            </tr></table>
          </div>
        </div>

        <!-- Tiempo de Jokin -->
        {jokin_section}

        <!-- Progress bar -->
        <div style="background:#fff;padding:20px 24px;border-left:1px solid #e5e7eb;border-right:1px solid #e5e7eb;">
          <p style="font-size:12px;color:#6b7280;margin:0 0 8px;font-weight:600;text-transform:uppercase;letter-spacing:1px;">Progreso total de tu lista</p>
          <div style="background:#e5e7eb;border-radius:100px;height:12px;overflow:hidden;">
            <div style="background:#4F46E5;height:12px;width:{completion_pct}%;border-radius:100px;"></div>
          </div>
          <table style="width:100%;border-collapse:collapse;margin-top:6px;"><tr>
            <td style="font-size:12px;color:#4F46E5;font-weight:700;">{completion_pct}% completado</td>
            <td style="font-size:12px;color:#6b7280;text-align:right;">{total_read_cumulative} de {total_assigned} artículos</td>
          </tr></table>
        </div>

        {next_up}

        <!-- Motivational message -->
        <div style="background:#fff;padding:24px;border-left:1px solid #e5e7eb;border-right:1px solid #e5e7eb;border-top:1px solid #f1f5f9;">
          <div style="background:#f0fdf4;border-left:4px solid #10B981;padding:16px 18px;border-radius:0 8px 8px 0;">
            <p style="margin:0;font-size:14px;color:#065f46;line-height:1.7;">
              💬 <em>{motivation_msg}</em><br>
              <span style="font-size:12px;color:#6b7280;margin-top:6px;display:block;">
                Recuerda: 2–3 artículos por semana es el ritmo ideal. Cada artículo completado son <strong>5 min por página</strong> de tiempo de Jokin a tu disposición.
              </span>
            </p>
          </div>
        </div>

        <!-- CTA buttons -->
        <div style="background:#fff;padding:16px 24px 32px;text-align:center;border-left:1px solid #e5e7eb;border-right:1px solid #e5e7eb;">
          <a href="{app_url}/my-articles"
             style="display:inline-block;background:#4F46E5;color:#fff;padding:13px 28px;text-decoration:none;border-radius:8px;font-weight:700;font-size:14px;margin:4px 6px;">
            Ver mis artículos →
          </a>
          <a href="{app_url}/bonus"
             style="display:inline-block;background:#0F3460;color:#fff;padding:13px 28px;text-decoration:none;border-radius:8px;font-weight:700;font-size:14px;margin:4px 6px;">
            Ver PrionBonus ⚡
          </a>
        </div>

        <!-- Footer -->
        <div style="background:#f9fafb;padding:16px 24px;border:1px solid #e5e7eb;border-top:none;border-radius:0 0 12px 12px;text-align:center;">
          <p style="color:#9ca3af;font-size:12px;margin:0;">PrionRead · Resumen mensual automático — {month_name} {period_year}</p>
        </div>

      </div>
    """


def send_monthly_report_email(user: dict, data: dict, admin_emails: Optional[list] = None) -> None:
    admin_emails = [e for e in (admin_emails or []) if e]
    html = build_monthly_report_html(user, data)
    subject = f"📊 Tu resumen mensual PrionRead — {_get(data, 'monthName')} {_get(data, 'periodYear')}"
    _send(user.get("email"), subject, html, cc=admin_emails)
    logger.info("prionread: resumen mensual enviado a %s (CC: %s)", user.get("email"),
                ", ".join(admin_emails) or "—")


# ── Threshold alert to an admin ─────────────────────────────────────────────

def send_threshold_alert_email(admin: dict, student: dict, rule: dict, stats: dict) -> None:
    total = _int(_get(stats, "total"))
    pending = _int(_get(stats, "pending"))
    read_count = total - pending
    completed_pct = math.floor((read_count / total) * 100 + 0.5) if total > 0 else 0
    pending_pct = math.floor((pending / total) * 100 + 0.5) if total > 0 else 0
    plural = "s" if pending != 1 else ""
    threshold = _get(rule, "threshold")
    student_name = _get(student, "name") or ""

    if _get(rule, "type") == "articles_remaining":
        condition = (f"le quedan solo <strong>{pending}</strong> artículo{plural} pendientes "
                     f"(umbral configurado: ≤ {threshold})")
        subject = f"🔔 PrionRead — {student_name} le quedan solo {pending} artículo{plural} pendientes"
    else:
        condition = (f"le queda por leer el <strong>{pending_pct}%</strong> de sus artículos asignados "
                     f"(umbral configurado: ≤ {threshold}%)")
        subject = f"🔔 PrionRead — {student_name} ha completado el {completed_pct}% de su lista de lectura"

    label = _get(rule, "label")
    label_html = (f'<p style="color:#6b7280;font-size:13px;font-style:italic;margin-bottom:16px;">'
                  f'📌 Regla activa: <em>{_e(label)}</em></p>') if label else ""
    s_email = _e(_get(student, "email"))

    html = _base(f"""
      <div style="background:#4F46E5;padding:28px 24px;text-align:center;border-radius:12px 12px 0 0;">
        <p style="color:rgba(255,255,255,0.8);font-size:12px;margin:0 0 6px;letter-spacing:2px;text-transform:uppercase;">Alerta de Seguimiento</p>
        <h1 style="color:#fff;margin:0;font-size:22px;">🔔 Progreso del Estudiante</h1>
        <p style="color:rgba(255,255,255,0.85);margin:6px 0 0;font-size:14px;">PrionRead · Panel de Administración</p>
      </div>
      <div style="background:#fff;padding:28px 24px;border:1px solid #e5e7eb;border-top:none;">

        <p style="font-size:15px;margin-top:0;">Hola <strong>{_e(_get(admin, "name"))}</strong>,</p>
        <p style="color:#374151;line-height:1.7;font-size:14px;">
          El estudiante <strong>{_e(student_name)}</strong>
          (<a href="mailto:{s_email}" style="color:#4F46E5;">{s_email}</a>)
          {condition}.
        </p>

        <div style="background:#f8fafc;border:1px solid #e2e8f0;border-radius:8px;padding:20px;margin:20px 0;">
          <p style="font-size:12px;font-weight:700;color:#6b7280;text-transform:uppercase;margin:0 0 14px;letter-spacing:1px;">
            Estadísticas actuales
          </p>
          <table style="width:100%;border-collapse:collapse;">
            <tr>
              <td style="padding:8px 0;font-size:14px;color:#374151;border-bottom:1px solid #f1f5f9;">
                📚 Artículos asignados
              </td>
              <td style="padding:8px 0;font-size:15px;font-weight:700;color:#111827;text-align:right;border-bottom:1px solid #f1f5f9;">
                {total}
              </td>
            </tr>
            <tr>
              <td style="padding:8px 0;font-size:14px;color:#374151;border-bottom:1px solid #f1f5f9;">
                ✅ Artículos leídos
              </td>
              <td style="padding:8px 0;font-size:15px;font-weight:700;color:#059669;text-align:right;border-bottom:1px solid #f1f5f9;">
                {read_count}
              </td>
            </tr>
            <tr>
              <td style="padding:8px 0;font-size:14px;color:#374151;">
                ⏳ Artículos pendientes
              </td>
              <td style="padding:8px 0;font-size:15px;font-weight:700;color:#d97706;text-align:right;">
                {pending}
              </td>
            </tr>
          </table>

          <div style="margin-top:18px;">
            <div style="background:#e0e7ff;border-radius:100px;height:10px;overflow:hidden;">
              <div style="background:#4F46E5;height:10px;width:{completed_pct}%;border-radius:100px;transition:width 0.3s;"></div>
            </div>
            <p style="text-align:right;font-size:12px;color:#6b7280;margin:5px 0 0;">
              {completed_pct}% completado · {pending_pct}% pendiente
            </p>
          </div>
        </div>

        {label_html}

        <div style="background:#fffbeb;border:1px solid #fde68a;border-radius:8px;padding:14px 18px;font-size:13px;color:#92400e;line-height:1.6;">
          Esta notificación se enviará <strong>una vez al día</strong> mientras se mantenga la condición.<br>
          Puedes gestionar las reglas de notificación desde el panel de administración de PrionRead.
        </div>

        <div style="text-align:center;margin-top:24px;">
          <a href="{_app_url()}/admin/dashboard"
             style="display:inline-block;background:#4F46E5;color:#fff;padding:12px 28px;text-decoration:none;border-radius:8px;font-size:14px;font-weight:600;">
            Ir al Panel de Administración
          </a>
        </div>
      </div>
    """)
    _send(_get(admin, "email"), subject, html)
    logger.info("prionread: alerta de umbral enviada a %s sobre %s", _get(admin, "email"), student_name)
