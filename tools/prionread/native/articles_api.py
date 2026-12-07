"""/prionread/api/articles/* — replaces prionread/backend/routes/articles.js +
controllers/articleController.js (the ratings and jc sub-routes live in
their own modules).

`articles` is SHARED with PrionVault, which owns many more columns: every
statement here names its columns explicitly and touches only the ones the
Sequelize Article model had.

External services reuse the Flask app's own helpers (core.dropbox_client,
prionvault's metadata_resolver / llm_pool). They are reached through the
small module-level functions below (dbx_*, fetch_by_doi, fetch_by_pmid,
pubmed_meta_for_doi, identify_from_pdf_text, search_pmid_by_title,
http_get) so tests — and the sibling modules — can patch one place.
"""
from __future__ import annotations

import datetime as _dt
import io
import json
import logging
import math
import os
import re
from contextlib import contextmanager
from functools import wraps
from typing import Any, Optional

from flask import Response, jsonify, request, stream_with_context
from sqlalchemy import text as sql_text
from sqlalchemy.exc import IntegrityError

from .. import prionread_bp
from .core import ARTICLE_COLS, db_session, is_uuid, jerr, new_id, pr_admin, pr_auth, row_json

logger = logging.getLogger(__name__)

ROOT_FOLDER = "/PrionLab tools/PrionVault"
DUPLICATES_FOLDER = f"{ROOT_FOLDER}/_Duplicados"
MAX_SIZE_MB = 100
DEFAULT_LIMIT = 20000
MAX_LIMIT = 20000
ALLOWED_SORT = ("year", "title", "priority", "created_at", "updated_at")
LLM_PROVIDERS = ["anthropic", "openai", "gemini"]

_HTTP_STATUS = {"INVALID_INPUT": 400, "INVALID_FILE_TYPE": 415, "NOT_FOUND": 404,
                "RATE_LIMITED": 429, "UPSTREAM_ERROR": 503, "PARSE_ERROR": 502}

_AVG_RATING = ("(SELECT ROUND(AVG(rating)::numeric, 2) FROM article_ratings "
               "WHERE article_id = a.id)::text AS avg_rating")
_RATING_COUNT = "(SELECT COUNT(*) FROM article_ratings WHERE article_id = a.id)::text AS rating_count"
_A_COLS = ", ".join("a." + c.strip() for c in ARTICLE_COLS.split(","))


class ServiceError(Exception):
    """An external-service failure carrying the Node error `code`."""

    def __init__(self, message: str, code: Optional[str] = None):
        super().__init__(message)
        self.code = code


def service_error(exc: Exception):
    return jerr(str(exc), _HTTP_STATUS.get(getattr(exc, "code", None), 500))


def guard(message: str = "Internal server error"):
    """The controller's outer try/catch: anything unexpected → 500 JSON."""
    def deco(f):
        @wraps(f)
        def wrapper(*a, **kw):
            try:
                return f(*a, **kw)
            except Exception:
                logger.exception("[prionread:%s]", f.__name__)
                return jerr(message, 500)
        return wrapper
    return deco


@contextmanager
def tx():
    """One short transaction. Never nest: db.Session is thread-scoped."""
    s = db_session()
    try:
        yield s
        s.commit()
    except Exception:
        s.rollback()
        raise
    finally:
        s.close()


def article_json(row) -> Optional[dict]:
    """An Article the way Sequelize's toJSON() gave it. The timestamps are
    emitted under both spellings (column name and Sequelize attribute)."""
    d = row_json(row)
    if d is not None and "created_at" in d:
        d["createdAt"] = d["created_at"]
        d["updatedAt"] = d.get("updated_at")
    return d


def get_article(article_id: Any, cols: str = ARTICLE_COLS):
    if not is_uuid(article_id):
        return None
    with tx() as s:
        return s.execute(sql_text(f"SELECT {cols} FROM articles WHERE id = CAST(:id AS uuid)"),
                         {"id": str(article_id)}).mappings().first()


def round2(x: float) -> float:
    """JS Math.round(x * 100) / 100."""
    return math.floor(x * 100 + 0.5) / 100


# ── Dropbox (same folder layout as services/dropbox.js) ─────────────────────

def _sanitize(value: Any) -> str:
    return re.sub(r"[^a-zA-Z0-9._-]", "_", str(value))


def dropbox_path(article) -> str:
    """/PrionLab tools/PrionVault/<year>/<doi|PMID_pmid|uuid>.pdf"""
    year = article.get("year") or "unknown"
    if article.get("doi"):
        name = _sanitize(article["doi"])
    elif article.get("pubmed_id"):
        name = "PMID_" + _sanitize(article["pubmed_id"])
    else:
        name = _sanitize(article.get("id"))
    return f"{ROOT_FOLDER}/{year}/{name}.pdf"


def _dbx():
    from core.dropbox_client import get_client
    client = get_client()
    if client is None:
        raise ServiceError("Dropbox error: not configured", "UPSTREAM_ERROR")
    return client


def _is_api_error(exc: Exception) -> bool:
    """Dropbox endpoint errors (HTTP 409 — what Node tested with err.status)."""
    try:
        from dropbox.exceptions import ApiError
        return isinstance(exc, ApiError)
    except Exception:
        return False


