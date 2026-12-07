"""Native PrionRead API — articles, admin article tools and Journal Club.

Needs PRIONREAD_TEST_DB (see util.py); skips without it. Dropbox, PubMed,
CrossRef and the LLM are always faked: nothing here touches the network.
"""
import datetime
import io
import json
import uuid

import pytest
from sqlalchemy import text

from tests.prionread_native.util import make_client, engine

P = "/prionread/api"
ROOT = "/PrionLab tools/PrionVault"


# ── helpers ─────────────────────────────────────────────────────────────────

def run(sql, **params):
    eng = engine()
    try:
        with eng.begin() as c:
            res = c.execute(text(sql), params)
            return [dict(r._mapping) for r in res] if res.returns_rows else None
    finally:
        eng.dispose()


def add_article(**kw):
    a = {"id": str(uuid.uuid4()), "title": "Prion strains", "authors": "Smith J, Doe A", "year": 2020,
         "journal": "J Prion", "doi": None, "pubmed_id": None, "abstract": None, "tags": [],
         "is_milestone": False, "priority": 3, "dropbox_path": None,
         "created_at": datetime.datetime(2024, 1, 1, tzinfo=datetime.timezone.utc)}
    a.update(kw)
    run("INSERT INTO articles (id, title, authors, year, journal, doi, pubmed_id, abstract, tags, is_milestone, "
        "priority, dropbox_path, created_at, updated_at) VALUES (:id, :title, :authors, :year, :journal, :doi, "
        ":pubmed_id, :abstract, CAST(:tags AS varchar[]), :is_milestone, :priority, :dropbox_path, "
        ":created_at, :created_at)", **a)
    return a["id"]


def assign(user, article, status="pending", **dates):
    uid = str(uuid.uuid4())
    run("INSERT INTO user_articles (id, user_id, article_id, status, read_date, summary_date, evaluation_date) "
        "VALUES (:i, :u, :a, CAST(:s AS enum_user_articles_status), :rd, :sd, :ed)",
        i=uid, u=user, a=article, s=status, rd=dates.get("read_date"), sd=dates.get("summary_date"),
        ed=dates.get("evaluation_date"))
    return uid


def rate(user, article, rating, comment=None):
    run("INSERT INTO article_ratings (user_id, article_id, rating, comment) VALUES (:u, :a, :r, :c)",
        u=user, a=article, r=rating, c=comment)


def article_row(aid):
    rows = run("SELECT * FROM articles WHERE id = :i", i=aid)
    return rows[0] if rows else None


class FakeDropbox:
    def __init__(self):
        self.files, self.deleted, self.uploads, self.moved = set(), [], {}, []

    def install(self, mp):
        from tools.prionread.native import articles_api as aa

        def upload(content, article):
            path = aa.dropbox_path(article)
            self.uploads[path] = content
            self.files.add(path)
            return path

        def delete(path):
            self.deleted.append(path)
            self.files.discard(path)

        def move(path):
            self.moved.append(path)
            return f"{ROOT}/_Duplicados/x_{path.split('/')[-1]}"

        mp.setattr(aa, "dbx_upload", upload)
        mp.setattr(aa, "dbx_delete", delete)
        mp.setattr(aa, "dbx_link", lambda path: "https://dl.example/" + path.split("/")[-1])
        mp.setattr(aa, "dbx_exists", lambda path: path in self.files)
        mp.setattr(aa, "dbx_list", lambda folder=None: [
            {"name": f.split("/")[-1], "path": f.lower(), "size": 10, "modified": "2024-01-01T00:00:00Z"}
            for f in sorted(self.files)])
        mp.setattr(aa, "dbx_move_to_duplicates", move)
        mp.setattr(aa, "pdf_page_count", lambda content: 7)
        mp.setattr(aa, "pdf_text", lambda content, max_pages=3: content.decode("latin-1"))


@pytest.fixture
def env(monkeypatch):
    """(admin client, ids, fake dropbox, articles_api module) on a fresh database."""
    client, ids = make_client("admin")
    from tools.prionread.native import articles_api as aa
    dbx = FakeDropbox()
    dbx.install(monkeypatch)

    def no_network(*a, **kw):
        raise AssertionError("network call in a test")
    for name in ("fetch_by_doi", "fetch_by_pmid", "pubmed_meta_for_doi", "search_pmid_by_title",
                 "identify_from_pdf_text", "http_get"):
        monkeypatch.setattr(aa, name, no_network)
    return client, ids, dbx, aa


def student_client(ids):
    return make_client("student", ids=ids)[0]


def pdf_part(content=b"%PDF-1.4 fake", mimetype="application/pdf"):
    return (io.BytesIO(content), "paper.pdf", mimetype)


META = {"title": "Fetched title", "authors": "Prusiner SB", "year": 1982, "journal": "Science",
        "abstract": "An abstract.", "doi": "10.1126/science.6801762", "pubmed_id": None}


# ── list / get ──────────────────────────────────────────────────────────────

def test_list_filters_sort_pagination(env):
    client, ids, _dbx, _aa = env
    day = lambda n: datetime.datetime(2024, 1, n, tzinfo=datetime.timezone.utc)   # noqa: E731
    a1 = add_article(title="Alpha prions", year=2001, tags=["prions", "methods"], priority=5,
                     is_milestone=True, created_at=day(1))
    a2 = add_article(title="Beta amyloid", year=2010, tags=["prions"], priority=2, created_at=day(2))
    a3 = add_article(title="Gamma scrapie", authors="Castilla J", year=2020, tags=[], created_at=day(3))
    rate(ids["student"], a1, 4)
    rate(ids["other"], a1, 5)

    r = client.get(f"{P}/articles")
    assert r.status_code == 200
    d = r.get_json()
    assert (d["total"], d["page"], d["limit"], d["total_pages"]) == (3, 1, 20000, 1)
    assert [a["id"] for a in d["articles"]] == [a3, a2, a1]          # created_at DESC by default
    first = d["articles"][2]
    for key in ("id", "title", "authors", "year", "journal", "doi", "pubmed_id", "abstract", "tags",
                "is_milestone", "is_flagged", "color_label", "priority", "dropbox_path", "dropbox_link",
                "pdf_pages", "created_at", "updated_at", "avg_rating", "rating_count", "in_prionvault"):
        assert key in first, key
    assert first["avg_rating"] == "4.50" and first["rating_count"] == "2"
    assert first["tags"] == ["prions", "methods"] and first["in_prionvault"] is False
    assert first["created_at"] == "2024-01-01T00:00:00.000Z"
    assert d["articles"][0]["avg_rating"] is None and d["articles"][0]["rating_count"] == "0"

    ids_of = lambda qs: [a["id"] for a in client.get(f"{P}/articles?{qs}").get_json()["articles"]]  # noqa: E731
    assert ids_of("sort_by=year&order=asc") == [a1, a2, a3]
    assert ids_of("sort_by=title&order=DESC") == [a3, a2, a1]
    assert ids_of("sort_by=nonsense") == [a3, a2, a1]
    assert ids_of("tags=prions") == [a2, a1]
    assert ids_of("tags=prions,methods") == [a1]
    assert ids_of("is_milestone=true") == [a1]
    assert ids_of("is_milestone=false") == [a3, a2]
    assert ids_of("is_milestone=") == [a3, a2, a1]
    assert ids_of("priority=5") == [a1]
    assert ids_of("priority=9") == [a3, a2, a1]                    # out of range → ignored
    assert ids_of("year=2010") == [a2]
    assert ids_of("search=SCRAPIE") == [a3]
    assert ids_of("search=castilla") == [a3]

    d = client.get(f"{P}/articles?limit=2&page=2&sort_by=year&order=asc").get_json()
    assert (d["total"], d["page"], d["limit"], d["total_pages"]) == (3, 2, 2, 2)
    assert [a["id"] for a in d["articles"]] == [a3]

    # PrionVault's own columns decide in_prionvault
    run("ALTER TABLE articles ADD COLUMN pdf_md5 text, ADD COLUMN extraction_status text")
    run("UPDATE articles SET pdf_md5 = 'abc' WHERE id = :i", i=a2)
    flags = {a["id"]: a["in_prionvault"] for a in client.get(f"{P}/articles").get_json()["articles"]}
    assert flags == {a1: False, a2: True, a3: False}
    from tools.prionread.native.articles_api import prionvault_map
    assert prionvault_map([a1, a2]) == {a1: False, a2: True}
    assert prionvault_map([]) == {}

    # students can list too
    assert student_client(ids).get(f"{P}/articles").status_code == 200


