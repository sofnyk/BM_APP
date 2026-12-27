from fastapi import FastAPI, Depends, File, Form, Header, HTTPException, Request, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, PlainTextResponse, HTMLResponse, Response, JSONResponse, StreamingResponse
import hashlib, hmac, html, json, logging, re, secrets, time
from typing import Optional
from pydantic import BaseModel
import psycopg2
from psycopg2.extras import RealDictCursor
import urllib.parse
import urllib.request
import urllib.error
import os

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

app = FastAPI()

app.add_middleware(
    CORSMiddleware,
    allow_origins=["https://psifiobook.onrender.com", "http://localhost:8000", "http://127.0.0.1:8000"],
    allow_methods=["GET", "POST"],
    allow_headers=["Content-Type", "Authorization", "X-Admin-Token"],
)

# Secrets come from environment variables only (Render -> Environment).
# Strip whitespace: values pasted into Render can carry a trailing space or
# newline, which silently breaks DB/R2 auth ("PDF not available").
DB_URL = os.environ.get("DB_URL", "").strip()
ADMIN_TOKEN = os.environ.get("ADMIN_TOKEN", "").strip()
# Dedicated secret preferred; ADMIN_TOKEN (already set on Render) is the fallback
# so premium links keep working until PDF_TOKEN_SECRET is added.
PDF_TOKEN_SECRET = os.environ.get("PDF_TOKEN_SECRET", "").strip() or ADMIN_TOKEN
PDF_TOKEN_TTL = int(os.environ.get("PDF_TOKEN_TTL_SECONDS", "3600"))
SUPABASE_URL = os.environ.get("SUPABASE_URL", "https://kfaodzjcdtmwwxwyzasq.supabase.co").strip().rstrip("/")
# Admin identity is verified server-side from the Supabase JWT (never trusted
# from the client). Extra admins can live in the public.admins table.
ADMIN_EMAIL = os.environ.get("ADMIN_EMAIL", "sofoklisnyk@gmail.com").strip().lower()
# Public anon key (same as in index.html); only used to verify user JWTs.
SUPABASE_ANON_KEY = os.environ.get("SUPABASE_ANON_KEY", "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJpc3MiOiJzdXBhYmFzZSIsInJlZiI6ImtmYW9kempjZHRtd3d4d3l6YXNxIiwicm9sZSI6ImFub24iLCJpYXQiOjE3NzczNTUyOTQsImV4cCI6MjA5MjkzMTI5NH0.YhmIdxKx51KgCiYRaSlSlgVhoM8EAM3qdKBHlBnx1s8").strip()

def _conn():
    if not DB_URL:
        raise RuntimeError("DB_URL environment variable is not set")
    return psycopg2.connect(DB_URL)

def require_admin(x_admin_token: Optional[str] = Header(default=None)):
    # Fail closed: without ADMIN_TOKEN set, legacy admin endpoints stay locked.
    if not ADMIN_TOKEN:
        raise HTTPException(status_code=503, detail="Admin access is not configured")
    if not x_admin_token or not secrets.compare_digest(x_admin_token, ADMIN_TOKEN):
        raise HTTPException(status_code=401, detail="Unauthorized")
SUPABASE_STORAGE_URL = "https://pub-fba8694ecb8b4b62b4b01308c630548c.r2.dev"
# Private R2 (preferred): set all four in Render -> Environment, then the
# bucket public access can be disabled. While any is missing we fall back
# to the public r2.dev URL so nothing breaks during the transition.
R2_ACCOUNT_ID = os.environ.get("R2_ACCOUNT_ID", "").strip()
R2_ACCESS_KEY_ID = os.environ.get("R2_ACCESS_KEY_ID", "").strip()
R2_SECRET_ACCESS_KEY = os.environ.get("R2_SECRET_ACCESS_KEY", "").strip()
R2_BUCKET = os.environ.get("R2_BUCKET", "").strip()
_r2_client = None
def _r2():
    global _r2_client
    if not (R2_ACCOUNT_ID and R2_ACCESS_KEY_ID and R2_SECRET_ACCESS_KEY and R2_BUCKET):
        return None
    if _r2_client is None:
        import boto3
        from botocore.config import Config
        _r2_client = boto3.client(
            "s3",
            endpoint_url=f"https://{R2_ACCOUNT_ID}.r2.cloudflarestorage.com",
            aws_access_key_id=R2_ACCESS_KEY_ID,
            aws_secret_access_key=R2_SECRET_ACCESS_KEY,
            region_name="auto",
            config=Config(signature_version="s3v4", retries={"max_attempts": 2}),
        )
    return _r2_client

