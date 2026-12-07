"""Notas de Inicio — shared corkboard of sticky notes, mounted in the
PrionVault sidebar (between the brand block and the Library nav).

Ported from the PrionAAV Atlas blueprint. Multi-board system with
configurable per-note visibility (private / everyone / specific people)
and per-user "seen" tracking.

Any logged-in user (admin or reader) can use every endpoint here; per-row
authorization is enforced in SQL/Python below, not via @admin_required.
"""
import logging

from flask import jsonify, request, session
from sqlalchemy import text as sql_text

from core.decorators import login_required
from database.config import db

from . import home_notes_bp

logger = logging.getLogger(__name__)

_HOME_NOTA_COLORS = {"#FEF08A", "#BFDBFE", "#BBF7D0", "#FBCFE8",
                      "#FDE68A", "#DDD6FE", "#FECACA", "#E2E8F0"}
_VISIBILIDADES = ("privada", "todos", "personalizada")


def _payload():
    return request.get_json(silent=True) or {}


def _uid():
    return session.get("user_id")


def _is_admin():
    return session.get("role") == "admin"


def _require_user():
    uid = _uid()
    if not uid:
        return None, (jsonify({"error": "not_authenticated"}), 401)
    return uid, None


def _fmt_nombre(first_name, last_name):
    return " ".join(filter(None, [first_name, last_name])) or "—"


# Two historical schemas of `users` coexist across deployments (see
# core/auth.py's _lookup_db_user_id docstring): the ORM one
# (username, first_name, last_name, …) and a legacy PrionRead/Sequelize
# one (name, email, role, …) actually live in this app's production DB.
# Introspect once per process and build a name expression that works
# against whichever is actually present, instead of hardcoding
# first_name/last_name (which caused UndefinedColumn in production).
_NAME_COLS_CACHE = None


def _name_cols(s):
    global _NAME_COLS_CACHE
    if _NAME_COLS_CACHE is not None:
        return _NAME_COLS_CACHE
    cols = {r[0] for r in s.execute(sql_text(
        "SELECT column_name FROM information_schema.columns "
        "WHERE table_schema = 'public' AND table_name = 'users'"
    )).all()}
    # Same column priority already proven against this deployment's live
    # schema in tools/prionvault/routes_ingestion.py's _current_user_contact.
    if "full_name" in cols:
        _NAME_COLS_CACHE = ("full_name", None)
    elif "name" in cols:
        _NAME_COLS_CACHE = ("name", None)
    elif "first_name" in cols and "last_name" in cols:
        _NAME_COLS_CACHE = ("first_name", "last_name")
    elif "username" in cols:
        _NAME_COLS_CACHE = ("username", None)
    else:
        _NAME_COLS_CACHE = ("email", None)
    return _NAME_COLS_CACHE


def _name_select(s, alias):
    """('<alias>.col1 AS <alias>_c1', '<alias>.col2 AS <alias>_c2' or NULL)."""
    c1, c2 = _name_cols(s)
    sel1 = f"{alias}.{c1} AS {alias}_c1"
    sel2 = f"{alias}.{c2} AS {alias}_c2" if c2 else f"NULL AS {alias}_c2"
    return f"{sel1}, {sel2}"


def _name_order(alias):
    c1, c2 = _NAME_COLS_CACHE
    return f"{alias}.{c1}" + (f", {alias}.{c2}" if c2 else "")


def _visible_where():
    """SQL condition (+ named params) for notes the current user may SEE."""
    return (
        "(n.autor_id = CAST(:uid AS uuid) OR n.visibilidad = 'todos' OR "
        " (n.visibilidad = 'personalizada' AND EXISTS("
        "    SELECT 1 FROM home_nota_usuario hu "
        "    WHERE hu.id_nota = n.id_nota AND hu.id_usuario = CAST(:uid AS uuid))))"
    )


_DEFAULT_TABLON_CHECKED = False