def test_get_article(env):
    client, ids, _dbx, _aa = env
    aid = add_article(doi="10.1/x")
    rate(ids["student"], aid, 3, "ok")
    d = client.get(f"{P}/articles/{aid}").get_json()
    assert d["article"]["id"] == aid and d["article"]["doi"] == "10.1/x"
    assert d["article"]["avg_rating"] == "3.00" and d["article"]["rating_count"] == "1"
    assert len(d["ratings"]) == 1
    assert set(d["ratings"][0]) == {"id", "user_id", "rating", "comment", "created_at"}
    assert d["ratings"][0]["user_id"] == ids["student"] and d["ratings"][0]["rating"] == 3
    r = client.get(f"{P}/articles/{uuid.uuid4()}")
    assert r.status_code == 404 and r.get_json() == {"error": "Article not found"}
    assert client.get(f"{P}/articles/not-a-uuid").status_code == 404
    assert student_client(ids).get(f"{P}/articles/{aid}").status_code == 200


# ── create ──────────────────────────────────────────────────────────────────

def test_create_validation_and_success(env):
    client, _ids, dbx, _aa = env
    r = client.post(f"{P}/articles", json={})
    assert r.status_code == 400
    assert r.get_json() == {"errors": ["title is required", "authors is required", "year is required"]}
    r = client.post(f"{P}/articles", json={"title": "T", "authors": "A", "year": 1800, "priority": 9,
                                           "tags": {"a": 1}})
    year = datetime.date.today().year
    assert r.get_json() == {"errors": [f"year must be between 1900 and {year}",
                                       "priority must be between 1 and 5", "tags must be an array"]}

    r = client.post(f"{P}/articles", json={"title": "  New one ", "authors": " Doe J ", "year": "2019",
                                           "doi": "10.1000/ABC", "pubmed_id": 123, "tags": ["x"],
                                           "is_milestone": True})
    assert r.status_code == 201
    a = r.get_json()["article"]
    assert (a["title"], a["authors"], a["year"], a["doi"], a["pubmed_id"]) == \
        ("New one", "Doe J", 2019, "10.1000/abc", "123")
    assert a["tags"] == ["x"] and a["is_milestone"] is True and a["priority"] == 3
    assert a["is_flagged"] is False and a["journal"] is None and a["dropbox_path"] is None
    assert a["created_at"].endswith("Z") and a["updated_at"].endswith("Z")

    # multipart, as the admin form sends it (strings + JSON-encoded tags)
    r = client.post(f"{P}/articles", data={"title": "Form", "authors": "A B", "year": "2015", "journal": "",
                                           "abstract": "", "is_milestone": "false", "priority": "4",
                                           "tags": json.dumps(["a", "b"])},
                    content_type="multipart/form-data")
    assert r.status_code == 201
    a = r.get_json()["article"]
    assert a["tags"] == ["a", "b"] and a["priority"] == 4 and a["is_milestone"] is False
    assert a["journal"] is None and a["abstract"] is None
    assert dbx.uploads == {}


def test_create_duplicates(env):
    client, ids, _dbx, _aa = env
    aid = add_article(title="Original", doi="10.1/dup", pubmed_id="999")
    assign(ids["student"], aid)
    r = client.post(f"{P}/articles", json={"title": "T", "authors": "A", "year": 2000, "doi": "10.1/DUP"})
    assert r.status_code == 409
    d = r.get_json()
    assert d["error"] == "An article with this DOI already exists"
    # the test schema has no PrionVault columns → Node's reduced payload
    assert d["existing_article"] == {"id": aid, "title": "Original"}
    r = client.post(f"{P}/articles", json={"title": "T", "authors": "A", "year": 2000, "pubmed_id": "999"})
    assert r.status_code == 409 and r.get_json()["error"] == "An article with this PubMed ID already exists"

    run("ALTER TABLE articles ADD COLUMN pdf_md5 text, ADD COLUMN extraction_status text")
    run("UPDATE articles SET extraction_status = 'extracted' WHERE id = :i", i=aid)
    d = client.post(f"{P}/articles", json={"title": "T", "authors": "A", "year": 2000,
                                           "doi": "10.1/dup"}).get_json()
    assert d["existing_article"] == {"id": aid, "title": "Original", "doi": "10.1/dup", "pubmed_id": "999"}
    assert d["in_prionvault"] is True and d["in_prionread"] is True and d["student_count"] == 1
    assert run("SELECT COUNT(*) AS n FROM articles")[0]["n"] == 1


def test_create_fetches_metadata_and_links_existing_pdf(env, monkeypatch):
    client, _ids, dbx, aa = env
    monkeypatch.setattr(aa, "fetch_by_doi", lambda doi: dict(META))
    dbx.files.add(f"{ROOT}/1982/10.1126_science.6801762.pdf")
    r = client.post(f"{P}/articles", json={"doi": "10.1126/science.6801762", "priority": 5})
    assert r.status_code == 201
    a = r.get_json()["article"]
    assert (a["title"], a["authors"], a["year"], a["journal"], a["priority"]) == \
        ("Fetched title", "Prusiner SB", 1982, "Science", 5)
    assert a["dropbox_path"] == f"{ROOT}/1982/10.1126_science.6801762.pdf"

    def not_found(doi):
        raise aa.ServiceError("DOI not found: 10.9/none", "NOT_FOUND")
    monkeypatch.setattr(aa, "fetch_by_doi", not_found)
    r = client.post(f"{P}/articles", json={"doi": "10.9/none"})
    assert r.status_code == 404 and r.get_json() == {"error": "DOI not found: 10.9/none"}