def _auth_email(authorization: Optional[str]) -> Optional[str]:
    """Verify the Supabase JWT server-side; return its email. Fail closed."""
    if not authorization or not authorization.lower().startswith("bearer "):
        return None
    token = authorization[7:].strip()
    if not token:
        return None
    req = urllib.request.Request(
        f"{SUPABASE_URL}/auth/v1/user",
        headers={"apikey": SUPABASE_ANON_KEY, "Authorization": f"Bearer {token}"},
    )
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            if resp.status != 200:
                return None
            user = json.loads(resp.read().decode("utf-8"))
        email = str(user.get("email") or "").strip().lower()
        return email or None
    except Exception:
        return None

def _is_logged_in(authorization: Optional[str]) -> bool:
    return _auth_email(authorization) is not None

def _is_admin_email(email: Optional[str]) -> bool:
    if not email:
        return False
    if ADMIN_EMAIL and email == ADMIN_EMAIL:
        return True
    # Additional admins from public.admins; any DB problem fails closed.
    conn = None
    try:
        conn = _conn()
        cursor = conn.cursor()
        cursor.execute("SELECT 1 FROM admins WHERE lower(email) = %s LIMIT 1", (email,))
        found = cursor.fetchone() is not None
        cursor.close()
        return found
    except Exception:
        logger.exception("admin lookup failed")
        return False
    finally:
        if conn is not None:
            conn.close()

def _pdf_signature(filename: str, exp: int) -> str:
    return hmac.new(
        PDF_TOKEN_SECRET.encode(), f"{filename}\n{exp}".encode(), hashlib.sha256
    ).hexdigest()

def _signed_pdf_url(filename: str) -> str:
    exp = int(time.time()) + PDF_TOKEN_TTL
    sig = _pdf_signature(filename, exp)
    return f"/pdf/{urllib.parse.quote(filename)}?exp={exp}&sig={sig}"

def _filename_from_file_key(entry: str) -> str:
    entry = entry.strip()
    if entry.startswith("http"):
        # Legacy full URL: keep only the file name, serve via our proxy.
        return urllib.parse.unquote(urllib.parse.urlparse(entry).path.rsplit("/", 1)[-1])
    return entry




class LinkRequest(BaseModel):
    book_id: int
    file_keys: list[str]

class NewBook(BaseModel):
    title: str
    author_publisher: str = ""
    publication_year: str = ""

@app.get("/")
def serve_home():
    return FileResponse("index.html")

SITE="https://psifiobook.onrender.com"
@app.get("/robots.txt")
def serve_robots():
    return PlainTextResponse(f"User-agent: *\nAllow: /\nSitemap: {SITE}/sitemap.xml\n")
@app.get("/favicon.ico")
def favicon(): return FileResponse("favicon.ico")
@app.get("/og-image.svg")
def og(): return FileResponse("og-image.svg", media_type="image/svg+xml")
def _books():
    conn=_conn(); c=conn.cursor(cursor_factory=RealDictCursor)
    c.execute("SELECT id,title,author_publisher,publication_year,is_free FROM books WHERE file_key IS NOT NULL ORDER BY id")
    r=c.fetchall(); c.close(); conn.close(); return r
@app.get("/sitemap.xml")
def sitemap():
    try: books=_books()
    except Exception: books=[]
    urls=[f"<url><loc>{SITE}/</loc></url>"]+[f"<url><loc>{SITE}/book/{b['id']}</loc></url>" for b in books if b.get('is_free')]
    return Response('<?xml version="1.0" encoding="UTF-8"?><urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'+''.join(urls)+'</urlset>',media_type="application/xml")