def _ensure_default_tablon(s):
    """Self-heal: guarantee board id=1 ("Notas") exists before any read/write.
    Belt-and-suspenders alongside the migration's seed insert — if the
    migration hasn't run yet (or ran before this table existed), notes
    would otherwise fail with "Tablón no encontrado" on first use.

    Cached per-process after the first successful check: this used to run
    on every single GET (an extra write+commit round trip on the hot path
    that shows the board), when in steady state it's a no-op every time.
    """
    global _DEFAULT_TABLON_CHECKED
    if _DEFAULT_TABLON_CHECKED:
        return
    s.execute(sql_text(
        "INSERT INTO home_tablon (id_tablon, nombre, autor_id, orden) "
        "VALUES (1, 'Notas', NULL, 0) ON CONFLICT (id_tablon) DO NOTHING"
    ))
    s.commit()
    _DEFAULT_TABLON_CHECKED = True


def _tablones_rows(s, uid, is_admin):
    where = _visible_where()
    au_name = _name_select(s, "au")
    rows = s.execute(sql_text(
        f"""SELECT t.id_tablon, t.nombre, t.autor_id, t.orden,
                   {au_name},
                   (SELECT COUNT(*) FROM home_nota n
                      WHERE n.id_tablon = t.id_tablon AND n.archivada_en IS NULL AND {where}) AS n,
                   (SELECT COUNT(*) FROM home_nota n
                      WHERE n.id_tablon = t.id_tablon AND n.archivada_en IS NOT NULL AND {where}) AS archivadas,
                   (SELECT COUNT(*) FROM home_nota n
                      LEFT JOIN home_nota_visto v
                        ON v.id_nota = n.id_nota AND v.id_usuario = CAST(:uid AS uuid)
                     WHERE n.id_tablon = t.id_tablon AND n.archivada_en IS NULL AND {where}
                       AND (v.fecha_visto IS NULL OR v.fecha_visto < n.fecha_modif)) AS nuevas
              FROM home_tablon t
              LEFT JOIN users au ON au.id = t.autor_id
             ORDER BY t.orden, t.id_tablon"""
    ), {"uid": uid}).mappings().all()
    out = []
    for r in rows:
        out.append({
            "id_tablon": r["id_tablon"], "nombre": r["nombre"], "autor_id": str(r["autor_id"]) if r["autor_id"] else None,
            "autor_nombre": _fmt_nombre(r["au_c1"], r["au_c2"]) if r["autor_id"] else None,
            "es_mio": str(r["autor_id"]) == str(uid) if r["autor_id"] else False,
            "puede_gestionar": (str(r["autor_id"]) == str(uid) if r["autor_id"] else False) or is_admin,
            "n": r["n"], "nuevas": r["nuevas"], "archivadas": r["archivadas"],
        })
    return out