def test_create_with_pdf(env):
    client, _ids, dbx, _aa = env
    r = client.post(f"{P}/articles", data={"title": "With PDF", "authors": "A", "year": "2021",
                                           "pubmed_id": "4242", "pdf": pdf_part()},
                    content_type="multipart/form-data")
    assert r.status_code == 201
    a = r.get_json()["article"]
    assert a["dropbox_path"] == f"{ROOT}/2021/PMID_4242.pdf" and a["pdf_pages"] == 7
    assert dbx.uploads[a["dropbox_path"]] == b"%PDF-1.4 fake"

    r = client.post(f"{P}/articles", data={"title": "Bad", "authors": "A", "year": "2021",
                                           "pdf": pdf_part(mimetype="text/plain")},
                    content_type="multipart/form-data")
    assert r.status_code == 415 and r.get_json() == {"error": "Only PDF files are allowed"}
    r = client.post(f"{P}/articles", data={"title": "Bad", "authors": "A", "year": "2021",
                                           "file": pdf_part()}, content_type="multipart/form-data")
    assert r.status_code == 400 and r.get_json() == {"error": "Upload error: Unexpected field"}
    assert run("SELECT COUNT(*) AS n FROM articles")[0]["n"] == 1


# ── update / delete ─────────────────────────────────────────────────────────

def test_update_keeps_prionvault_columns(env):
    client, _ids, dbx, _aa = env
    aid = add_article(doi="10.1/a", dropbox_path=f"{ROOT}/2020/old.pdf")
    other = add_article(title="Other", doi="10.1/b", pubmed_id="77")
    run("ALTER TABLE articles ADD COLUMN pdf_md5 text, ADD COLUMN pdf_size_bytes bigint, "
        "ADD COLUMN extraction_status text")
    run("UPDATE articles SET pdf_md5 = 'deadbeef', pdf_size_bytes = 1234, extraction_status = 'extracted' "
        "WHERE id = :i", i=aid)

    r = client.put(f"{P}/articles/{aid}", data={
        "title": "Renamed", "authors": "New A", "year": "2018", "journal": "Nature", "abstract": "Abs",
        "is_milestone": "true", "priority": "1", "tags": json.dumps(["t1"]), "color_label": "null",
        "is_flagged": "true"}, content_type="multipart/form-data")
    assert r.status_code == 200
    a = r.get_json()["article"]
    assert (a["title"], a["authors"], a["year"], a["journal"], a["abstract"]) == \
        ("Renamed", "New A", 2018, "Nature", "Abs")
    assert a["is_milestone"] is True and a["is_flagged"] is True and a["priority"] == 1
    assert a["tags"] == ["t1"] and a["color_label"] is None and a["doi"] == "10.1/a"
    assert "pdf_md5" not in a
    row = article_row(aid)
    assert (row["pdf_md5"], row["pdf_size_bytes"], row["extraction_status"]) == ("deadbeef", 1234, "extracted")
    assert row["dropbox_path"] == f"{ROOT}/2020/old.pdf"
    assert row["updated_at"] > row["created_at"]

    # JSON body, partial
    r = client.put(f"{P}/articles/{aid}", json={"color_label": "red", "pubmed_id": 555})
    a = r.get_json()["article"]
    assert a["color_label"] == "red" and a["pubmed_id"] == "555" and a["title"] == "Renamed"
    assert article_row(aid)["pdf_md5"] == "deadbeef"

    r = client.put(f"{P}/articles/{aid}", json={"doi": "10.1/B"})
    assert r.status_code == 409 and r.get_json() == {"error": "DOI already used by another article"}
    r = client.put(f"{P}/articles/{aid}", json={"pubmed_id": "77"})
    assert r.status_code == 409 and r.get_json() == {"error": "PubMed ID already used by another article"}
    r = client.put(f"{P}/articles/{aid}", json={"doi": "10.1/a"})          # its own DOI is fine
    assert r.status_code == 200
    r = client.put(f"{P}/articles/{aid}", json={"priority": 0})
    assert r.status_code == 400 and r.get_json() == {"errors": ["priority must be between 1 and 5"]}
    r = client.put(f"{P}/articles/{aid}", json={"title": "  "})
    assert r.get_json() == {"errors": ["title is required"]}
    assert client.put(f"{P}/articles/{uuid.uuid4()}", json={"title": "x"}).status_code == 404

    # replacement PDF: old file removed, new one stored under the DOI name
    r = client.put(f"{P}/articles/{aid}", data={"pdf": pdf_part(b"new")}, content_type="multipart/form-data")
    a = r.get_json()["article"]
    assert a["dropbox_path"] == f"{ROOT}/2018/10.1_a.pdf" and a["pdf_pages"] == 7 and a["dropbox_link"] is None
    assert dbx.deleted == [f"{ROOT}/2020/old.pdf"]
    assert article_row(aid)["pdf_md5"] == "deadbeef"
    assert article_row(other)["title"] == "Other"


def test_delete_article(env):
    client, ids, dbx, _aa = env
    aid = add_article(dropbox_path=f"{ROOT}/2020/x.pdf")
    keep = add_article(title="Keep")
    assign(ids["student"], aid)
    r = client.delete(f"{P}/articles/{aid}")
    assert r.status_code == 200 and r.get_json() == {"success": True}
    assert article_row(aid) is None and article_row(keep) is not None
    assert dbx.deleted == [f"{ROOT}/2020/x.pdf"]
    assert run("SELECT COUNT(*) AS n FROM user_articles")[0]["n"] == 0
    assert client.delete(f"{P}/articles/{aid}").status_code == 404


# ── permissions ─────────────────────────────────────────────────────────────