@app.get("/book/{book_id}", response_class=HTMLResponse)
def book_page(book_id:int):
    try:
        conn=_conn(); c=conn.cursor(cursor_factory=RealDictCursor)
        c.execute("SELECT id,title,author_publisher,publication_year,is_free FROM books WHERE id=%s",(book_id,)); b=c.fetchone(); c.close(); conn.close()
        if not b: return HTMLResponse("<h1>Δεν βρέθηκε</h1>",status_code=404)
        t=html.escape(str(b['title'] or '')); a=html.escape(str(b['author_publisher'] or '')); y=html.escape(str(b['publication_year'] or ''))
        desc=f"{t} {a} {y} – Ψηφιακό Αναλόγιο, βιβλιοθήκη Βυζαντινής Μουσικής."
        ld=json.dumps({"@context":"https://schema.org","@type":"Book","name":b['title'],"author":b['author_publisher'],"datePublished":str(b['publication_year'] or ''),"url":f"{SITE}/book/{book_id}"},ensure_ascii=False)
        return f"""<!DOCTYPE html><html lang=el><head><meta charset=utf-8><meta name=viewport content='width=device-width,initial-scale=1'><title>{t} | Ψηφιακό Αναλόγιο</title><meta name=description content='{html.escape(desc)}'><link rel=canonical href='{SITE}/book/{book_id}'><link rel=icon href=/favicon.ico><meta property='og:type' content=book><meta property='og:site_name' content='Ψηφιακό Αναλόγιο'><meta property='og:title' content='{t}'><meta property='og:description' content='{html.escape(desc)}'><meta property='og:url' content='{SITE}/book/{book_id}'><meta property='og:image' content='{SITE}/og-image.svg'><meta name='twitter:card' content=summary_large_image><script type='application/ld+json'>{ld}</script></head><body><main><h1>{t}</h1><p>{a} {y}</p><p><a href='/'>Ψηφιακό Αναλόγιο</a></p></main></body></html>"""

    except Exception:
        logger.exception("book_page failed")
        return HTMLResponse("<h1>Εσωτερικό σφάλμα</h1>", status_code=500)

@app.get("/search")
def search_books(q: str = "", free_only: bool = False, authorization: Optional[str] = Header(default=None)):
    # free_only from the client is IGNORED: access is decided server-side
    # from the verified Supabase JWT. Anonymous => free books only.
    try:
        logged_in = _is_logged_in(authorization)
        conn = _conn()
        cursor = conn.cursor(cursor_factory=RealDictCursor)
        query = """
            SELECT id, title, author_publisher, publication_year, is_free, file_key
            FROM books
            WHERE (title ILIKE %s OR author_publisher ILIKE %s)
            AND file_key IS NOT NULL
        """
        if not logged_in:
            query += " AND is_free = TRUE"
        query += " ORDER BY title ASC;"
        search_val = f"%{q}%"
        cursor.execute(query, (search_val, search_val))
        books = cursor.fetchall()
        for book in books:
            files = [_filename_from_file_key(f) for f in book.pop('file_key').split(', ')]
            # Only signed, expiring proxy URLs leave the server:
            # no direct R2 links, no raw file_key.
            book['pdf_urls'] = [_signed_pdf_url(f) for f in files if f]
        cursor.close()
        conn.close()
        return {"status": "success", "data": books}
    except Exception:
        logger.exception("request failed")
        return JSONResponse(status_code=500, content={"status": "error", "message": "Εσωτερικό σφάλμα διακομιστή."})