def _notas_rows(s, uid, is_admin, id_tablon=None, archivadas=False, id_nota=None):
    """Notes the user may see. `archivadas=False` → the ones on the board;
    True → the archived ones; None → both (used to return one note by id)."""
    where = _visible_where()
    params = {"uid": uid}
    extra = ""
    if archivadas is not None:
        extra += " AND n.archivada_en IS " + ("NOT NULL" if archivadas else "NULL")
    if id_nota is not None:
        extra += " AND n.id_nota = :solo_id"
        params["solo_id"] = id_nota
    if id_tablon is not None:
        extra += " AND n.id_tablon = :id_tablon"
        params["id_tablon"] = id_tablon
    au_name = _name_select(s, "au")
    ed_name = _name_select(s, "ed")
    ar_name = _name_select(s, "ar")
    rows = s.execute(sql_text(
        f"""SELECT n.*,
                   {au_name}, {ed_name}, {ar_name},
                   v.fecha_visto AS mi_visto
              FROM home_nota n
              JOIN users au ON au.id = n.autor_id
              LEFT JOIN users ed ON ed.id = n.editado_por
              LEFT JOIN users ar ON ar.id = n.archivada_por
              LEFT JOIN home_nota_visto v
                ON v.id_nota = n.id_nota AND v.id_usuario = CAST(:uid AS uuid)
             WHERE {where}{extra}
             ORDER BY n.fecha_creacion"""
    ), params).mappings().all()

    ids = [r["id_nota"] for r in rows]
    viewers_by_note = {}
    if ids:
        u_name = _name_select(s, "u")
        vrows = s.execute(sql_text(
            f"""SELECT hu.id_nota, u.id, {u_name}
                 FROM home_nota_usuario hu JOIN users u ON u.id = hu.id_usuario
                WHERE hu.id_nota = ANY(:ids)
                ORDER BY {_name_order('u')}"""
        ), {"ids": ids}).mappings().all()
        for r in vrows:
            viewers_by_note.setdefault(r["id_nota"], []).append(
                {"id_usuario": str(r["id"]), "nombre": _fmt_nombre(r["u_c1"], r["u_c2"])})

    out = []
    for r in rows:
        es_mia = str(r["autor_id"]) == str(uid)
        out.append({
            "id_nota": r["id_nota"], "id_tablon": r["id_tablon"],
            "contenido": r["contenido"], "color": r["color"],
            "pos_x": r["pos_x"], "pos_y": r["pos_y"],
            "ancho": r["ancho"], "alto": r["alto"],
            "visibilidad": r["visibilidad"], "autor_id": str(r["autor_id"]),
            "autor_nombre": _fmt_nombre(r["au_c1"], r["au_c2"]),
            "editor_nombre": _fmt_nombre(r["ed_c1"], r["ed_c2"]) if r["editado_por"] else None,
            "fecha_creacion": r["fecha_creacion"].isoformat() if r["fecha_creacion"] else None,
            "fecha_modif": r["fecha_modif"].isoformat() if r["fecha_modif"] else None,
            "es_mia": es_mia, "puede_gestionar": es_mia or is_admin,
            "nuevo": (r["mi_visto"] is None) or (r["mi_visto"] < r["fecha_modif"]),
            "destinatarios": viewers_by_note.get(r["id_nota"], []),
            "archivada_en": r["archivada_en"].isoformat() if r["archivada_en"] else None,
            "archivada_por_nombre": _fmt_nombre(r["ar_c1"], r["ar_c2"]) if r["archivada_por"] else None,
            "enviada_en": r["enviada_en"].isoformat() if r["enviada_en"] else None,
            "enviada_n": r["enviada_n"] or 0,
        })
    return out


# ── Tablones ─────────────────────────────────────────────────────────────

@home_notes_bp.route("/home-tablones", methods=["GET"])
@login_required
def home_tablones_get():
    uid, err = _require_user()
    if err:
        return err
    s = db.Session()
    try:
        _ensure_default_tablon(s)
        return jsonify({"tablones": _tablones_rows(s, uid, _is_admin())})
    except Exception:
        s.rollback()
        logger.exception("home_tablones_get failed")
        return jsonify({"error": "internal"}), 500
    finally:
        s.close()


@home_notes_bp.route("/home-tablones", methods=["POST"])
@login_required
def home_tablones_create():
    uid, err = _require_user()
    if err:
        return err
    nombre = (_payload().get("nombre") or "").strip()[:60]
    if not nombre:
        return jsonify({"error": "El nombre es obligatorio"}), 400
    s = db.Session()
    try:
        orden = s.execute(sql_text(
            "SELECT COALESCE(MAX(orden), -1) + 1 AS o FROM home_tablon")).mappings().first()["o"]
        id_tablon = s.execute(sql_text(
            "INSERT INTO home_tablon (nombre, autor_id, orden) "
            "VALUES (:nombre, CAST(:uid AS uuid), :orden) RETURNING id_tablon"
        ), {"nombre": nombre, "uid": uid, "orden": orden}).scalar()
        s.commit()
        tablon = next((t for t in _tablones_rows(s, uid, _is_admin()) if t["id_tablon"] == id_tablon), None)
        return jsonify({"tablon": tablon}), 201
    except Exception:
        s.rollback()
        logger.exception("home_tablones_create failed")
        return jsonify({"error": "internal"}), 500
    finally:
        s.close()