def _wrap_dbx(exc: Exception, context: str) -> ServiceError:
    if isinstance(exc, ServiceError):
        return exc
    if _is_api_error(exc) or "not_found" in str(exc):
        return ServiceError("File not found in Dropbox", "NOT_FOUND")
    try:
        from dropbox.exceptions import RateLimitError
        if isinstance(exc, RateLimitError):
            return ServiceError("Dropbox rate limit reached", "RATE_LIMITED")
    except Exception:
        pass
    logger.warning("[dropbox:%s] %s", context, exc)
    return ServiceError(f"Dropbox error: {exc or 'unknown'}", "UPSTREAM_ERROR")


def dbx_upload(content: bytes, article) -> str:
    if not isinstance(content, (bytes, bytearray)) or not content:
        raise ServiceError("File buffer is empty or invalid", "INVALID_INPUT")
    path = dropbox_path(article)
    try:
        import dropbox
        _dbx().files_upload(bytes(content), path, mode=dropbox.files.WriteMode.overwrite,
                            autorename=False, mute=True)
        return path
    except Exception as exc:
        raise _wrap_dbx(exc, "uploadPDF")


def dbx_link(path: str) -> str:
    if not path:
        raise ServiceError("dropbox_path is required", "INVALID_INPUT")
    try:
        return _dbx().files_get_temporary_link(path).link
    except Exception as exc:
        raise _wrap_dbx(exc, "generateDownloadLink")


def dbx_exists(path: str) -> bool:
    if not path:
        return False
    try:
        _dbx().files_get_metadata(path)
        return True
    except Exception as exc:
        if _is_api_error(exc) or "not_found" in str(exc):
            return False
        raise _wrap_dbx(exc, "checkFileExists")


def dbx_list(folder: Optional[str] = None) -> list:
    """Every file under `folder` (recursive): name, path (lower-case), size, modified."""
    try:
        import dropbox
        client = _dbx()
        res = client.files_list_folder(folder or ROOT_FOLDER, recursive=True)
        entries = list(res.entries)
        while res.has_more:
            res = client.files_list_folder_continue(res.cursor)
            entries.extend(res.entries)
        out = []
        for e in entries:
            if not isinstance(e, dropbox.files.FileMetadata):
                continue
            mod = e.server_modified
            out.append({"name": e.name, "path": e.path_lower, "size": e.size,
                        "modified": mod.strftime("%Y-%m-%dT%H:%M:%SZ") if mod else None})
        return out
    except Exception as exc:
        if _is_api_error(exc):
            return []
        raise _wrap_dbx(exc, "listFiles")


def dbx_delete(path: str) -> None:
    if not path:
        raise ServiceError("dropbox_path is required", "INVALID_INPUT")
    try:
        _dbx().files_delete_v2(path)
    except Exception as exc:
        if _is_api_error(exc):
            return
        raise _wrap_dbx(exc, "deletePDF")


def dbx_move_to_duplicates(path: str) -> Optional[str]:
    if not path:
        return None
    filename = path.split("/")[-1]
    stamp = _dt.datetime.utcnow().strftime("%Y-%m-%dT%H-%M-%S")
    target = f"{DUPLICATES_FOLDER}/{stamp}_{filename}"
    try:
        res = _dbx().files_move_v2(path, target, autorename=True, allow_ownership_transfer=False)
        return getattr(getattr(res, "metadata", None), "path_display", None) or target
    except Exception as exc:
        raise _wrap_dbx(exc, "moveToDuplicatesFolder")


def http_get(url: str, **kw):
    import requests
    return requests.get(url, **kw)


# ── PDF ─────────────────────────────────────────────────────────────────────

def pdf_page_count(content: bytes) -> Optional[int]:
    """Pages of a PDF, or None on any error (never blocks an upload)."""
    try:
        import pdfplumber
        with pdfplumber.open(io.BytesIO(content)) as pdf:
            n = len(pdf.pages)
        return n if n > 0 else None
    except Exception:
        return None


def pdf_text(content: bytes, max_pages: int = 3) -> str:
    """Text of the first pages (raises if the PDF cannot be read)."""
    import pdfplumber
    chunks = []
    with pdfplumber.open(io.BytesIO(content)) as pdf:
        for page in pdf.pages[:max_pages]:
            try:
                txt = page.extract_text(x_tolerance=2, y_tolerance=2)
            except Exception:
                txt = None
            if txt:
                chunks.append(txt)
    return "\n".join(chunks).replace("\x00", "")


def _uploaded_pdf():
    """multer's upload.single('pdf') + handleUploadError → (bytes | None, error | None)."""
    if any(k != "pdf" for k in request.files.keys()) or len(request.files.getlist("pdf")) > 1:
        return None, jerr("Upload error: Unexpected field", 400)
    f = request.files.get("pdf")
    if f is None:
        return None, None
    if (f.mimetype or "") != "application/pdf":
        return None, jerr("Only PDF files are allowed", 415)
    data = f.read()
    if len(data) > MAX_SIZE_MB * 1024 * 1024:
        return None, jerr(f"File exceeds maximum size of {MAX_SIZE_MB} MB", 413)
    return data, None


# ── CrossRef / PubMed (Node's metadata shape on top of metadata_resolver) ───

def _strip_tags(v: Optional[str]) -> Optional[str]:
    return re.sub(r"<[^>]+>", "", v).strip() if isinstance(v, str) else v