def test_students_get_403_on_admin_routes(env):
    _client, ids, _dbx, _aa = env
    aid = add_article()
    student = student_client(ids)
    calls = [
        ("post", "/articles/fetch-metadata"), ("post", "/articles/analyze-pdf"),
        ("get", "/articles/dropbox/files"), ("post", "/articles"), ("put", f"/articles/{aid}"),
        ("delete", f"/articles/{aid}"), ("post", f"/articles/{aid}/pdf"), ("delete", f"/articles/{aid}/pdf"),
        ("delete", f"/articles/{aid}/pdf-link"), ("post", f"/articles/{aid}/send-to-prionvault"),
        ("post", f"/articles/{aid}/identify-pmid"), ("get", "/admin/articles/analytics"),
        ("get", "/admin/articles/assignments-matrix"), ("post", "/admin/articles/verify-pdfs"),
        ("get", "/admin/articles/find-duplicates"), ("get", f"/admin/articles/{aid}/engagement"),
        ("post", f"/admin/articles/{aid}/assign-to-all"), ("post", "/admin/sync/backfill-status"),
        ("post", "/admin/articles/export-word"),
    ]
    for method, path in calls:
        r = getattr(student, method)(P + path, json={} if method in ("post", "put") else None)
        assert r.status_code == 403, (method, path, r.status_code)
        assert r.get_json() == {"error": "Admin access required"}
    assert article_row(aid) is not None

    from flask import Flask
    import tools.prionread as pr
    app = Flask("anon")
    app.secret_key = "x"
    app.register_blueprint(pr.prionread_bp)
    anon = app.test_client()
    for path in ("/articles", f"/articles/{aid}", f"/articles/{aid}/jc", "/admin/articles/analytics"):
        assert anon.get(P + path).status_code == 401, path


# ── PDF routes ──────────────────────────────────────────────────────────────

def test_pdf_routes(env, monkeypatch):
    client, ids, dbx, aa = env
    aid = add_article(doi="10.5/pdf", year=2011)
    bare = add_article(title="No pdf")
    student = student_client(ids)

    for call in (lambda: client.post(f"{P}/articles/{bare}/download-link"),
                 lambda: client.get(f"{P}/articles/{bare}/pdf/link"),
                 lambda: client.get(f"{P}/articles/{bare}/pdf/view"),
                 lambda: client.delete(f"{P}/articles/{bare}/pdf")):
        r = call()
        assert r.status_code == 404 and r.get_json() == {"error": "No PDF uploaded for this article"}

    r = client.post(f"{P}/articles/{aid}/pdf")
    assert r.status_code == 400 and r.get_json() == {"error": "No PDF file received"}
    r = client.post(f"{P}/articles/{aid}/pdf", data={"pdf": pdf_part()}, content_type="multipart/form-data")
    path = f"{ROOT}/2011/10.5_pdf.pdf"
    assert r.status_code == 200 and r.get_json() == {"dropbox_path": path, "pdf_pages": 7}
    assert article_row(aid)["dropbox_path"] == path and article_row(aid)["pdf_pages"] == 7

    r = student.post(f"{P}/articles/{aid}/download-link")
    assert r.get_json() == {"url": "https://dl.example/10.5_pdf.pdf", "expires_in": 14400}
    assert article_row(aid)["dropbox_link"] == "https://dl.example/10.5_pdf.pdf"
    r = student.get(f"{P}/articles/{aid}/pdf/link")
    assert r.get_json() == {"link": "https://dl.example/10.5_pdf.pdf", "expires_in": "4h"}

    class Upstream:
        headers = {"content-length": "8"}

        def raise_for_status(self):
            pass

        def iter_content(self, chunk_size=0):
            yield b"%PDF"
            yield b"data"

        def close(self):
            pass
    monkeypatch.setattr(aa, "http_get", lambda url, **kw: Upstream())
    r = student.get(f"{P}/articles/{aid}/pdf/view")
    assert r.status_code == 200 and r.data == b"%PDFdata"
    assert r.headers["Content-Type"] == "application/pdf"
    assert r.headers["Content-Disposition"] == 'inline; filename="10.5_pdf.pdf"'
    assert r.headers["Content-Length"] == "8"

    def gone(path):
        raise aa.ServiceError("File not found in Dropbox", "NOT_FOUND")
    monkeypatch.setattr(aa, "dbx_link", gone)
    r = student.get(f"{P}/articles/{aid}/pdf/link")
    assert r.status_code == 404 and r.get_json() == {"error": "File not found in Dropbox"}

    r = client.delete(f"{P}/articles/{aid}/pdf")
    assert r.get_json() == {"success": True} and dbx.deleted == [path]
    row = article_row(aid)
    assert row["dropbox_path"] is None and row["dropbox_link"] is None

    run("UPDATE articles SET dropbox_path = 'p', dropbox_link = 'l' WHERE id = :i", i=aid)
    assert client.delete(f"{P}/articles/{aid}/pdf-link").get_json() == {"success": True}
    assert article_row(aid)["dropbox_path"] is None and dbx.deleted == [path]      # file not touched
    assert client.delete(f"{P}/articles/{uuid.uuid4()}/pdf-link").status_code == 404


def test_fetch_metadata_analyze_and_dropbox_files(env, monkeypatch):
    client, _ids, dbx, aa = env
    r = client.post(f"{P}/articles/fetch-metadata", json={})
    assert r.status_code == 400 and r.get_json() == {"error": "Provide at least one of: doi, pubmed_id"}

    # CrossRef has no abstract → PubMed fills it (and the PMID)
    monkeypatch.setattr(aa, "fetch_by_doi", lambda doi: {**META, "abstract": None})
    monkeypatch.setattr(aa, "pubmed_meta_for_doi", lambda doi: {**META, "abstract": "From PubMed",
                                                               "pubmed_id": "6801762"})
    d = client.post(f"{P}/articles/fetch-metadata", json={"doi": META["doi"]}).get_json()
    assert d["metadata"]["abstract"] == "From PubMed" and d["metadata"]["pubmed_id"] == "6801762"
    assert set(d["metadata"]) == {"title", "authors", "year", "journal", "abstract", "doi", "pubmed_id"}

    # PMID only; abstract completed from CrossRef through the DOI PubMed gave
    monkeypatch.setattr(aa, "fetch_by_pmid", lambda pmid: {**META, "abstract": None, "pubmed_id": str(pmid)})
    monkeypatch.setattr(aa, "fetch_by_doi", lambda doi: dict(META))
    d = client.post(f"{P}/articles/fetch-metadata", json={"pubmed_id": "6801762"}).get_json()
    assert d["metadata"]["abstract"] == "An abstract." and d["metadata"]["pubmed_id"] == "6801762"

    def missing(pmid):
        raise aa.ServiceError("PubMed ID not found: 1", "NOT_FOUND")
    monkeypatch.setattr(aa, "fetch_by_pmid", missing)
    r = client.post(f"{P}/articles/fetch-metadata", json={"pubmed_id": "1"})
    assert r.status_code == 404 and r.get_json() == {"error": "PubMed ID not found: 1"}

    # analyze-pdf
    r = client.post(f"{P}/articles/analyze-pdf")
    assert r.status_code == 400 and r.get_json() == {"error": "No PDF file provided"}
    r = client.post(f"{P}/articles/analyze-pdf", data={"pdf": pdf_part(b"no identifiers here")},
                    content_type="multipart/form-data")
    assert r.status_code == 422
    assert r.get_json() == {"error": "No se encontró ningún DOI en el PDF", "candidates": []}
    body = b"Science doi: 10.1126/Science.6801762. See also 10.1000/ref (and 10.1126/science.6801762)"
    d = client.post(f"{P}/articles/analyze-pdf", data={"pdf": pdf_part(body)},
                    content_type="multipart/form-data").get_json()
    assert d["doi"] == "10.1126/science.6801762"
    assert d["candidates"] == ["10.1126/science.6801762", "10.1000/ref"]
    assert d["source"] == "crossref" and d["metadata"]["title"] == "Fetched title"
    assert d["dropbox_path"] == f"{ROOT}/1982/10.1126_science.6801762.pdf"
    assert d["dropbox_filename"] == "10.1126_science.6801762.pdf"

    def boom(doi):
        raise aa.ServiceError("CrossRef request failed", "UPSTREAM_ERROR")
    monkeypatch.setattr(aa, "fetch_by_doi", boom)
    monkeypatch.setattr(aa, "pubmed_meta_for_doi", lambda doi: None)
    d = client.post(f"{P}/articles/analyze-pdf", data={"pdf": pdf_part(body)},
                    content_type="multipart/form-data").get_json()
    assert d["metadata"] is None and d["dropbox_path"] is None
    assert d["dropbox_filename"] == "10.1126_science.6801762.pdf"

    dbx.files.add(f"{ROOT}/2020/a.pdf")
    d = client.get(f"{P}/articles/dropbox/files").get_json()
    assert d == {"files": [{"name": "a.pdf", "path": f"{ROOT}/2020/a.pdf".lower(), "size": 10,
                            "modified": "2024-01-01T00:00:00Z"}]}