@app.get("/pdf/{filename}")
def serve_pdf(filename: str, request: Request, exp: int = 0, sig: str = "", download: int = 0):
    # Premium (and free) PDFs are only served with a valid, unexpired
    # HMAC token issued by /search after the access check above.
    if not PDF_TOKEN_SECRET:
        raise HTTPException(status_code=503, detail="PDF access is not configured")
    if "/" in filename or "\\" in filename or filename in ("", ".", ".."):
        raise HTTPException(status_code=404, detail="Not found")
    if exp < int(time.time()) or not sig or not secrets.compare_digest(sig, _pdf_signature(filename, exp)):
        raise HTTPException(status_code=403, detail="Invalid or expired link")
    range_header = request.headers.get("range")
    # Only forward a single well-formed byte range to R2. Anything else
    # (multi-range, malformed) is ignored and the full PDF is served,
    # instead of R2 answering InvalidRange -> "PDF not available".
    if range_header and not re.fullmatch(r"bytes=(\d+-\d*|-\d+)", range_header.strip()):
        range_header = None
    upstream = None; status = 200; length = None; content_range = None
    client = None
    try:
        client = _r2()
    except Exception:
        logger.exception("r2 client init failed; falling back to public URL")
    if client is not None:
        # Private bucket via S3 API; no public URL involved.
        kwargs = {"Bucket": R2_BUCKET, "Key": filename}
        if range_header:
            kwargs["Range"] = range_header
        try:
            obj = client.get_object(**kwargs)
        except Exception as e:
            resp = getattr(e, "response", {}) or {}
            code = str(resp.get("Error", {}).get("Code", ""))
            http_status = resp.get("ResponseMetadata", {}).get("HTTPStatusCode")
            if code in ("InvalidRange", "416") and range_header:
                # Viewer asked past EOF (stale length): retry once without
                # Range and serve the whole PDF rather than failing.
                logger.warning("r2 InvalidRange for %s (%s); retrying full object", filename, range_header)
                try:
                    obj = client.get_object(Bucket=R2_BUCKET, Key=filename)
                except Exception:
                    logger.exception("r2 get_object retry failed")
                    raise HTTPException(status_code=502, detail="PDF not available")
            elif code in ("NoSuchKey", "404"):
                logger.warning("r2 NoSuchKey: bucket=%s key=%s", R2_BUCKET, filename)
                raise HTTPException(status_code=404, detail="PDF not available")
            else:
                # e.g. AccessDenied / SignatureDoesNotMatch / InvalidAccessKeyId:
                # log the code (never the keys) so Render logs name the cause.
                logger.exception("r2 get_object failed code=%s http=%s bucket=%s key=%s",
                                 code, http_status, R2_BUCKET, filename)
                raise HTTPException(status_code=502, detail="PDF not available")
        upstream = obj["Body"]
        status = obj.get("ResponseMetadata", {}).get("HTTPStatusCode", 200)
        length = obj.get("ContentLength")
        content_range = obj.get("ContentRange")
    else:
        # Fallback while R2_* env keys are not set yet: public r2.dev URL.
        upstream_url = f"{SUPABASE_STORAGE_URL}/{urllib.parse.quote(filename)}"
        headers = {"User-Agent": "psifiobook-proxy"}
        if range_header:
            headers["Range"] = range_header
        req = urllib.request.Request(upstream_url, headers=headers)
        try:
            upstream = urllib.request.urlopen(req, timeout=30)
        except urllib.error.HTTPError as e:
            if e.code == 416 and range_header:
                # Same InvalidRange guard as the private-R2 path.
                req = urllib.request.Request(upstream_url, headers={"User-Agent": "psifiobook-proxy"})
                try:
                    upstream = urllib.request.urlopen(req, timeout=30)
                except Exception:
                    logger.exception("pdf upstream retry failed")
                    raise HTTPException(status_code=502, detail="PDF not available")
            else:
                raise HTTPException(status_code=e.code if e.code == 404 else 502, detail="PDF not available")
        except Exception:
            logger.exception("pdf upstream failed")
            raise HTTPException(status_code=502, detail="PDF not available")
        status = upstream.status
        length = upstream.headers.get("Content-Length")
        content_range = upstream.headers.get("Content-Range")
    disposition = "attachment" if download else "inline"
    resp_headers = {
        "Content-Disposition": f"{disposition}; filename*=UTF-8''{urllib.parse.quote(filename)}",
        "Cache-Control": "private, no-store",
        "X-Content-Type-Options": "nosniff",
        "Accept-Ranges": "bytes",
    }
    if length is not None:
        resp_headers["Content-Length"] = str(length)
    if content_range:
        resp_headers["Content-Range"] = content_range
    def stream():
        try:
            while True:
                chunk = upstream.read(65536)
                if not chunk:
                    break
                yield chunk
        finally:
            upstream.close()
    return StreamingResponse(stream(), status_code=status,
                             media_type="application/pdf", headers=resp_headers)

# ======== ADMIN UPLOAD: PDF -> private R2, books.file_key ========
MAX_UPLOAD_FILES = 10
MAX_UPLOAD_BYTES = 300 * 1024 * 1024  # per PDF