def _normalize(raw: dict) -> dict:
    title = (raw.get("title") or "").strip()
    if not title:
        raise ServiceError("Article title is missing from metadata")
    year = None
    if raw.get("year"):
        try:
            year = int(raw["year"])
        except (TypeError, ValueError):
            raise ServiceError(f"Invalid year: {raw.get('year')}")
        if year < 1000 or year > 2100:
            raise ServiceError(f"Invalid year: {raw.get('year')}")

    def clean(v):
        return v.strip() if isinstance(v, str) and v.strip() else None
    return {"title": title, "authors": clean(raw.get("authors")), "year": year or None,
            "journal": clean(raw.get("journal")), "abstract": clean(raw.get("abstract")),
            "doi": (clean(raw.get("doi")) or "").lower() or None,
            "pubmed_id": str(raw["pubmed_id"]).strip() if raw.get("pubmed_id") else None}


def _crossref_authors(items) -> str:
    """"Smith J, Doe AB" — the format the Node backend stored."""
    out = []
    for a in items or []:
        if not isinstance(a, dict):
            continue
        family = a.get("family")
        if not family:
            if a.get("name"):
                out.append(a["name"])
            continue
        initials = "".join(p[0] for p in (a.get("given") or "").split() if p)
        out.append(f"{family} {initials}" if initials else family)
    return ", ".join(out)


def _pubmed_shape(m) -> dict:
    return _normalize({"title": m.title, "authors": (m.authors or "").replace("; ", ", "),
                       "year": m.year, "journal": m.journal, "abstract": m.abstract,
                       "doi": m.doi, "pubmed_id": m.pubmed_id})


def fetch_by_doi(doi) -> dict:
    """CrossRef metadata for a DOI (Node: services/crossref.fetchArticleByDOI)."""
    if not doi or not isinstance(doi, str):
        raise ServiceError("DOI must be a non-empty string", "INVALID_INPUT")
    clean = re.sub(r"^https?://(dx\.)?doi\.org/", "", doi.strip(), flags=re.I)
    from tools.prionvault.ingestion import metadata_resolver as mr
    m = mr.crossref_by_doi(clean)
    if m is None:
        raise ServiceError(f"DOI not found: {clean}", "NOT_FOUND")
    raw = m.raw if isinstance(m.raw, dict) else {}
    authors = _crossref_authors(raw.get("author")) or (m.authors or "").replace("; ", ", ")
    return _normalize({"title": _strip_tags(m.title), "authors": authors, "year": m.year,
                       "journal": m.journal, "abstract": _strip_tags(m.abstract),
                       "doi": clean, "pubmed_id": None})


def fetch_by_pmid(pmid) -> dict:
    """PubMed metadata for a PMID (Node: services/pubmed.fetchArticleByPubMedID)."""
    if pmid is None or not str(pmid).strip():
        raise ServiceError("PubMed ID must be a non-empty value", "INVALID_INPUT")
    pid = str(pmid).strip()
    from tools.prionvault.ingestion import metadata_resolver as mr
    m = mr.pubmed_by_pmid(pid)
    if m is None:
        raise ServiceError(f"PubMed ID not found: {pid}", "NOT_FOUND")
    return _pubmed_shape(m)


def pubmed_meta_for_doi(doi) -> Optional[dict]:
    """PubMed's record for a DOI, or None (Node: searchPubMedByDOI + fetch)."""
    if not doi:
        return None
    try:
        from tools.prionvault.ingestion import metadata_resolver as mr
        m = mr.pubmed_by_doi(str(doi))
        return _pubmed_shape(m) if m is not None else None
    except Exception:
        return None


def search_pmid_by_title(title, author=None, year=None) -> Optional[str]:
    from tools.prionvault.ingestion import metadata_resolver as mr
    return mr.pubmed_search_pmid_by_title(title, author=author, year=year)


def resolve_external_metadata(doi, pubmed_id) -> dict:
    if doi:
        meta = fetch_by_doi(doi)
        if not meta.get("abstract"):
            try:
                pm = fetch_by_pmid(pubmed_id) if pubmed_id else pubmed_meta_for_doi(meta.get("doi") or doi)
                if pm:
                    meta["abstract"] = pm.get("abstract")
                    if not meta.get("pubmed_id") and pm.get("pubmed_id"):
                        meta["pubmed_id"] = pm["pubmed_id"]
            except Exception:
                pass                                    # best-effort
        elif pubmed_id and not meta.get("pubmed_id"):
            meta["pubmed_id"] = pubmed_id
        return meta
    meta = fetch_by_pmid(pubmed_id)
    if meta and not meta.get("abstract") and meta.get("doi"):
        try:
            cr = fetch_by_doi(meta["doi"])
            if cr and cr.get("abstract"):
                meta["abstract"] = cr["abstract"]
        except Exception:
            pass
    return meta


# ── LLM (Node: services/openai.identifyArticleFromPdfText) ──────────────────

_IDENTIFY_SYSTEM = ("You extract bibliographic metadata from scientific PDFs.\n"
                    "Reply ONLY with valid JSON, no markdown, no prose.")
_IDENTIFY_USER = '''Below is text extracted from the first pages of a scientific paper.
Identify the article and reply with this exact JSON shape:

{
  "title": "the full article title, single line, no trailing period",
  "first_author_lastname": "Surname only of the first listed author",
  "year": 1234
}

Rules:
- "title" must be the article's own title, not the journal name or running header.
- Strip line breaks and hyphenation that came from PDF layout (e.g. "glyco-\\nforms" -> "glycoforms").
- "first_author_lastname" is just the family name (e.g. "Stack", "García-López"), no initials.
- "year" is the integer publication year (e.g. 2002). Use the article's own year, not "Received" or "Accepted" dates if both are present.
- If a field cannot be determined confidently, set it to null.

PDF text:
"""
%s
"""'''