def test_identify_pmid(env, monkeypatch):
    client, _ids, dbx, aa = env
    bare = add_article(title="No pdf")
    path = f"{ROOT}/2020/scan.pdf"
    aid = add_article(title="Scan", dropbox_path=path)
    owner = add_article(title="Owner", pubmed_id="31337", year=2002)

    r = client.post(f"{P}/articles/{bare}/identify-pmid")
    assert r.status_code == 422 and r.get_json() == {"error": "Este artículo no tiene PDF guardado"}
    assert client.post(f"{P}/articles/{uuid.uuid4()}/identify-pmid").status_code == 404

    class Resp:
        content = b"Strain typing of prions ... Stack 2002"

        def raise_for_status(self):
            pass
    monkeypatch.setattr(aa, "http_get", lambda url, **kw: Resp())
    ident = {"title": "Strain typing of prions", "first_author_lastname": "Stack", "year": 2002}
    monkeypatch.setattr(aa, "identify_from_pdf_text", lambda text: {**ident, "title": None})
    r = client.post(f"{P}/articles/{aid}/identify-pmid")
    assert r.status_code == 422 and r.get_json()["identified"]["title"] is None

    seen = {}

    def identify(text):
        seen["text"] = text
        return dict(ident)
    monkeypatch.setattr(aa, "identify_from_pdf_text", identify)
    monkeypatch.setattr(aa, "search_pmid_by_title", lambda title, author=None, year=None: None)
    r = client.post(f"{P}/articles/{aid}/identify-pmid")
    assert r.status_code == 404 and r.get_json()["identified"] == ident
    assert seen["text"].startswith("Strain typing")

    monkeypatch.setattr(aa, "search_pmid_by_title", lambda title, author=None, year=None: "12345")
    r = client.post(f"{P}/articles/{aid}/identify-pmid")
    assert r.status_code == 200 and r.get_json() == {"pmid": "12345", "identified": ident}
    assert article_row(aid)["dropbox_path"] == path

    # the PMID belongs to another article → PDF moved aside and detached
    monkeypatch.setattr(aa, "search_pmid_by_title", lambda title, author=None, year=None: "31337")
    d = client.post(f"{P}/articles/{aid}/identify-pmid").get_json()
    assert d["duplicate"] is True and d["pmid"] == "31337" and d["move_error"] is None
    assert d["duplicate_of"] == {"id": owner, "title": "Owner", "doi": None, "pubmed_id": "31337", "year": 2002}
    assert d["moved_to"] == f"{ROOT}/_Duplicados/x_scan.pdf" and dbx.moved == [path]
    assert article_row(aid)["dropbox_path"] is None

    def not_configured(text):
        raise aa.ServiceError("no key", "NOT_CONFIGURED")
    run("UPDATE articles SET dropbox_path = :p WHERE id = :i", p=path, i=aid)
    monkeypatch.setattr(aa, "identify_from_pdf_text", not_configured)
    assert client.post(f"{P}/articles/{aid}/identify-pmid").status_code == 503


def test_identify_from_pdf_text_uses_llm_pool(env, monkeypatch):
    _client, _ids, _dbx, aa = env
    monkeypatch.undo()                                   # the real identify_from_pdf_text
    from tools.prionvault.services import llm_pool
    for key in llm_pool._ENV_KEYS.values():
        monkeypatch.delenv(key, raising=False)
    with pytest.raises(aa.ServiceError) as e:
        aa.identify_from_pdf_text("some text")
    assert e.value.code == "NOT_CONFIGURED"
    monkeypatch.setenv("ANTHROPIC_API_KEY", "k")
    with pytest.raises(aa.ServiceError) as e:
        aa.identify_from_pdf_text("   ")
    assert e.value.code == "INVALID_INPUT"
    calls = {}

    def fake(**kw):
        calls.update(kw)
        return {"title": " A title ", "first_author_lastname": "", "year": "2002"}, {"provider": "anthropic"}
    monkeypatch.setattr(llm_pool, "call_llm_json_with_fallback", fake)
    assert aa.identify_from_pdf_text("PDF TEXT") == {"title": "A title", "first_author_lastname": None,
                                                    "year": None}
    assert calls["providers"] == ["anthropic", "openai", "gemini"] and "PDF TEXT" in calls["user"]