def _safe_pdf_key(filename: str) -> str:
    """Keep the (Greek) file name, but make it safe as an R2 key and as one
    entry of the comma-separated books.file_key column."""
    name = (filename or "").replace("\\", "/").rsplit("/", 1)[-1].strip()
    name = re.sub(r"[\x00-\x1f\x7f]", "", name)
    # ', ' is the file_key separator and '/' breaks /pdf/{filename}.
    name = name.replace(",", " ").replace("/", " ")
    name = re.sub(r"\s+", " ", name).strip(" .")
    if not name.lower().endswith(".pdf"):
        raise HTTPException(status_code=400, detail="Μόνο αρχεία PDF.")
    stem = name[:-4].strip(" .")
    if not stem:
        raise HTTPException(status_code=400, detail="Μη έγκυρο όνομα αρχείου PDF.")
    return f"{stem[:180]}.pdf"

def _unique_r2_key(client, key: str, used: set) -> str:
    stem, dot, ext = key.rpartition(".")
    candidate, n = key, 2
    while True:
        if candidate not in used:
            try:
                client.head_object(Bucket=R2_BUCKET, Key=candidate)
            except Exception as e:
                code = str(getattr(e, "response", {}).get("Error", {}).get("Code", ""))
                if code in ("404", "NoSuchKey", "NotFound"):
                    used.add(candidate)
                    return candidate
                raise
        candidate = f"{stem} ({n}).{ext}"
        n += 1

def _delete_r2_quietly(client, keys) -> None:
    for key in keys:
        try:
            client.delete_object(Bucket=R2_BUCKET, Key=key)
        except Exception:
            logger.exception("r2 cleanup failed for %s", key)

@app.post("/admin/upload-book")
def admin_upload_book(
    title: str = Form(...),
    author_publisher: str = Form(""),
    publication_year: str = Form(""),
    is_free: bool = Form(False),
    files: list[UploadFile] = File(...),
    authorization: Optional[str] = Header(default=None),
):
    # 1) Admin only, identity from the verified JWT (not the client).
    if not _is_admin_email(_auth_email(authorization)):
        raise HTTPException(status_code=403, detail="Μόνο για διαχειριστή.")
    # 2) Validate everything before touching R2 or the DB.
    title = title.strip()
    author_publisher = author_publisher.strip()
    if not title or len(title) > 300 or len(author_publisher) > 300:
        raise HTTPException(status_code=400, detail="Μη έγκυρος τίτλος ή δημιουργός.")
    year = None
    if publication_year.strip():
        try:
            year = int(publication_year)
        except ValueError:
            raise HTTPException(status_code=400, detail="Μη έγκυρη χρονολογία.")
        if year <= 0 or year > 2100:
            raise HTTPException(status_code=400, detail="Μη έγκυρη χρονολογία.")
    if not files or len(files) > MAX_UPLOAD_FILES:
        raise HTTPException(status_code=400, detail="Επιλέξτε 1 έως 10 αρχεία PDF.")
    keys = [_safe_pdf_key(f.filename or "") for f in files]
    for f in files:
        f.file.seek(0, 2)
        size = f.file.tell()
        f.file.seek(0)
        if size == 0 or size > MAX_UPLOAD_BYTES:
            raise HTTPException(status_code=400, detail="Μη έγκυρο μέγεθος αρχείου PDF.")
        if f.file.read(5) != b"%PDF-":
            raise HTTPException(status_code=400, detail="Το αρχείο δεν είναι PDF.")
        f.file.seek(0)
    # 3) R2 must be configured; the token also needs Object Write.
    try:
        client = _r2()
    except Exception:
        logger.exception("r2 client init failed")
        client = None
    if client is None:
        raise HTTPException(status_code=503, detail="Το R2 δεν είναι ρυθμισμένο.")
    # 4) Upload first; on any failure remove this request's objects so no
    #    orphan files or half-saved books are left behind.
    uploaded, used = [], set()
    try:
        final_keys = []
        for f, key in zip(files, keys):
            final_key = _unique_r2_key(client, key, used)
            client.upload_fileobj(
                f.file, R2_BUCKET, final_key,
                ExtraArgs={"ContentType": "application/pdf"},
            )
            uploaded.append(final_key)
            final_keys.append(final_key)
    except HTTPException:
        _delete_r2_quietly(client, uploaded)
        raise
    except Exception:
        logger.exception("r2 upload failed")
        _delete_r2_quietly(client, uploaded)
        raise HTTPException(status_code=502, detail="Αποτυχία ανεβάσματος στο R2.")
    # 5) Only now save the book, pointing file_key at the R2 objects.
    conn = None
    try:
        conn = _conn()
        cursor = conn.cursor()
        cursor.execute(
            "INSERT INTO books (title, author_publisher, publication_year, is_free, file_key) "
            "VALUES (%s, %s, %s, %s, %s) RETURNING id",
            (title, author_publisher, year, is_free, ", ".join(final_keys)),
        )
        book_id = cursor.fetchone()[0]
        conn.commit()
        cursor.close()
    except Exception:
        logger.exception("admin upload db insert failed")
        if conn is not None:
            conn.rollback()
        _delete_r2_quietly(client, uploaded)
        raise HTTPException(status_code=500, detail="Αποτυχία αποθήκευσης βιβλίου.")
    finally:
        if conn is not None:
            conn.close()
    return {"status": "success", "id": book_id, "files": final_keys}