def identify_from_pdf_text(text: str) -> dict:
    """{title, first_author_lastname, year} read by an LLM from the PDF's first pages."""
    from tools.prionvault.services import llm_pool
    if not any(os.environ.get(llm_pool._ENV_KEYS[p], "").strip() for p in LLM_PROVIDERS):
        raise ServiceError("no LLM API key configured", "NOT_CONFIGURED")
    excerpt = (text or "")[:12000]
    if not excerpt.strip():
        raise ServiceError("PDF text is empty", "INVALID_INPUT")
    try:
        parsed, _info = llm_pool.call_llm_json_with_fallback(
            providers=LLM_PROVIDERS, system=_IDENTIFY_SYSTEM, user=_IDENTIFY_USER % excerpt,
            max_tokens=300)
    except Exception as exc:
        raise ServiceError(f"AI request failed: {str(exc)[:300] or 'unknown error'}", "UPSTREAM_ERROR")

    def s(v):
        return v.strip() if isinstance(v, str) and v.strip() else None
    year = parsed.get("year")
    ok_year = isinstance(year, int) and not isinstance(year, bool) and 1800 < year < 2100
    return {"title": s(parsed.get("title")),
            "first_author_lastname": s(parsed.get("first_author_lastname")),
            "year": year if ok_year else None}


# ── Request parsing (coerceFields / validationErrors) ───────────────────────

NAN = float("nan")


def _is_nan(v) -> bool:
    return isinstance(v, float) and v != v


def _truthy(v) -> bool:
    """JavaScript truthiness."""
    if v is None or v is False or _is_nan(v):
        return False
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        return v != 0
    if isinstance(v, str):
        return v != ""
    return True


def _parse_int(v):
    """parseInt(v, 10): an int, or NAN."""
    if isinstance(v, bool) or v is None:
        return NAN
    if isinstance(v, int):
        return v
    if isinstance(v, float):
        return NAN if (v != v or v in (float("inf"), float("-inf"))) else int(v)
    m = re.match(r"\s*([+-]?\d+)", str(v))
    return int(m.group(1)) if m else NAN


def _jsstr(v) -> str:
    if isinstance(v, bool):
        return "true" if v else "false"
    return v if isinstance(v, str) else str(v)


def _body() -> dict:
    data = request.get_json(silent=True)
    if isinstance(data, dict):
        return dict(data)
    return request.form.to_dict()


def coerce_fields(body: dict) -> dict:
    out = dict(body)
    if "year" in out:
        out["year"] = _parse_int(out["year"])
    if "priority" in out:
        out["priority"] = _parse_int(out["priority"])
    for k in ("is_milestone", "is_flagged"):
        if k in out:
            out[k] = out[k] is True or out[k] == "true"
    if out.get("color_label") in ("", "null"):
        out["color_label"] = None
    if isinstance(out.get("tags"), str):
        try:
            out["tags"] = json.loads(out["tags"])
        except ValueError:
            out["tags"] = [t.strip() for t in out["tags"].split(",") if t.strip()]
    return out


def validation_errors(fields: dict) -> list:
    errors = []
    current_year = _dt.date.today().year
    title, authors, year = fields.get("title"), fields.get("authors"), fields.get("year")
    if not _truthy(title) or not _jsstr(title).strip():
        errors.append("title is required")
    if not _truthy(authors) or not _jsstr(authors).strip():
        errors.append("authors is required")
    if not _truthy(year) and not (year == 0 and not isinstance(year, bool)):
        errors.append("year is required")
    else:
        y = _parse_int(year)
        if _is_nan(y) or y < 1900 or y > current_year:
            errors.append(f"year must be between 1900 and {current_year}")
    if "priority" in fields:
        p = _parse_int(fields["priority"])
        if _is_nan(p) or p < 1 or p > 5:
            errors.append("priority must be between 1 and 5")
    if "tags" in fields and not isinstance(fields["tags"], list):
        errors.append("tags must be an array")
    return errors


# ── PrionVault bridge ───────────────────────────────────────────────────────

def prionvault_map(article_ids: list[str]) -> dict[str, bool]:
    """{article_id: True if the article is in the PrionVault pipeline}.
    Empty when PrionVault's columns are not there (Node: _prionvaultMap)."""
    ids = [str(i) for i in (article_ids or [])]
    if not ids:
        return {}
    try:
        with tx() as s:
            rows = s.execute(sql_text(
                "SELECT id, (pdf_md5 IS NOT NULL OR extraction_status IS NOT NULL) AS in_pv "
                "FROM articles WHERE id = ANY(CAST(:ids AS uuid[]))"), {"ids": ids}).all()
        return {str(r[0]): bool(r[1]) for r in rows}
    except Exception:
        return {}