def test_metadata_shapes_from_resolver(env, monkeypatch):
    """fetch_by_doi / fetch_by_pmid give Node's metadata shape from metadata_resolver."""
    _client, _ids, _dbx, aa = env
    monkeypatch.undo()
    from tools.prionvault.ingestion import metadata_resolver as mr
    raw = {"author": [{"given": "Stanley B", "family": "Prusiner"}, {"name": "Prion Consortium"},
                      {"family": "Doe"}]}
    monkeypatch.setattr(mr, "crossref_by_doi", lambda doi: mr.Metadata(
        doi=doi, title="Novel <i>proteinaceous</i> particles", authors="Prusiner S.B.", journal="Science",
        year=1982, abstract=None, source="crossref", raw=raw))
    m = aa.fetch_by_doi("https://doi.org/10.1126/SCIENCE.6801762")
    assert m == {"title": "Novel proteinaceous particles", "authors": "Prusiner SB, Prion Consortium, Doe",
                 "year": 1982, "journal": "Science", "abstract": None, "doi": "10.1126/science.6801762",
                 "pubmed_id": None}
    monkeypatch.setattr(mr, "crossref_by_doi", lambda doi: None)
    with pytest.raises(aa.ServiceError) as e:
        aa.fetch_by_doi("10.1/none")
    assert e.value.code == "NOT_FOUND" and str(e.value) == "DOI not found: 10.1/none"
    with pytest.raises(aa.ServiceError) as e:
        aa.fetch_by_doi("")
    assert e.value.code == "INVALID_INPUT"

    monkeypatch.setattr(mr, "pubmed_by_pmid", lambda pmid: mr.Metadata(
        doi="10.1/X", pubmed_id=pmid, title="A title", authors="Smith J; Doe A", journal="J", year=2001,
        abstract="Abs", source="pubmed_pmid"))
    assert aa.fetch_by_pmid(" 42 ") == {"title": "A title", "authors": "Smith J, Doe A", "year": 2001,
                                         "journal": "J", "abstract": "Abs", "doi": "10.1/x", "pubmed_id": "42"}
    monkeypatch.setattr(mr, "pubmed_by_pmid", lambda pmid: None)
    with pytest.raises(aa.ServiceError) as e:
        aa.fetch_by_pmid("42")
    assert str(e.value) == "PubMed ID not found: 42"
    assert aa.dropbox_path({"id": "u-1", "year": None}) == f"{ROOT}/unknown/u-1.pdf"
    assert aa.dropbox_path({"doi": "10.1/a(b)", "year": 2000}) == f"{ROOT}/2000/10.1_a_b_.pdf"


def test_send_to_prionvault(env):
    client, _ids, dbx, _aa = env
    aid = add_article(doi="10.7/pv", year=2005)
    r = client.post(f"{P}/articles/{aid}/send-to-prionvault")
    assert r.status_code == 409
    assert r.get_json() == {"error": "PrionVault columns not yet migrated. Run the migration first."}

    run("ALTER TABLE articles ADD COLUMN pdf_md5 text, ADD COLUMN extraction_status text, "
        "ADD COLUMN source text")
    assert client.post(f"{P}/articles/{uuid.uuid4()}/send-to-prionvault").status_code == 404
    dbx.files.add(f"{ROOT}/2005/10.7_pv.pdf")
    r = client.post(f"{P}/articles/{aid}/send-to-prionvault")
    assert r.get_json() == {"ok": True, "in_prionvault": True, "queued": True, "pdf_linked": True}
    row = article_row(aid)
    assert (row["extraction_status"], row["source"], row["dropbox_path"]) == \
        ("pending", "prionread", f"{ROOT}/2005/10.7_pv.pdf")
    r = client.post(f"{P}/articles/{aid}/send-to-prionvault")
    assert r.get_json() == {"ok": True, "in_prionvault": True}


# ── admin article tools ─────────────────────────────────────────────────────

def test_analytics(env):
    client, ids, _dbx, _aa = env
    m = add_article(title="Milestone", year=2001, tags=["prions", "x"], is_milestone=True, priority=5)
    reg = add_article(title="Regular", year=2010, tags=["prions"])
    free = add_article(title="Unassigned", year=2010, priority=4)
    assign(ids["student"], m, "read")
    assign(ids["other"], m, "pending")
    assign(ids["student"], reg, "pending")
    rate(ids["student"], m, 5)
    rate(ids["student"], reg, 2)

    r = client.get(f"{P}/admin/articles/analytics")
    assert r.status_code == 200
    d = r.get_json()
    assert d["total_articles"] == 3 and d["total_milestones"] == 1
    assert d["articles_by_year"] == [{"year": 2010, "count": 2}, {"year": 2001, "count": 1}]
    assert d["articles_by_tag"][0] == {"tag": "prions", "count": 2}
    assert d["completion_rates"] == {"overall": 0.33, "milestones": 0.5, "regular": 0}
    assert d["avg_ratings"] == {"overall": 3.5, "milestones": 5.0, "regular": 2.0}
    assert d["unassigned_articles"] == [{"id": free, "title": "Unassigned", "authors": "Smith J, Doe A",
                                         "year": 2010, "is_milestone": False, "priority": 4}]
    assert d["underperforming_articles"] == [{"id": reg, "title": "Regular", "times_assigned": 1,
                                              "times_read": 0, "completion_rate": 0.0, "avg_rating": 2.0}]

    d = client.get(f"{P}/admin/articles/analytics?year=2001").get_json()
    assert d["total_articles"] == 1 and d["unassigned_articles"] == []
    assert d["completion_rates"] == {"overall": 0.5, "milestones": 0.5, "regular": 0}
    d = client.get(f"{P}/admin/articles/analytics?tag=x").get_json()
    assert d["total_articles"] == 1 and d["avg_ratings"]["regular"] is None


def test_assignments_matrix_and_assign_to_all(env):
    client, ids, _dbx, _aa = env
    a1, a2 = add_article(title="A1"), add_article(title="A2")
    today = datetime.date(2024, 5, 1)
    u1 = assign(ids["student"], a1, "read", read_date=today, summary_date=today)
    u2 = assign(ids["other"], a1, "read", read_date=today, summary_date=today, evaluation_date=today)

    d = client.get(f"{P}/admin/articles/assignments-matrix").get_json()
    assert d["students"] == [{"id": ids["other"], "name": "Other User"},
                             {"id": ids["student"], "name": "Student User"}]
    assert d["matrix"] == {a1: {ids["student"]: {"id": u1, "status": "summarized"},
                                ids["other"]: {"id": u2, "status": "evaluated"}}}

    r = client.post(f"{P}/admin/articles/{a1}/assign-to-all")
    assert r.status_code == 201 and r.get_json() == {"assigned_to": 0, "already_assigned": 2}
    assign(ids["student"], a2)
    r = client.post(f"{P}/admin/articles/{a2}/assign-to-all")
    assert r.status_code == 201 and r.get_json() == {"assigned_to": 1, "already_assigned": 1}
    rows = run("SELECT user_id, status::text AS status FROM user_articles WHERE article_id = :a", a=a2)
    assert {str(x["user_id"]) for x in rows} == {ids["student"], ids["other"]}
    assert {x["status"] for x in rows} == {"pending"}
    assert client.post(f"{P}/admin/articles/{uuid.uuid4()}/assign-to-all").status_code == 404

    run("DELETE FROM users WHERE role = 'student'")
    r = client.post(f"{P}/admin/articles/{a2}/assign-to-all")
    assert r.status_code == 200 and r.get_json() == {"assigned_to": 0}