@home_notes_bp.route("/home-tablones/<int:id_tablon>", methods=["PUT"])
@login_required
def home_tablones_update(id_tablon):
    uid, err = _require_user()
    if err:
        return err
    is_admin = _is_admin()
    s = db.Session()
    try:
        row = s.execute(sql_text(
            "SELECT autor_id FROM home_tablon WHERE id_tablon = :id"
        ), {"id": id_tablon}).mappings().first()
        if not row:
            return jsonify({"error": "No encontrado"}), 404
        if str(row["autor_id"]) != str(uid) and not is_admin:
            return jsonify({"error": "Solo quien lo creó (o un Admin) puede renombrarlo"}), 403
        nombre = (_payload().get("nombre") or "").strip()[:60]
        if not nombre:
            return jsonify({"error": "El nombre es obligatorio"}), 400
        s.execute(sql_text(
            "UPDATE home_tablon SET nombre = :nombre WHERE id_tablon = :id"
        ), {"nombre": nombre, "id": id_tablon})
        s.commit()
        tablon = next((t for t in _tablones_rows(s, uid, is_admin) if t["id_tablon"] == id_tablon), None)
        return jsonify({"tablon": tablon})
    except Exception:
        s.rollback()
        logger.exception("home_tablones_update failed")
        return jsonify({"error": "internal"}), 500
    finally:
        s.close()


@home_notes_bp.route("/home-tablones/<int:id_tablon>", methods=["DELETE"])
@login_required
def home_tablones_delete(id_tablon):
    uid, err = _require_user()
    if err:
        return err
    is_admin = _is_admin()
    s = db.Session()
    try:
        row = s.execute(sql_text(
            "SELECT autor_id FROM home_tablon WHERE id_tablon = :id"
        ), {"id": id_tablon}).mappings().first()
        if not row:
            return jsonify({"ok": True})
        if str(row["autor_id"]) != str(uid) and not is_admin:
            return jsonify({"error": "Solo quien lo creó (o un Admin) puede borrarlo"}), 403
        total = s.execute(sql_text("SELECT COUNT(*) AS c FROM home_tablon")).mappings().first()["c"]
        if total <= 1:
            return jsonify({"error": "No puedes borrar el último tablón"}), 400
        s.execute(sql_text("DELETE FROM home_nota WHERE id_tablon = :id"), {"id": id_tablon})
        s.execute(sql_text("DELETE FROM home_tablon WHERE id_tablon = :id"), {"id": id_tablon})
        s.commit()
        return jsonify({"ok": True})
    except Exception:
        s.rollback()
        logger.exception("home_tablones_delete failed")
        return jsonify({"error": "internal"}), 500
    finally:
        s.close()


# ── Notas ────────────────────────────────────────────────────────────────

@home_notes_bp.route("/home-notas", methods=["GET"])
@login_required
def home_notas_get():
    uid, err = _require_user()
    if err:
        return err
    id_tablon = request.args.get("id_tablon", type=int)
    s = db.Session()
    try:
        _ensure_default_tablon(s)
        notas = _notas_rows(s, uid, _is_admin(), id_tablon,
                            archivadas=request.args.get("archivadas") in ("1", "true"))
        return jsonify({"notas": notas, "n": len(notas), "nuevas": sum(1 for n in notas if n["nuevo"])})
    except Exception:
        s.rollback()
        logger.exception("home_notas_get failed")
        return jsonify({"error": "internal"}), 500
    finally:
        s.close()