def _conflict_payload(article) -> dict:
    aid = str(article["id"])
    try:
        with tx() as s:
            pv = s.execute(sql_text(
                "SELECT (pdf_md5 IS NOT NULL) AS has_pdf_md5, "
                "(extraction_status IS NOT NULL AND extraction_status != 'pending') AS has_extraction "
                "FROM articles WHERE id = CAST(:id AS uuid)"), {"id": aid}).mappings().first()
            cnt = s.execute(sql_text("SELECT COUNT(*)::int FROM user_articles "
                                     "WHERE article_id = CAST(:id AS uuid)"), {"id": aid}).scalar()
        return {"existing_article": {"id": aid, "title": article["title"], "doi": article["doi"],
                                     "pubmed_id": article["pubmed_id"]},
                "in_prionvault": bool(pv and (pv["has_pdf_md5"] or pv["has_extraction"])),
                "in_prionread": cnt > 0, "student_count": cnt}
    except Exception:
        return {"existing_article": {"id": aid, "title": article["title"]}}


def _set_columns(article_id: str, values: dict) -> None:
    """UPDATE the given Article-model columns (+ updated_at), nothing else."""
    allowed = ("title", "authors", "year", "journal", "doi", "pubmed_id", "abstract", "tags",
               "is_milestone", "is_flagged", "color_label", "priority", "pdf_pages",
               "dropbox_path", "dropbox_link")
    sets, params = [], {"id": article_id}
    for col in allowed:
        if col not in values:
            continue
        v = values[col]
        if col == "tags":
            sets.append("tags = CAST(:tags AS varchar[])")
            v = None if v is None else [_jsstr(t) for t in v]
        elif col in ("year", "priority", "pdf_pages"):
            sets.append(f"{col} = CAST(:{col} AS integer)")
            v = None if v is None else str(v)
        elif col in ("is_milestone", "is_flagged"):
            sets.append(f"{col} = :{col}")
        else:
            sets.append(f"{col} = :{col}")
            v = None if v is None else _jsstr(v)
        params[col] = v
    if not sets:
        return
    sets.append("updated_at = now()")
    with tx() as s:
        s.execute(sql_text(f"UPDATE articles SET {', '.join(sets)} WHERE id = CAST(:id AS uuid)"), params)


def _find_by(col: str, value: str, exclude_id: Optional[str] = None):
    sql = f"SELECT id, title, doi, pubmed_id, year FROM articles WHERE {col} = :v"
    params = {"v": value}
    if exclude_id:
        sql += " AND id <> CAST(:x AS uuid)"
        params["x"] = exclude_id
    with tx() as s:
        return s.execute(sql_text(sql + " LIMIT 1"), params).mappings().first()


# ── Static routes ───────────────────────────────────────────────────────────

@prionread_bp.route("/api/articles/fetch-metadata", methods=["POST"])
@pr_admin
@guard()
def articles_fetch_metadata():
    data = request.get_json(silent=True) or {}
    doi, pubmed_id = data.get("doi"), data.get("pubmed_id")
    if not _truthy(doi) and not _truthy(pubmed_id):
        return jerr("Provide at least one of: doi, pubmed_id", 400)
    try:
        metadata = resolve_external_metadata(doi, pubmed_id)
    except ServiceError as exc:
        return service_error(exc)
    return jsonify({"metadata": metadata})


_DOI_RE = re.compile(r"\b10\.\d{4,}/(?:[^\s,;>\]()]+|\([^)]*\))+")


@prionread_bp.route("/api/articles/analyze-pdf", methods=["POST"])
@pr_admin
@guard("Error procesando el PDF")
def articles_analyze_pdf():
    content, err = _uploaded_pdf()
    if err:
        return err
    if content is None:
        return jerr("No PDF file provided", 400)
    text = pdf_text(content, 3)
    candidates = []
    for d in _DOI_RE.findall(text):
        d = re.sub(r"[.)]+$", "", d.lower())
        if d not in candidates:
            candidates.append(d)
    if not candidates:
        return jsonify({"error": "No se encontró ningún DOI en el PDF", "candidates": []}), 422
    doi = candidates[0]
    metadata, source = None, "crossref"
    try:
        metadata = fetch_by_doi(doi)
    except Exception:
        try:
            pm = pubmed_meta_for_doi(doi)
            if pm:
                metadata, source = pm, "pubmed"
        except Exception:
            pass
    path = dropbox_path(metadata) if metadata else None
    filename = path.split("/")[-1] if path else re.sub(r'[/\\?%*:|"<>]', "_", doi) + ".pdf"
    return jsonify({"doi": doi, "candidates": candidates, "metadata": metadata, "source": source,
                    "dropbox_path": path, "dropbox_filename": filename})


@prionread_bp.route("/api/articles/dropbox/files", methods=["GET"])
@pr_admin
@guard()
def articles_dropbox_files():
    try:
        files = dbx_list(request.args.get("folder") or None)
    except ServiceError as exc:
        return service_error(exc)
    return jsonify({"files": files})


# ── Collection ──────────────────────────────────────────────────────────────