def test_find_duplicates(env):
    client, _ids, _dbx, _aa = env
    day = lambda n: datetime.datetime(2024, 1, n, tzinfo=datetime.timezone.utc)   # noqa: E731
    a = add_article(title="Prion propagation in transgenic mice", doi="10.1/same", created_at=day(1))
    b = add_article(title="Completely different words", doi=None, pubmed_id="5", created_at=day(2))
    c = add_article(title="Prion propagation in transgenic mice!", doi="10.2/other", pubmed_id=None,
                    created_at=day(3))
    e = add_article(title="Yet another unrelated study title", pubmed_id=" 55", created_at=day(4))
    run("UPDATE articles SET doi = 'https://doi.org/10.1/SAME' WHERE id = :i", i=b)
    add_article(title="Prion propagation in transgenic mice and hamsters", created_at=day(5))   # 5/7 = 71%

    d = client.get(f"{P}/admin/articles/find-duplicates").get_json()
    assert d["total"] == 2 and len(d["pairs"]) == 2
    by = {(p["a"]["id"], p["b"]["id"]): p for p in d["pairs"]}
    assert by[(a, b)]["reasons"] == ["DOI idéntico"] and by[(a, b)]["score"] == 1
    assert by[(a, c)]["reasons"] == ["Título similar (100%)"]
    assert set(d["pairs"][0]["a"]) == {"id", "title", "authors", "year", "journal", "doi", "pubmed_id"}
    assert e not in {x for pair in by for x in pair}


def test_engagement(env):
    client, ids, _dbx, _aa = env
    aid = add_article(title="Engaging", tags=["t"], is_milestone=True)
    today = datetime.date.today()
    u1 = assign(ids["student"], aid, "evaluated", read_date=today)
    assign(ids["other"], aid, "pending")
    for score in (60, 90, None):
        run("INSERT INTO evaluations (user_article_id, questions, score) VALUES (:u, '[]', :s)", u=u1, s=score)
    rate(ids["student"], aid, 4, "nice")

    r = client.get(f"{P}/admin/articles/{aid}/engagement")
    assert r.status_code == 200
    d = r.get_json()
    assert d["article"] == {"id": aid, "title": "Engaging", "authors": "Smith J, Doe A", "year": 2020,
                            "is_milestone": True, "priority": 3, "tags": ["t"]}
    assert d["assignment_stats"] == {"total_assigned": 2, "total_read": 1, "total_evaluated": 1,
                                     "completion_rate": 0.5}
    assert d["ratings_distribution"] == {"5": 0, "4": 1, "3": 0, "2": 0, "1": 0}
    assert d["avg_evaluation_score"] == 75.0 and d["avg_time_to_read_days"] is not None
    by_user = {e["user"]["id"]: e for e in d["user_engagement"]}
    assert by_user[ids["student"]] == {
        "user": {"id": ids["student"], "name": "Student User", "photo_url": None}, "status": "evaluated",
        "read_date": today.isoformat(), "evaluation_score": 90.0, "rating": 4, "comment": "nice"}
    assert by_user[ids["other"]]["evaluation_score"] is None and by_user[ids["other"]]["rating"] is None
    assert by_user[ids["other"]]["read_date"] is None
    assert client.get(f"{P}/admin/articles/{uuid.uuid4()}/engagement").status_code == 404
    assert client.get(f"{P}/admin/articles/nope/engagement").status_code == 404


def test_backfill_status(env):
    client, ids, _dbx, _aa = env
    a1, a2 = add_article(title="A1"), add_article(title="A2")
    run("UPDATE articles SET pdf_pages = 4 WHERE id = :i", i=a1)
    day = datetime.date(2024, 3, 1)
    done = assign(ids["student"], a1, "read", read_date=day, summary_date=day, evaluation_date=day)
    half = assign(ids["other"], a1, "pending", summary_date=day)
    assign(ids["student"], a2, "pending")
    rate(ids["student"], a1, 5)

    r = client.post(f"{P}/admin/sync/backfill-status")
    assert r.status_code == 200
    assert r.get_json() == {"ok": True, "checked": 2, "fixed": 2, "bonus_awarded": 1}
    rows = {str(x["id"]): x for x in run("SELECT id, status::text AS status, read_date FROM user_articles")}
    assert rows[done]["status"] == "evaluated" and rows[done]["read_date"] == day
    assert rows[half]["status"] == "summarized" and rows[half]["read_date"] is not None
    credits = run("SELECT user_id, article_id, pages, minutes_earned FROM bonus_credits")
    assert len(credits) == 1 and str(credits[0]["user_id"]) == ids["student"]
    assert (credits[0]["pages"], credits[0]["minutes_earned"]) == (4, 20)
    # idempotent
    assert client.post(f"{P}/admin/sync/backfill-status").get_json() == \
        {"ok": True, "checked": 2, "fixed": 0, "bonus_awarded": 0}


def test_verify_pdfs(env):
    client, _ids, dbx, _aa = env
    ok = add_article(title="A ok", doi="10.1/ok", dropbox_path=f"{ROOT}/2020/10.1_ok.pdf")
    missing = add_article(title="B missing", dropbox_path=f"{ROOT}/2020/gone.pdf")
    linked = add_article(title="C linked", pubmed_id="88", year=2019)
    no_pdf = add_article(title="D none", doi="10.1/none")
    no_id = add_article(title="E noid")
    stale_fixed = add_article(title="F stale", doi="10.1/stale", dropbox_path="/Old/place.pdf")
    stale = add_article(title="G stale", dropbox_path="/Old/other.pdf")
    dbx.files.update({f"{ROOT}/2020/10.1_ok.pdf", f"{ROOT}/2019/PMID_88.pdf", f"{ROOT}/2020/10.1_stale.pdf"})

    r = client.post(f"{P}/admin/articles/verify-pdfs")
    assert r.status_code == 200
    d = r.get_json()
    status = {x["id"]: x["status"] for x in d["results"]}
    assert status == {ok: "ok", missing: "missing", linked: "linked", no_pdf: "no_pdf",
                      no_id: "no_identifier", stale_fixed: "stale_fixed", stale: "stale_path"}
    assert [x["title"] for x in d["results"]] == sorted(x["title"] for x in d["results"])
    assert d["summary"] == {"ok": 1, "missing": 1, "linked": 1, "stale_fixed": 1, "stale_path": 1,
                            "no_pdf": 1, "total": 7}
    fixed = next(x for x in d["results"] if x["id"] == stale_fixed)
    assert fixed["old_path"] == "/Old/place.pdf" and fixed["dropbox_path"] == f"{ROOT}/2020/10.1_stale.pdf"
    assert set(d["results"][0]) == {"id", "title", "doi", "pubmed_id", "status", "dropbox_path"}
    assert article_row(linked)["dropbox_path"] == f"{ROOT}/2019/PMID_88.pdf"
    assert article_row(stale_fixed)["dropbox_path"] == f"{ROOT}/2020/10.1_stale.pdf"
    assert article_row(missing)["dropbox_path"] == f"{ROOT}/2020/gone.pdf"