@home_notes_bp.route("/home-notas", methods=["POST"])
@login_required
def home_notas_create():
    uid, err = _require_user()
    if err:
        return err
    data = _payload()
    contenido = (data.get("contenido") or "").strip()
    color = (data.get("color") or "#FEF08A").strip()
    if color not in _HOME_NOTA_COLORS:
        color = "#FEF08A"
    visibilidad = (data.get("visibilidad") or "privada").strip()
    if visibilidad not in _VISIBILIDADES:
        visibilidad = "privada"
    try:
        pos_x = float(data.get("pos_x")) if data.get("pos_x") is not None else 24.0
        pos_y = float(data.get("pos_y")) if data.get("pos_y") is not None else 24.0
    except (TypeError, ValueError):
        pos_x, pos_y = 24.0, 24.0
    try:
        ancho = max(160.0, float(data.get("ancho"))) if data.get("ancho") is not None else 240.0
        alto = max(140.0, float(data.get("alto"))) if data.get("alto") is not None else 200.0
    except (TypeError, ValueError):
        ancho, alto = 240.0, 200.0
    try:
        id_tablon = int(data.get("id_tablon")) if data.get("id_tablon") is not None else 1
    except (TypeError, ValueError):
        id_tablon = 1

    s = db.Session()
    try:
        _ensure_default_tablon(s)
        if not s.execute(sql_text(
                "SELECT 1 FROM home_tablon WHERE id_tablon = :id"), {"id": id_tablon}).first():
            return jsonify({"error": "Tablón no encontrado"}), 400
        id_nota = s.execute(sql_text(
            """INSERT INTO home_nota (contenido, color, pos_x, pos_y, ancho, alto, visibilidad, autor_id, id_tablon)
               VALUES (:contenido, :color, :pos_x, :pos_y, :ancho, :alto, :visibilidad, CAST(:uid AS uuid), :id_tablon)
               RETURNING id_nota"""
        ), {"contenido": contenido, "color": color, "pos_x": pos_x, "pos_y": pos_y,
            "ancho": ancho, "alto": alto, "visibilidad": visibilidad, "uid": uid,
            "id_tablon": id_tablon}).scalar()
        if visibilidad == "personalizada":
            viewer_ids = {str(v) for v in (data.get("viewer_ids") or []) if str(v).strip()}
            viewer_ids.discard(str(uid))
            for vid in viewer_ids:
                s.execute(sql_text(
                    "INSERT INTO home_nota_usuario (id_nota, id_usuario) VALUES (:id_nota, CAST(:vid AS uuid)) "
                    "ON CONFLICT DO NOTHING"
                ), {"id_nota": id_nota, "vid": vid})
        s.commit()
        row = next((n for n in _notas_rows(s, uid, _is_admin()) if n["id_nota"] == id_nota), None)
        return jsonify({"nota": row}), 201
    except Exception:
        s.rollback()
        logger.exception("home_notas_create failed")
        return jsonify({"error": "internal"}), 500
    finally:
        s.close()


@home_notes_bp.route("/home-notas/<int:id_nota>", methods=["PUT"])
@login_required
def home_notas_update(id_nota):
    uid, err = _require_user()
    if err:
        return err
    is_admin = _is_admin()
    s = db.Session()
    try:
        row = s.execute(sql_text(
            "SELECT * FROM home_nota WHERE id_nota = :id"), {"id": id_nota}).mappings().first()
        if not row:
            return jsonify({"error": "No encontrada"}), 404
        where = _visible_where()
        puede_ver = s.execute(sql_text(
            f"SELECT 1 FROM home_nota n WHERE n.id_nota = :id AND {where}"
        ), {"id": id_nota, "uid": uid}).first()
        if not puede_ver:
            return jsonify({"error": "No tienes acceso a esta nota"}), 403

        es_gestor = (str(row["autor_id"]) == str(uid)) or is_admin
        data = _payload()
        fields, params = [], {"id": id_nota, "uid": uid}

        if "contenido" in data:
            fields.append("contenido = :contenido")
            params["contenido"] = (data.get("contenido") or "").strip()
        if "color" in data:
            c = (data.get("color") or "").strip()
            if c in _HOME_NOTA_COLORS:
                fields.append("color = :color")
                params["color"] = c
        if "pos_x" in data and "pos_y" in data:
            try:
                params["pos_x"] = float(data.get("pos_x"))
                params["pos_y"] = float(data.get("pos_y"))
                fields += ["pos_x = :pos_x", "pos_y = :pos_y"]
            except (TypeError, ValueError):
                pass
        if "ancho" in data and "alto" in data:
            try:
                params["ancho"] = max(160.0, float(data.get("ancho")))
                params["alto"] = max(140.0, float(data.get("alto")))
                fields += ["ancho = :ancho", "alto = :alto"]
            except (TypeError, ValueError):
                pass
        if es_gestor and "visibilidad" in data:
            vis = (data.get("visibilidad") or "").strip()
            if vis in _VISIBILIDADES:
                fields.append("visibilidad = :visibilidad")
                params["visibilidad"] = vis
                s.execute(sql_text(
                    "DELETE FROM home_nota_usuario WHERE id_nota = :id"), {"id": id_nota})
                if vis == "personalizada":
                    viewer_ids = {str(v) for v in (data.get("viewer_ids") or []) if str(v).strip()}
                    viewer_ids.discard(str(row["autor_id"]))
                    for vid in viewer_ids:
                        s.execute(sql_text(
                            "INSERT INTO home_nota_usuario (id_nota, id_usuario) "
                            "VALUES (:id_nota, CAST(:vid AS uuid)) ON CONFLICT DO NOTHING"
                        ), {"id_nota": id_nota, "vid": vid})

        solo_archivo = False
        if es_gestor and "archivada" in data:
            # Archiving is not an edit: it must not flag the note as "changed"
            # for the people who can see it.
            solo_archivo = not fields
            if data.get("archivada"):
                fields += ["archivada_en = COALESCE(archivada_en, NOW())",
                           "archivada_por = COALESCE(archivada_por, CAST(:uid AS uuid))"]
            else:
                fields += ["archivada_en = NULL", "archivada_por = NULL"]

        if not fields:
            return jsonify({"error": "Sin cambios"}), 400

        if not solo_archivo:
            fields += ["editado_por = CAST(:uid AS uuid)", "fecha_modif = NOW()"]
        s.execute(sql_text(
            f"UPDATE home_nota SET {', '.join(fields)} WHERE id_nota = :id"
        ), params)
        s.execute(sql_text(
            "INSERT INTO home_nota_visto (id_nota, id_usuario, fecha_visto) "
            "VALUES (:id, CAST(:uid AS uuid), NOW()) "
            "ON CONFLICT (id_nota, id_usuario) DO UPDATE SET fecha_visto = NOW()"
        ), {"id": id_nota, "uid": uid})
        s.commit()
        out = next(iter(_notas_rows(s, uid, is_admin, archivadas=None, id_nota=id_nota)), None)
        return jsonify({"nota": out})
    except Exception:
        s.rollback()
        logger.exception("home_notas_update failed")
        return jsonify({"error": "internal"}), 500
    finally:
        s.close()