@prionread_bp.route("/api/articles", methods=["POST"], strict_slashes=False)
@pr_admin
@guard()
def articles_create():
    content, err = _uploaded_pdf()
    if err:
        return err
    fields = coerce_fields(_body())
    needs_metadata = (not _truthy(fields.get("title")) or not _truthy(fields.get("authors"))
                      or not _truthy(fields.get("year"))) and \
                     (_truthy(fields.get("doi")) or _truthy(fields.get("pubmed_id")))
    if needs_metadata:
        try:
            fetched = resolve_external_metadata(fields.get("doi"), fields.get("pubmed_id"))
        except ServiceError as exc:
            return service_error(exc)
        fields = coerce_fields({**fetched, **fields})
    errs = validation_errors(fields)
    if errs:
        return jsonify({"errors": errs}), 400
    doi = _jsstr(fields["doi"]).lower() if _truthy(fields.get("doi")) else None
    pmid = _jsstr(fields["pubmed_id"]) if _truthy(fields.get("pubmed_id")) else None
    if doi:
        exists = _find_by("doi", doi)
        if exists:
            return jsonify({**_conflict_payload(exists),
                            "error": "An article with this DOI already exists"}), 409
    if pmid:
        exists = _find_by("pubmed_id", pmid)
        if exists:
            return jsonify({**_conflict_payload(exists),
                            "error": "An article with this PubMed ID already exists"}), 409
    aid = new_id()
    params = {
        "id": aid, "title": _jsstr(fields["title"]).strip(), "authors": _jsstr(fields["authors"]).strip(),
        "year": fields["year"],
        "journal": _jsstr(fields["journal"]) if _truthy(fields.get("journal")) else None,
        "doi": doi, "pubmed_id": pmid,
        "abstract": _jsstr(fields["abstract"]) if _truthy(fields.get("abstract")) else None,
        "tags": [_jsstr(t) for t in fields["tags"]] if isinstance(fields.get("tags"), list) else [],
        "is_milestone": bool(fields.get("is_milestone") or False),
        "priority": fields.get("priority") if _truthy(fields.get("priority")) else 3,
    }
    try:
        with tx() as s:
            s.execute(sql_text(
                "INSERT INTO articles (id, title, authors, year, journal, doi, pubmed_id, abstract, tags, "
                "is_milestone, is_flagged, priority, created_at, updated_at) VALUES (CAST(:id AS uuid), "
                ":title, :authors, :year, :journal, :doi, :pubmed_id, :abstract, CAST(:tags AS varchar[]), "
                ":is_milestone, false, :priority, now(), now())"), params)
    except IntegrityError:
        return jerr("DOI or PubMed ID already exists", 409)
    art = {"id": aid, "doi": doi, "pubmed_id": pmid, "year": fields["year"]}
    if content is not None:
        try:
            path = dbx_upload(content, art)
            pages = pdf_page_count(content)
            _set_columns(aid, {"dropbox_path": path, **({"pdf_pages": pages} if pages else {})})
        except Exception as exc:
            logger.error("[createArticle] PDF upload failed: %s", exc)
    elif doi or pmid:
        try:                       # the expected PDF may already be in Dropbox
            expected = dropbox_path(art)
            if dbx_exists(expected):
                _set_columns(aid, {"dropbox_path": expected})
        except Exception:
            pass
    return jsonify({"article": article_json(get_article(aid))}), 201


def _list_query(q) -> tuple:
    where, params = [], {}
    if q.get("tags"):
        tags = [t.strip() for t in q["tags"].split(",") if t.strip()]
        if tags:
            where.append("a.tags @> CAST(:tags AS varchar[])")
            params["tags"] = tags
    if q.get("is_milestone") not in (None, ""):
        where.append("a.is_milestone = :is_milestone")
        params["is_milestone"] = q["is_milestone"] == "true"
    if q.get("priority") is not None:
        p = _parse_int(q["priority"])
        if not _is_nan(p) and 1 <= p <= 5:
            where.append("a.priority = :priority")
            params["priority"] = p
    if q.get("year") not in (None, ""):
        y = _parse_int(q["year"])
        if not _is_nan(y):
            where.append("a.year = :year")
            params["year"] = y
    if q.get("search"):
        where.append("(a.title ILIKE :search OR a.authors ILIKE :search)")
        params["search"] = f"%{q['search']}%"
    sort = q.get("sort_by") if q.get("sort_by") in ALLOWED_SORT else "created_at"
    direction = "ASC" if (q.get("order") or "").upper() == "ASC" else "DESC"
    limit = _parse_int(q.get("limit"))
    limit = min(limit if _truthy(limit) else DEFAULT_LIMIT, MAX_LIMIT)
    page = _parse_int(q.get("page"))
    page = max(page if _truthy(page) else 1, 1)
    return (" WHERE " + " AND ".join(where)) if where else "", params, sort, direction, limit, page


@prionread_bp.route("/api/articles", methods=["GET"], strict_slashes=False)
@pr_auth
@guard()
def articles_list():
    where, params, sort, direction, limit, page = _list_query(request.args)
    with tx() as s:
        count = s.execute(sql_text(f"SELECT COUNT(*) FROM articles a{where}"), params).scalar()
        rows = s.execute(sql_text(
            f"SELECT {_A_COLS}, {_AVG_RATING}, {_RATING_COUNT} FROM articles a{where} "
            f"ORDER BY a.{sort} {direction} LIMIT :_limit OFFSET :_offset"),
            {**params, "_limit": limit, "_offset": (page - 1) * limit}).mappings().all()
    articles = [article_json(r) for r in rows]
    pv = prionvault_map([a["id"] for a in articles])
    for a in articles:
        a["in_prionvault"] = pv.get(a["id"], False)
    return jsonify({"articles": articles, "total": count, "page": page, "limit": limit,
                    "total_pages": math.ceil(count / limit)})


# ── Per-article ─────────────────────────────────────────────────────────────