def test_export_word(env):
    client, _ids, _dbx, _aa = env
    docx = pytest.importorskip("docx")
    long_abstract = " ".join(f"w{i}" for i in range(80))
    a1 = add_article(title="Zeta paper", journal="Nature", year=2001, abstract=long_abstract)
    a2 = add_article(title="Alpha paper", authors=None, journal=None, year=None)

    r = client.post(f"{P}/admin/articles/export-word", json={})
    assert r.status_code == 400 and r.get_json() == {"error": "No articles provided"}
    r = client.post(f"{P}/admin/articles/export-word", json={"articleIds": [str(uuid.uuid4())]})
    assert r.status_code == 400

    r = client.post(f"{P}/admin/articles/export-word", json={"articleIds": [a1, a2]})
    assert r.status_code == 200
    assert r.headers["Content-Type"] == \
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
    stamp = datetime.datetime.utcnow().strftime("%Y-%m-%d")
    assert r.headers["Content-Disposition"] == f'attachment; filename="seleccion_articulos_{stamp}.docx"'
    doc = docx.Document(io.BytesIO(r.data))
    assert doc.paragraphs[0].text == "Selección de artículos"
    assert doc.paragraphs[1].text == "2 artículos — marca los que seleccionas y devuelve el documento"
    table = doc.tables[0]
    assert len(table.rows) == 2 and len(table.columns) == 2
    assert table.rows[0].cells[0].text == "☐"
    first = [p.text for p in table.rows[0].cells[1].paragraphs]
    assert first[:3] == ["Zeta paper", "Smith J, Doe A", "Nature · 2001"]          # the order asked for
    assert first[3].endswith("w59…") and len(first[3].split()) == 60
    assert [p.text for p in table.rows[1].cells[1].paragraphs] == ["Alpha paper"]

    # legacy body: full article objects
    r = client.post(f"{P}/admin/articles/export-word",
                    json={"articles": [{"title": "", "authors": ["A B", "C D"], "year": 1999}]})
    doc = docx.Document(io.BytesIO(r.data))
    assert doc.paragraphs[1].text.startswith("1 artículo —")
    assert [p.text for p in doc.tables[0].rows[0].cells[1].paragraphs] == ["(Sin título)", "A B, C D", "1999"]


# ── Journal Club ────────────────────────────────────────────────────────────

_JC_SCHEMA = """
CREATE TABLE prionvault_jc_presentation (
    id UUID PRIMARY KEY, article_id UUID NOT NULL REFERENCES articles(id) ON DELETE CASCADE,
    presented_at DATE NOT NULL, presenter_name TEXT NOT NULL,
    presenter_id UUID REFERENCES users(id) ON DELETE SET NULL,
    created_by UUID REFERENCES users(id) ON DELETE SET NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(), updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW());
CREATE TABLE prionvault_jc_file (
    id UUID PRIMARY KEY,
    presentation_id UUID NOT NULL REFERENCES prionvault_jc_presentation(id) ON DELETE CASCADE,
    filename TEXT NOT NULL, dropbox_path TEXT NOT NULL, size_bytes BIGINT,
    kind VARCHAR(20) NOT NULL DEFAULT 'pptx', uploaded_at TIMESTAMPTZ NOT NULL DEFAULT NOW());
"""


def test_jc_routes(env, monkeypatch):
    client, ids, _dbx, aa = env
    from tools.prionread.native import jc_api
    run("DROP TABLE IF EXISTS prionvault_jc_file, prionvault_jc_presentation CASCADE")
    monkeypatch.setattr(jc_api, "_tables_ready", None)
    aid = add_article()
    student = student_client(ids)

    # PrionVault's tables are not there: empty list / 404, never a 500
    assert student.get(f"{P}/articles/{aid}/jc").get_json() == {"items": []}
    r = student.get(f"{P}/jc/files/{uuid.uuid4()}/url")
    assert r.status_code == 404 and r.get_json() == {"error": "JC not available"}

    for stmt in _JC_SCHEMA.split(";"):
        if stmt.strip():
            run(stmt)
    monkeypatch.setattr(jc_api, "_tables_ready", None)
    assert student.get(f"{P}/articles/{aid}/jc").get_json() == {"items": []}

    p_old, p_new, f1, f2 = (str(uuid.uuid4()) for _ in range(4))
    ts = datetime.datetime(2024, 2, 2, 10, 0, tzinfo=datetime.timezone.utc)
    for pid, day, who in ((p_old, datetime.date(2023, 1, 10), "Ana"), (p_new, datetime.date(2024, 2, 1), "Luis")):
        run("INSERT INTO prionvault_jc_presentation (id, article_id, presented_at, presenter_name, created_at) "
            "VALUES (:i, :a, :d, :n, :t)", i=pid, a=aid, d=day, n=who, t=ts)
    run("INSERT INTO prionvault_jc_file (id, presentation_id, filename, dropbox_path, size_bytes, kind, "
        "uploaded_at) VALUES (:i, :p, 'late.pdf', '/jc/late.pdf', NULL, 'pdf', :t)",
        i=f2, p=p_new, t=ts + datetime.timedelta(hours=1))
    run("INSERT INTO prionvault_jc_file (id, presentation_id, filename, dropbox_path, size_bytes, kind, "
        "uploaded_at) VALUES (:i, :p, 'slides.pptx', '/jc/slides.pptx', 2048, 'pptx', :t)",
        i=f1, p=p_new, t=ts)

    r = student.get(f"{P}/articles/{aid}/jc")
    assert r.status_code == 200
    assert r.get_json() == {"items": [
        {"id": p_new, "presented_at": "2024-02-01", "presenter_name": "Luis",
         "created_at": "2024-02-02T10:00:00.000Z", "files": [
             {"id": f1, "filename": "slides.pptx", "size_bytes": 2048, "kind": "pptx",
              "uploaded_at": "2024-02-02T10:00:00.000Z"},
             {"id": f2, "filename": "late.pdf", "size_bytes": None, "kind": "pdf",
              "uploaded_at": "2024-02-02T11:00:00.000Z"}]},
        {"id": p_old, "presented_at": "2023-01-10", "presenter_name": "Ana",
         "created_at": "2024-02-02T10:00:00.000Z", "files": []}]}
    assert student.get(f"{P}/articles/{uuid.uuid4()}/jc").get_json() == {"items": []}

    r = student.get(f"{P}/jc/files/{f1}/url")
    assert r.status_code == 200 and r.get_json() == {"url": "https://dl.example/slides.pptx"}
    r = student.get(f"{P}/jc/files/{uuid.uuid4()}/url")
    assert r.status_code == 404 and r.get_json() == {"error": "File not found"}

    def down(path):
        raise aa.ServiceError("Dropbox error: boom", "UPSTREAM_ERROR")
    monkeypatch.setattr(aa, "dbx_link", down)
    r = student.get(f"{P}/jc/files/{f1}/url")
    assert r.status_code == 502 and r.get_json() == {"error": "Dropbox unavailable"}
    run("DROP TABLE prionvault_jc_file, prionvault_jc_presentation CASCADE")