@home_notes_bp.route("/home-notas/<int:id_nota>", methods=["DELETE"])
@login_required
def home_notas_delete(id_nota):
    uid, err = _require_user()
    if err:
        return err
    is_admin = _is_admin()
    s = db.Session()
    try:
        row = s.execute(sql_text(
            "SELECT autor_id FROM home_nota WHERE id_nota = :id"), {"id": id_nota}).mappings().first()
        if not row:
            return jsonify({"ok": True})
        if str(row["autor_id"]) != str(uid) and not is_admin:
            return jsonify({"error": "Solo la autora/el autor (o un Admin) puede borrarla"}), 403
        s.execute(sql_text("DELETE FROM home_nota WHERE id_nota = :id"), {"id": id_nota})
        s.commit()
        return jsonify({"ok": True})
    except Exception:
        s.rollback()
        logger.exception("home_notas_delete failed")
        return jsonify({"error": "internal"}), 500
    finally:
        s.close()


@home_notes_bp.route("/home-notas/marcar-vistas", methods=["POST"])
@login_required
def home_notas_marcar_vistas():
    uid, err = _require_user()
    if err:
        return err
    data = _payload()
    try:
        id_tablon = int(data.get("id_tablon")) if data.get("id_tablon") is not None else None
    except (TypeError, ValueError):
        id_tablon = None
    where = _visible_where()
    params = {"uid": uid}
    extra = ""
    if id_tablon is not None:
        extra = " AND n.id_tablon = :id_tablon"
        params["id_tablon"] = id_tablon
    s = db.Session()
    try:
        ids = [r[0] for r in s.execute(sql_text(
            f"SELECT n.id_nota FROM home_nota n WHERE n.archivada_en IS NULL AND {where}{extra}"), params).all()]
        for id_nota in ids:
            s.execute(sql_text(
                "INSERT INTO home_nota_visto (id_nota, id_usuario, fecha_visto) "
                "VALUES (:id, CAST(:uid AS uuid), NOW()) "
                "ON CONFLICT (id_nota, id_usuario) DO UPDATE SET fecha_visto = NOW()"
            ), {"id": id_nota, "uid": uid})
        s.commit()
        return jsonify({"ok": True, "n": len(ids)})
    except Exception:
        s.rollback()
        logger.exception("home_notas_marcar_vistas failed")
        return jsonify({"error": "internal"}), 500
    finally:
        s.close()