@prionread_bp.route("/api/articles/<id>", methods=["GET"])
@pr_auth
@guard()
def articles_get(id):
    if not is_uuid(id):
        return jerr("Article not found", 404)
    with tx() as s:
        row = s.execute(sql_text(f"SELECT {_A_COLS}, {_AVG_RATING}, {_RATING_COUNT} FROM articles a "
                                 "WHERE a.id = CAST(:id AS uuid)"), {"id": id}).mappings().first()
        if not row:
            return jerr("Article not found", 404)
        ratings = s.execute(sql_text(
            "SELECT id, user_id, rating, comment, created_at FROM article_ratings "
            "WHERE article_id = CAST(:id AS uuid) ORDER BY created_at DESC"), {"id": id}).mappings().all()
    return jsonify({"article": article_json(row), "ratings": [row_json(r) for r in ratings]})


@prionread_bp.route("/api/articles/<id>", methods=["PUT"])
@pr_admin
@guard()
def articles_update(id):
    content, err = _uploaded_pdf()
    if err:
        return err
    article = get_article(id)
    if not article:
        return jerr("Article not found", 404)
    aid = str(article["id"])
    fields = coerce_fields(_body())

    def given(key):                      # JS `fields[key] ?? article[key]`
        return fields[key] if fields.get(key) is not None else article[key]
    to_check = {"title": given("title"), "authors": given("authors"), "year": given("year")}
    for k in ("priority", "tags"):
        if k in fields:
            to_check[k] = fields[k]
    errs = validation_errors(to_check)
    if errs:
        return jsonify({"errors": errs}), 400
    if "doi" in fields:
        if _find_by("doi", fields["doi"].lower(), aid):
            return jerr("DOI already used by another article", 409)
    if "pubmed_id" in fields:
        if _find_by("pubmed_id", _jsstr(fields["pubmed_id"]), aid):
            return jerr("PubMed ID already used by another article", 409)
    updatable = ("title", "authors", "year", "journal", "doi", "pubmed_id", "abstract", "tags",
                 "is_milestone", "is_flagged", "color_label", "priority", "pdf_pages")
    changes = {k: fields[k] for k in updatable if k in fields}
    if content is not None:
        if article["dropbox_path"]:
            try:
                dbx_delete(article["dropbox_path"])
            except Exception:
                pass
        merged = {**dict(article), **changes, "id": aid}
        try:
            changes["dropbox_path"] = dbx_upload(content, merged)
        except ServiceError as exc:
            return service_error(exc)
        changes["dropbox_link"] = None
        pages = pdf_page_count(content)
        if pages:
            changes["pdf_pages"] = pages
    _set_columns(aid, changes)
    return jsonify({"article": article_json(get_article(aid))})


@prionread_bp.route("/api/articles/<id>", methods=["DELETE"])
@pr_admin
@guard()
def articles_delete(id):
    article = get_article(id, "id, dropbox_path")
    if not article:
        return jerr("Article not found", 404)
    if article["dropbox_path"]:
        try:
            dbx_delete(article["dropbox_path"])
        except Exception as exc:
            logger.error("[deleteArticle] Dropbox delete failed: %s", exc)
    with tx() as s:
        s.execute(sql_text("DELETE FROM articles WHERE id = CAST(:id AS uuid)"), {"id": str(article["id"])})
    return jsonify({"success": True})


def _fresh_link(id):
    """(article, link, error response) for the three download-link routes."""
    article = get_article(id, "id, title, dropbox_path")
    if not article:
        return None, None, jerr("Article not found", 404)
    if not article["dropbox_path"]:
        return None, None, jerr("No PDF uploaded for this article", 404)
    try:
        return article, dbx_link(article["dropbox_path"]), None
    except ServiceError as exc:
        return None, None, service_error(exc)


@prionread_bp.route("/api/articles/<id>/download-link", methods=["POST"])
@pr_auth
@guard()
def articles_download_link(id):
    article, url, err = _fresh_link(id)
    if err:
        return err
    _set_columns(str(article["id"]), {"dropbox_link": url})
    return jsonify({"url": url, "expires_in": 14400})


@prionread_bp.route("/api/articles/<id>/pdf", methods=["POST"])
@pr_admin
@guard()
def articles_upload_pdf(id):
    content, err = _uploaded_pdf()
    if err:
        return err
    article = get_article(id)
    if not article:
        return jerr("Article not found", 404)
    if content is None:
        return jerr("No PDF file received", 400)
    aid = str(article["id"])
    try:
        path = dbx_upload(content, {**dict(article), "id": aid})
    except ServiceError as exc:
        return service_error(exc)
    pages = pdf_page_count(content)
    _set_columns(aid, {"dropbox_path": path, "dropbox_link": None, **({"pdf_pages": pages} if pages else {})})
    return jsonify({"dropbox_path": path, "pdf_pages": pages})


@prionread_bp.route("/api/articles/<id>/pdf/link", methods=["GET"])
@pr_auth
@guard()
def articles_pdf_link(id):
    article, link, err = _fresh_link(id)
    if err:
        return err
    _set_columns(str(article["id"]), {"dropbox_link": link})
    return jsonify({"link": link, "expires_in": "4h"})


