from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, PlainTextResponse, HTMLResponse, Response
import html, json
from pydantic import BaseModel
import psycopg2
from psycopg2.extras import RealDictCursor
import urllib.parse
import os

app = FastAPI()

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

# --- Η ΝΕΑ ΣΟΥ ΒΑΣΗ ΣΤΟ CLOUD (Supabase) ---
DB_URL = "postgresql://postgres.kfaodzjcdtmwwxwyzasq:SupaSofos02%23@aws-1-eu-central-1.pooler.supabase.com:6543/postgres"
SUPABASE_STORAGE_URL = "https://pub-fba8694ecb8b4b62b4b01308c630548c.r2.dev"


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
    conn=psycopg2.connect(DB_URL); c=conn.cursor(cursor_factory=RealDictCursor)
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
    conn=psycopg2.connect(DB_URL); c=conn.cursor(cursor_factory=RealDictCursor)
    c.execute("SELECT id,title,author_publisher,publication_year,is_free FROM books WHERE id=%s",(book_id,)); b=c.fetchone(); c.close(); conn.close()
    if not b: return HTMLResponse("<h1>Δεν βρέθηκε</h1>",status_code=404)
    t=html.escape(str(b['title'] or '')); a=html.escape(str(b['author_publisher'] or '')); y=html.escape(str(b['publication_year'] or ''))
    desc=f"{t} {a} {y} – Ψηφιακό Αναλόγιο, βιβλιοθήκη Βυζαντινής Μουσικής."
    ld=json.dumps({"@context":"https://schema.org","@type":"Book","name":b['title'],"author":b['author_publisher'],"datePublished":str(b['publication_year'] or ''),"url":f"{SITE}/book/{book_id}"},ensure_ascii=False)
    return f"""<!DOCTYPE html><html lang=el><head><meta charset=utf-8><meta name=viewport content='width=device-width,initial-scale=1'><title>{t} | Ψηφιακό Αναλόγιο</title><meta name=description content='{html.escape(desc)}'><link rel=canonical href='{SITE}/book/{book_id}'><link rel=icon href=/favicon.ico><meta property='og:type' content=book><meta property='og:site_name' content='Ψηφιακό Αναλόγιο'><meta property='og:title' content='{t}'><meta property='og:description' content='{html.escape(desc)}'><meta property='og:url' content='{SITE}/book/{book_id}'><meta property='og:image' content='{SITE}/og-image.svg'><meta name='twitter:card' content=summary_large_image><script type='application/ld+json'>{ld}</script></head><body><main><h1>{t}</h1><p>{a} {y}</p><p><a href='/'>Ψηφιακό Αναλόγιο</a></p></main></body></html>"""

@app.get("/search")
def search_books(q: str = "", free_only: bool = False):
    try:
        conn = psycopg2.connect(DB_URL)
        cursor = conn.cursor(cursor_factory=RealDictCursor)
        
        # Το βασικό μας ερώτημα
        query = """
            SELECT * FROM books 
            WHERE (title ILIKE %s OR author_publisher ILIKE %s)
            AND file_key IS NOT NULL
        """
        
        # Αν κάποιος δεν είναι συνδεδεμένος, του δείχνουμε ΜΟΝΟ τα δωρεάν
        if free_only:
            query += " AND is_free = TRUE"
            
        # Βάζουμε την ταξινόμηση στο τέλος
        query += " ORDER BY title ASC;"
        
        search_val = f"%{q}%"
        cursor.execute(query, (search_val, search_val))
        books = cursor.fetchall()
        
        for book in books:
            files = book['file_key'].split(', ')
            clean_urls = []
            for f in files:
                f = f.strip()
                # Αν το όνομα του αρχείου είναι ήδη ολόκληρο link (Supabase), το κρατάμε ως έχει
                if f.startswith('http'):
                    clean_urls.append(f)
                else:
                    # Αλλιώς, φτιάχνουμε το νέο σωστό link του Supabase
                    clean_urls.append(f"{SUPABASE_STORAGE_URL}/{urllib.parse.quote(f)}")
                    
            book['pdf_urls'] = clean_urls
            
        cursor.close()
        conn.close()
        return {"status": "success", "data": books}
    except Exception as e:
        return {"status": "error", "message": str(e)}

@app.get("/books")
def get_all_books():
    try:
        conn = psycopg2.connect(DB_URL)
        cursor = conn.cursor(cursor_factory=RealDictCursor)
        cursor.execute("SELECT * FROM books WHERE file_key IS NULL OR file_key = '' ORDER BY id ASC;")
        books = cursor.fetchall()
        cursor.close()
        conn.close()
        return {"status": "success", "total_books": len(books), "data": books}
    except Exception as e:
        return {"status": "error", "message": str(e)}

@app.post("/books")
def create_book(book: NewBook):
    try:
        conn = psycopg2.connect(DB_URL)
        cursor = conn.cursor()
        cursor.execute(
            "INSERT INTO books (title, author_publisher, publication_year) VALUES (%s, %s, %s)",
            (book.title, book.author_publisher, book.publication_year)
        )
        conn.commit()
        cursor.close()
        conn.close()
        return {"status": "success", "message": "Προστέθηκε επιτυχώς"}
    except Exception as e:
        return {"status": "error", "message": str(e)}

@app.get("/files")
def get_local_files():
    try:
        folder = 'db_pdf'
        if not os.path.exists(folder):
            return {"status": "error", "message": "Ο φάκελος db_pdf δεν βρέθηκε."}
        
        all_physical_files = [f for f in os.listdir(folder) if f.lower().endswith('.pdf')]
        conn = psycopg2.connect(DB_URL)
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
    except Exception as e:
        return {"status": "error", "message": str(e)}

@app.post("/link")
def link_file_to_book(req: LinkRequest):
    try:
        joined_files = ", ".join(req.file_keys)
        conn = psycopg2.connect(DB_URL)
        cursor = conn.cursor()
        cursor.execute("UPDATE books SET file_key = %s WHERE id = %s", (joined_files, req.book_id))
        conn.commit()
        cursor.close()
        conn.close()
        return {"status": "success", "message": "Συνδέθηκε!"}
    except Exception as e:
        return {"status": "error", "message": str(e)}