# ── Directorio de usuarios (para el modal de compartir) ────────────────────

@home_notes_bp.route("/home-notas/usuarios", methods=["GET"])
@login_required
def home_notas_usuarios():
    uid, err = _require_user()
    if err:
        return err
    s = db.Session()
    try:
        u_name = _name_select(s, "u")
        rows = s.execute(sql_text(
            f"SELECT u.id, {u_name}, u.role FROM users u ORDER BY {_name_order('u')}"
        )).mappings().all()
        return jsonify({"usuarios": [
            {"id_usuario": str(r["id"]), "nombre": _fmt_nombre(r["u_c1"], r["u_c2"]), "rol": r["role"]}
            for r in rows
        ]})
    except Exception:
        s.rollback()
        logger.exception("home_notas_usuarios failed")
        return jsonify({"error": "internal"}), 500
    finally:
        s.close()


# ── Enviar una nota por correo a quienes pueden verla ───────────────────────

def _nota_destinatarios(s, nota, uid):
    """People who can see the note (per its sharing), minus the sender,
    with an email. `todos` = every active PrionLab account."""
    if nota["visibilidad"] == "todos":
        from core.users import load_users
        people = [{"nombre": (u.get("full_name") or u.get("username") or "").strip(),
                   "email": (u.get("email") or "").strip()}
                  for u in load_users() if (u.get("active") or "true").lower() == "true"]
    elif nota["visibilidad"] == "personalizada":
        u_name = _name_select(s, "u")
        rows = s.execute(sql_text(
            f"""SELECT u.id, u.email, {u_name} FROM users u
                 WHERE u.id IN (SELECT id_usuario FROM home_nota_usuario WHERE id_nota = :id)
                    OR u.id = CAST(:autor AS uuid)"""),
            {"id": nota["id_nota"], "autor": nota["autor_id"]}).mappings().all()
        people = [{"id": str(r["id"]), "nombre": _fmt_nombre(r["u_c1"], r["u_c2"]), "email": (r["email"] or "").strip()}
                  for r in rows]
    else:
        people = []
    me = s.execute(sql_text("SELECT email FROM users WHERE id = CAST(:u AS uuid)"), {"u": uid}).scalar() or ""
    out, seen = [], {me.strip().lower()}
    for p in sorted(people, key=lambda x: (x["nombre"] or x["email"]).lower()):
        e = p["email"].lower()
        if not e or e in seen or e.endswith("@local.invalid") or str(p.get("id")) == str(uid):
            continue
        seen.add(e)
        out.append({"nombre": p["nombre"] or p["email"], "email": p["email"]})
    return out