@app.get("/books", dependencies=[Depends(require_admin)])
def get_all_books():
    try:
        conn = _conn()
        cursor = conn.cursor(cursor_factory=RealDictCursor)
        cursor.execute("SELECT * FROM books WHERE file_key IS NULL OR file_key = '' ORDER BY id ASC;")
        books = cursor.fetchall()
        cursor.close()
        conn.close()
        return {"status": "success", "total_books": len(books), "data": books}
    except Exception:
        logger.exception("request failed")
        return JSONResponse(status_code=500, content={"status": "error", "message": "Εσωτερικό σφάλμα διακομιστή."})

@app.post("/books", dependencies=[Depends(require_admin)])
def create_book(book: NewBook):
    try:
        conn = _conn()
        cursor = conn.cursor()
        cursor.execute(
            "INSERT INTO books (title, author_publisher, publication_year) VALUES (%s, %s, %s)",
            (book.title, book.author_publisher, book.publication_year)
        )
        conn.commit()
        cursor.close()
        conn.close()
        return {"status": "success", "message": "Προστέθηκε επιτυχώς"}
    except Exception:
        logger.exception("request failed")
        return JSONResponse(status_code=500, content={"status": "error", "message": "Εσωτερικό σφάλμα διακομιστή."})

@app.get("/files", dependencies=[Depends(require_admin)])
def get_local_files():
    try:
        folder = 'db_pdf'
        if not os.path.exists(folder):
            return {"status": "error", "message": "Ο φάκελος db_pdf δεν βρέθηκε."}
        
        all_physical_files = [f for f in os.listdir(folder) if f.lower().endswith('.pdf')]
        conn = _conn()
        cursor = conn.cursor()
        cursor.execute("SELECT file_key FROM books WHERE file_key IS NOT NULL AND file_key != '';")
        rows = cursor.fetchall()
        
        used_files = set()
        for row in rows:
            if row[0]:
                names = [name.strip() for name in row[0].split(', ')]
                used_files.update(names)
        
        cursor.close()
        conn.close()

        available_files = [f for f in all_physical_files if f not in used_files]
        return {"status": "success", "total_files": len(available_files), "data": sorted(available_files)}
    except Exception:
        logger.exception("request failed")
        return JSONResponse(status_code=500, content={"status": "error", "message": "Εσωτερικό σφάλμα διακομιστή."})

@app.post("/link", dependencies=[Depends(require_admin)])
def link_file_to_book(req: LinkRequest):
    try:
        joined_files = ", ".join(req.file_keys)
        conn = _conn()
        cursor = conn.cursor()
        cursor.execute("UPDATE books SET file_key = %s WHERE id = %s", (joined_files, req.book_id))
        conn.commit()
        cursor.close()
        conn.close()
        return {"status": "success", "message": "Συνδέθηκε!"}
    except Exception:
        logger.exception("request failed")
        return JSONResponse(status_code=500, content={"status": "error", "message": "Εσωτερικό σφάλμα διακομιστή."})