@prionread_bp.route("/api/articles/<id>/pdf/view", methods=["GET"])
@pr_auth
@guard()
def articles_pdf_view(id):
    article, link, err = _fresh_link(id)
    if err:
        return err
    upstream = http_get(link, stream=True, timeout=60)
    upstream.raise_for_status()
    filename = article["dropbox_path"].split("/")[-1] or "article.pdf"
    headers = {"Content-Disposition": f'inline; filename="{filename}"'}
    if upstream.headers.get("content-length"):
        headers["Content-Length"] = upstream.headers["content-length"]

    def body():
        try:
            for chunk in upstream.iter_content(chunk_size=64 * 1024):
                if chunk:
                    yield chunk
        finally:
            upstream.close()
    return Response(stream_with_context(body()), mimetype="application/pdf", headers=headers)


@prionread_bp.route("/api/articles/<id>/pdf", methods=["DELETE"])
@pr_admin
@guard()
def articles_delete_pdf(id):
    article = get_article(id, "id, dropbox_path")
    if not article:
        return jerr("Article not found", 404)
    if not article["dropbox_path"]:
        return jerr("No PDF uploaded for this article", 404)
    try:
        dbx_delete(article["dropbox_path"])
    except ServiceError as exc:
        return service_error(exc)
    _set_columns(str(article["id"]), {"dropbox_path": None, "dropbox_link": None})
    return jsonify({"success": True})


@prionread_bp.route("/api/articles/<id>/pdf-link", methods=["DELETE"])
@pr_admin
@guard()
def articles_clear_pdf_link(id):
    article = get_article(id, "id")
    if not article:
        return jerr("Article not found", 404)
    _set_columns(str(article["id"]), {"dropbox_path": None, "dropbox_link": None})
    return jsonify({"success": True})


@prionread_bp.route("/api/articles/<id>/send-to-prionvault", methods=["POST"])
@pr_admin
@guard()
def articles_send_to_prionvault(id):
    try:
        with tx() as s:
            s.execute(sql_text("SELECT extraction_status, source, pdf_md5 FROM articles LIMIT 0"))
    except Exception:
        return jerr("PrionVault columns not yet migrated. Run the migration first.", 409)
    row = get_article(id, "id, doi, pubmed_id, year, dropbox_path, pdf_md5, extraction_status")
    if not row:
        return jerr("Article not found", 404)
    if row["pdf_md5"] or row["extraction_status"]:
        return jsonify({"ok": True, "in_prionvault": True})
    aid = str(row["id"])
    pdf_linked = False
    if not row["dropbox_path"]:
        try:
            existing = {f["path"].lower() for f in dbx_list()}
            expected = dropbox_path({**dict(row), "id": aid})
            if expected.lower() in existing:
                with tx() as s:
                    s.execute(sql_text("UPDATE articles SET dropbox_path = :dp, dropbox_link = NULL "
                                       "WHERE id = CAST(:id AS uuid)"), {"dp": expected, "id": aid})
                pdf_linked = True
        except Exception:
            pass                                    # Dropbox unavailable
    with tx() as s:
        s.execute(sql_text("UPDATE articles SET extraction_status = 'pending', "
                           "source = COALESCE(NULLIF(source, ''), 'prionread') "
                           "WHERE id = CAST(:id AS uuid)"), {"id": aid})
    return jsonify({"ok": True, "in_prionvault": True, "queued": True, "pdf_linked": pdf_linked})


@prionread_bp.route("/api/articles/<id>/identify-pmid", methods=["POST"])
@pr_admin
@guard()
def articles_identify_pmid(id):
    article = get_article(id, "id, dropbox_path")
    if not article:
        return jerr("Article not found", 404)
    if not article["dropbox_path"]:
        return jerr("Este artículo no tiene PDF guardado", 422)
    aid = str(article["id"])
    try:
        url = dbx_link(article["dropbox_path"])
    except ServiceError as exc:
        return service_error(exc)
    try:
        resp = http_get(url, timeout=20)
        resp.raise_for_status()
        content = resp.content
    except Exception as exc:
        return jerr(f"No se pudo descargar el PDF: {exc}", 502)
    try:
        text = pdf_text(content, 3)
    except Exception as exc:
        return jerr(f"No se pudo leer el PDF: {exc}", 502)
    try:
        identified = identify_from_pdf_text(text)
    except ServiceError as exc:
        if exc.code == "NOT_CONFIGURED":
            return jerr("La IA no está configurada en el servidor (falta la API key)", 503)
        return service_error(exc)
    if not identified.get("title"):
        return jsonify({"error": "La IA no pudo identificar el título en el PDF",
                        "identified": identified}), 422
    pmid = search_pmid_by_title(identified["title"], identified.get("first_author_lastname"),
                                identified.get("year"))
    if not pmid:
        return jsonify({"error": "PubMed no encontró ningún PMID para el artículo identificado",
                        "identified": identified}), 404
    # Another article already owns this PMID → this one is a duplicate: its
    # PDF is moved aside to _Duplicados/ and detached (the row stays).
    existing = _find_by("pubmed_id", str(pmid), aid)
    if existing:
        moved_to, move_error = None, None
        try:
            moved_to = dbx_move_to_duplicates(article["dropbox_path"])
        except Exception as exc:
            move_error = str(exc)
        _set_columns(aid, {"dropbox_path": None, "dropbox_link": None})
        return jsonify({"pmid": pmid, "identified": identified, "duplicate": True,
                        "duplicate_of": row_json(existing), "moved_to": moved_to,
                        "move_error": move_error})
    return jsonify({"pmid": pmid, "identified": identified})