def _nota_correo(nota, remitente, destinatario, n_dest):
    """(subject, html, text) of the email for one recipient."""
    import html as _h
    try:
        from config import APP_URL
        base = (APP_URL or "").rstrip("/")
    except Exception:
        base = ""
    link = f"{base}/prionvault/?nota={nota['id_tablon']}-{nota['id_nota']}"
    contenido = (nota["contenido"] or "").strip() or "(nota vacía)"
    primera = contenido.splitlines()[0][:70]
    subject = f"Nota de {remitente} en PrionVault: {primera}" + ("…" if len(contenido) > len(primera) else "")
    audiencia = ("Para todos" if nota["visibilidad"] == "todos"
                 else "Para ti" if n_dest <= 1 else f"Para ti y {n_dest - 1} más")
    hola = f"Hola{', ' + destinatario if destinatario else ''}:"
    intro = (f"{remitente} te ha enviado una nota desde el tablón de notas de PrionVault. "
             "Puedes contestar editándola en el tablón, o respondiendo a este correo.")
    color = nota["color"] or "#FEF08A"
    html = f"""<!DOCTYPE html><html lang="es"><body style="margin:0;background:#f3f4f6;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,sans-serif;">
<div style="max-width:560px;margin:32px auto;background:#fff;border-radius:12px;overflow:hidden;box-shadow:0 1px 3px rgba(0,0,0,.08);">
  <div style="background:#0F3460;padding:16px 22px;color:#fff;font-weight:800;font-size:17px;">📝 PrionVault · Una nota de {_h.escape(remitente)}</div>
  <div style="padding:20px 22px;">
    <p style="margin:0 0 10px;font-size:14px;color:#111827;">{_h.escape(hola)}</p>
    <p style="margin:0 0 16px;font-size:13.5px;line-height:1.55;color:#374151;">{_h.escape(intro)}</p>
    <div style="background:{_h.escape(color)};border-radius:4px 4px 10px 10px;padding:14px 16px;box-shadow:0 4px 10px rgba(0,0,0,.14);">
      <div style="font-size:11px;font-weight:800;text-transform:uppercase;letter-spacing:.03em;color:rgba(0,0,0,.55);margin-bottom:8px;">{_h.escape(nota['autor_nombre'] or '')} · {_h.escape(audiencia)}</div>
      <div style="font-size:14.5px;line-height:1.5;color:rgba(0,0,0,.85);white-space:pre-wrap;">{_h.escape(contenido)}</div>
    </div>
    <p style="margin:18px 0 0;"><a href="{_h.escape(link)}" style="display:inline-block;background:#0F3460;color:#fff;padding:9px 18px;border-radius:8px;text-decoration:none;font-weight:600;font-size:13.5px;">Abrir la nota en el tablón →</a></p>
  </div>
</div></body></html>"""
    text = f"{hola}\n\n{intro}\n\n--- {nota['autor_nombre'] or ''} · {audiencia} ---\n{contenido}\n\n{link}\n"
    return subject, html, text


@home_notes_bp.route("/home-notas/<int:id_nota>/email", methods=["GET", "POST"])
@login_required
def home_notas_email(id_nota):
    """GET: who would get it and how it would look. POST: sends it to each
    recipient separately; replies go to the sender."""
    uid, err = _require_user()
    if err:
        return err
    is_admin = _is_admin()
    s = db.Session()
    try:
        nota = next(iter(_notas_rows(s, uid, is_admin, archivadas=None, id_nota=id_nota)), None)
        if not nota:
            return jsonify({"error": "No encontrada"}), 404
        if not nota["puede_gestionar"]:
            return jsonify({"error": "Solo quien creó la nota puede enviarla"}), 403
        yo = s.execute(sql_text(
            f"SELECT u.email, {_name_select(s, 'u')} FROM users u WHERE u.id = CAST(:u AS uuid)"),
            {"u": uid}).mappings().first()
        remitente = _fmt_nombre(yo["u_c1"], yo["u_c2"]) if yo else "PrionVault"
        dest = _nota_destinatarios(s, nota, uid)
        import config
        smtp_ok = bool(config.smtp_configured())
        if request.method == "GET":
            subject, html, _t = _nota_correo(nota, remitente, dest[0]["nombre"] if dest else "", len(dest))
            return jsonify({"smtp": smtp_ok, "subject": subject, "html": html, "destinatarios": dest})
        if not smtp_ok:
            return jsonify({"error": "El envío de correo no está configurado en el servidor."}), 503
        if not dest:
            return jsonify({"error": "La nota no tiene destinatarios con correo."}), 400
        from core.smtp_client import send_email
        enviados, fallidos = 0, []
        for p in dest:
            subject, html, text = _nota_correo(nota, remitente, p["nombre"], len(dest))
            if send_email(p["email"], subject, text, html=html, reply_to=(yo["email"] if yo else None)):
                enviados += 1
            else:
                fallidos.append({"nombre": p["nombre"], "email": p["email"]})
        if enviados:
            s.execute(sql_text("UPDATE home_nota SET enviada_en = NOW(), enviada_n = :n WHERE id_nota = :id"),
                      {"n": enviados, "id": id_nota})
            s.commit()
        nota = next(iter(_notas_rows(s, uid, is_admin, archivadas=None, id_nota=id_nota)), None)
        return jsonify({"enviados": enviados, "fallidos": fallidos, "nota": nota})
    except Exception:
        s.rollback()
        logger.exception("home_notas_email failed")
        return jsonify({"error": "internal"}), 500
    finally:
        s.close()
