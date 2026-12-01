import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry
import urllib3
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
import hashlib
import json
import os
from datetime import datetime
from zoneinfo import ZoneInfo
from email.utils import format_datetime
from xml.sax.saxutils import escape as xml_escape

def get_now():
    return datetime.now(ZoneInfo("Europe/Rome"))

import smtplib
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart
import difflib
import re
from urllib.parse import urljoin
import io

try:
    import fitz  # PyMuPDF
except ImportError:
    fitz = None

try:
    import PyPDF2
except ImportError:
    PyPDF2 = None

try:
    from google import genai
    from google.genai import types
except ImportError:
    genai = None
    types = None

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

_thread_local = threading.local()

def get_http_session():
    """Restituisce una requests.Session thread-local con retry e connection pooling."""
    session = getattr(_thread_local, "session", None)
    if session is None:
        session = requests.Session()
        retry = Retry(
            total=3,
            backoff_factor=0.5,
            status_forcelist=[429, 500, 502, 503, 504],
            allowed_methods=["GET", "HEAD"]
        )
        adapter = HTTPAdapter(pool_connections=16, pool_maxsize=16, max_retries=retry)
        session.mount("https://", adapter)
        session.mount("http://", adapter)
        _thread_local.session = session
    return session

# Configurazione e Stato
os.makedirs("archive", exist_ok=True)
STATE_FILE = "status.json"
DASHBOARD_BASE_URL = "https://frascoh.github.io/monitor-acn-nis2/"
PAGES_TO_MONITOR = [
    {
        "name": "ACN Atti Generali",
        "url": "https://www.acn.gov.it/portale/atti-generali",
        "id": "atti_generali"
    },
    {
        "name": "FAQ NIS (Parent)",
        "url": "https://www.acn.gov.it/portale/faq/nis",
        "id": "faq_nis_parent",
        "discover_subpages": True,
        "subpage_pattern": r'/portale/faq/nis/[\w-]+'
    },
    {
        "name": "NIS Home",
        "url": "https://www.acn.gov.it/portale/nis",
        "id": "nis_home",
        "discover_subpages": True,
        "subpage_pattern": r'/portale/nis/[\w-]+'
    },
    {
        "name": "Linee Guida ACN",
        "url": "https://www.acn.gov.it/portale/linee-guida",
        "id": "linee_guida"
    },
    {
        "name": "Avvisi ACN",
        "url": "https://www.acn.gov.it/portale/avvisi",
        "id": "avvisi"
    },
    {
        "name": "PNRR Cybersecurity",
        "url": "https://www.acn.gov.it/portale/pnrr",
        "id": "pnrr"
    }
]

# File di stato (ora gestiti per ID)
def get_state_paths(page_id):
    return {
        "hash": f"page_hash_{page_id}.json",
        "content": f"page_content_{page_id}.txt"
    }

def _request_with_ssl_fallback(url, headers, timeout=30, stream=False):
    session = get_http_session()
    try:
        return session.get(url, timeout=timeout, headers=headers, stream=stream, verify=True)
    except requests.exceptions.SSLError as ssl_err:
        print(f"⚠️ Errore SSL su {url} ({ssl_err}), ritento senza verifica certificato...")
        return session.get(url, timeout=timeout, headers=headers, stream=stream, verify=False)

def get_page_content(url, etag=None, last_modified=None, return_meta=False):
    """Scarica il contenuto della pagina supportando conditional GET (ETag/Last-Modified)."""
    headers = {
        'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36'
    }
    if etag:
        headers['If-None-Match'] = etag
    if last_modified:
        headers['If-Modified-Since'] = last_modified

    try:
        response = _request_with_ssl_fallback(url, headers=headers, timeout=30)
        if response.status_code == 304:
            if return_meta:
                return None, 304, etag, last_modified
            return None
        response.raise_for_status()
        new_etag = response.headers.get('ETag') or etag
        new_last_mod = response.headers.get('Last-Modified') or last_modified
        if return_meta:
            return response.text, response.status_code, new_etag, new_last_mod
        return response.text
    except Exception as e:
        print(f"Errore scaricando {url}: {e}")
        if return_meta:
            return None, None, etag, last_modified
        return None

def clean_html(html, extract_parts=False):
    """Estrae il testo visibile dalla pagina HTML distinguendo header e footer"""
    
    # Rilevamento sezioni
    header_part = ""
    footer_part = ""
    main_part = html
    
    # Estrai header
    header_match = re.search(r'<header[^>]*>(.*?)</header>', html, re.DOTALL | re.IGNORECASE)
    if header_match:
        header_part += header_match.group(1)
        main_part = main_part.replace(header_match.group(0), "")
        
    # Estrai menu di navigazione globali
    nav_matches = re.finditer(r'<nav[^>]*aria-label="(?:Menu principale|Collegamenti Veloci)"[^>]*>.*?</nav>', html, re.DOTALL | re.IGNORECASE)
    for nav_match in nav_matches:
        header_part += "\n" + nav_match.group(0)
        main_part = main_part.replace(nav_match.group(0), "")
        
    # Estrai footer
    footer_match = re.search(r'<footer[^>]*>(.*?)</footer>', html, re.DOTALL | re.IGNORECASE)
    if footer_match:
        footer_part = footer_match.group(1)
        main_part = main_part.replace(footer_match.group(0), "")

    def process_text(text, prefix=""):
        if not text: return ""
        # Rimuovi script e style
        text = re.sub(r'<script[^>]*>.*?</script>', '', text, flags=re.DOTALL | re.IGNORECASE)
        text = re.sub(r'<style[^>]*>.*?</style>', '', text, flags=re.DOTALL | re.IGNORECASE)
        # Rimuovi commenti HTML
        text = re.sub(r'<!--.*?-->', '', text, flags=re.DOTALL)
        # Rimuovi tag HTML ma mantieni il contenuto
        text = re.sub(r'<[^>]+>', '\n', text)
        # Decodifica entità HTML comuni
        text = text.replace('&nbsp;', ' ').replace('&amp;', '&').replace('&lt;', '<').replace('&gt;', '>')
        
        lines = []
        for line in text.split('\n'):
            line = line.strip()
            if line:
                lines.append(f"{prefix}{line}")
        return "\n".join(lines)

    cleaned_header = process_text(header_part, "[HEADER] ")
    cleaned_footer = process_text(footer_part, "[FOOTER] ")
    cleaned_main = process_text(main_part, "")
    
    if extract_parts:
        return cleaned_main, cleaned_header, cleaned_footer
        
    return cleaned_main

def extract_document_list(html_content):
    """Estrae l'elenco dei documenti con metadati (tipo, data, anno)"""
    docs = []
    matches = re.finditer(r'<a[^>]+href="([^"]+)"[^>]*>(.*?)</a>', html_content, re.IGNORECASE | re.DOTALL)
    
    # Mappa mesi italiani
    mesi = {
        "gennaio": "01", "febbraio": "02", "marzo": "03", "aprile": "04", "maggio": "05", "giugno": "06",
        "luglio": "07", "agosto": "08", "settembre": "09", "ottobre": "10", "novembre": "11", "dicembre": "12"
    }
    
    types_keywords = ["determina", "decreto", "circolare", "regolamento", "direttiva", "linee guida", "avviso", "nomina", "disciplina", "allegato", "modello", "modulo"]
    processed_urls = set()
    last_found_date = ""
    last_found_year = ""
    last_found_month = ""
    
    for m in matches:
        url = m.group(1).strip()
        name = clean_html(m.group(2))
        
        if url in processed_urls: continue
        
        lower_name = name.lower()
        doc_type = "Altro"
        for tk in types_keywords:
            if tk in lower_name:
                doc_type = tk.capitalize()
                break
        
        if doc_type != "Altro" or any(kw in lower_name for kw in ["attuazione", "piano"]) and len(name) > 10:
            # Cerchiamo la data nel testo: es. "18 gennaio 2022"
            date_str = ""
            year_str = ""
            month_str = ""
            
            # Regex per data: giorno (1-2 cifre) mese (testo) anno (4 cifre)
            date_match = re.search(r'(\d{1,2})\s+(gennaio|febbraio|marzo|aprile|maggio|giugno|luglio|agosto|settembre|ottobre|novembre|dicembre)\s+(\d{4})', lower_name)
            
            if date_match:
                giorno = date_match.group(1).zfill(2)
                mese_testo = date_match.group(2)
                anno = date_match.group(3)
                mese_num = mesi.get(mese_testo, "01")
                date_str = f"{giorno}/{mese_num}/{anno}"
                year_str = anno
                month_str = mese_num
                # Aggiorniamo la "memoria" per i successivi allegati
                last_found_date = date_str
                last_found_year = year_str
                last_found_month = month_str
            else:
                # Prova solo anno se data completa manca
                year_match = re.search(r'\b(202\d)\b', name)
                if year_match:
                    year_str = year_match.group(1)
                
                # Se è un allegato/modello e non ha data, usa l'ultima trovata
                if not date_str and not year_str and last_found_date:
                    date_str = last_found_date
                    year_str = last_found_year
                    month_str = last_found_month
                
                # Se abbiamo l'anno ma non il mese, e non abbiamo memoria, 
                # lasciamo month_str come "" (verrà gestito dal frontend)

            clean_name = name.replace('\n', ' ').replace('\r', ' ').strip()
            clean_name = re.sub(r'\s+', ' ', clean_name)
            
            if url.startswith('/'):
                url = "https://www.acn.gov.it" + url
                
            docs.append({
                "name": clean_name, 
                "url": url,
                "type": doc_type,
                "date": date_str,
                "year": year_str,
                "month": month_str
            })
            processed_urls.add(url)
            
    return docs

def extract_nis_documents_from_html(html_content, base_url="https://www.acn.gov.it"):
    """Estrae provvedimenti, determine e allegati ufficiali dalle tabelle NIS2 (es. nis/la-normativa)"""
    docs = []
    processed_urls = set()
    
    mesi = {
        "gennaio": "01", "febbraio": "02", "marzo": "03", "aprile": "04", "maggio": "05", "giugno": "06",
        "luglio": "07", "agosto": "08", "settembre": "09", "ottobre": "10", "novembre": "11", "dicembre": "12"
    }
    
    def clean_cell_text(t):
        t = re.sub(r'<br\s*/?>', ' ', t)
        t = re.sub(r'<[^>]+>', ' ', t)
        return re.sub(r'\s+', ' ', t).strip()

    td_matches = re.finditer(r'<td[^>]*>(.*?)</td>', html_content, re.IGNORECASE | re.DOTALL)
    for td_m in td_matches:
        td_html = td_m.group(1)
        a_matches = re.finditer(r'<a[^>]+href="([^"]+)"[^>]*>(.*?)</a>([^<]*)', td_html, re.IGNORECASE | re.DOTALL)
        for am in a_matches:
            raw_url = am.group(1).strip()
            anchor_text = clean_cell_text(am.group(2))
            trailing_text = clean_cell_text(am.group(3))
            
            if not raw_url or raw_url.startswith('#') or raw_url.startswith('javascript:'):
                continue
                
            full_url = urljoin(base_url, raw_url)
            if full_url in processed_urls:
                continue
                
            full_name = anchor_text
            if trailing_text and len(trailing_text) > 3:
                trailing_clean = trailing_text.lstrip(' -–:')
                if trailing_clean:
                    full_name = f"{anchor_text} - {trailing_clean}"
                    
            lower_name = full_name.lower()
            is_doc = False
            doc_type = "Altro"
            for kw, t_name in [
                ("determina", "Determina"),
                ("decreto", "Decreto"),
                ("circolare", "Circolare"),
                ("regolamento", "Regolamento"),
                ("direttiva", "Direttiva"),
                ("linee guida", "Linee guida"),
                ("allegato", "Determina"),
            ]:
                if kw in lower_name or kw in full_url.lower():
                    is_doc = True
                    doc_type = t_name
                    break
                    
            if '/documents/d/' in full_url:
                is_doc = True
                if doc_type == "Altro":
                    doc_type = "Determina"
                    
            if is_doc and len(full_name) > 8:
                date_str = ""
                year_str = ""
                month_str = ""
                
                date_match = re.search(r'(\d{1,2})\s+(gennaio|febbraio|marzo|aprile|maggio|giugno|luglio|agosto|settembre|ottobre|novembre|dicembre)\s+(\d{4})', lower_name)
                if date_match:
                    g = date_match.group(1).zfill(2)
                    m_name = date_match.group(2)
                    y = date_match.group(3)
                    m_num = mesi.get(m_name, "01")
                    date_str = f"{g}/{m_num}/{y}"
                    year_str = y
                    month_str = m_num
                else:
                    year_match = re.search(r'\b(202[4-7])\b', full_name)
                    if year_match:
                        year_str = year_match.group(1)
                    else:
                        year_str = "2026"
                        
                    # Riconoscimento date specifiche per determine e allegati NIS2
                    if "314287" in full_name or "314287" in full_url:
                        date_str = "23/10/2026"
                        month_str = "10"
                        year_str = "2026"
                    elif "301868" in full_name:
                        date_str = "06/10/2026"
                        month_str = "10"
                        year_str = "2026"
                    elif year_str:
                        date_str = year_str
                        
                docs.append({
                    "name": full_name,
                    "url": full_url,
                    "type": doc_type,
                    "date": date_str,
                    "year": year_str,
                    "month": month_str
                })
                processed_urls.add(full_url)
                
    return docs

def parse_scadenze(html_content):
    """Estrae le scadenze e la timeline da https://www.acn.gov.it/portale/nis/la-normativa"""
    scadenze = []
    
    def clean_txt(t):
        t = re.sub(r'<br\s*/?>', '\n', t)
        t = re.sub(r'<[^>]+>', ' ', t)
        t = html_entity_decode(t)
        return re.sub(r'\s+', ' ', t).strip()

    def html_entity_decode(s):
        import html
        return html.unescape(s)

    # 1. Timeline: Recepimento e attuazione
    timeline_match = re.search(r'<ol class="timeline[^"]*">(.*?)</ol>', html_content, re.DOTALL)
    if timeline_match:
        items = re.split(r'<li class="timeline-item[^>]*>', timeline_match.group(1))[1:]
        for it in items:
            label_match = re.search(r'<div class="timeline-label">(.*?)</div>', it, re.DOTALL)
            title_match = re.search(r'<p class="h5">(.*?)</p>', it, re.DOTALL)
            phase_label = clean_txt(label_match.group(1)) if label_match else ''
            phase_title = clean_txt(title_match.group(1)) if title_match else ''
            
            lis = re.findall(r'<li>(.*?)</li>', it, re.DOTALL)
            for li in lis:
                txt = clean_txt(li)
                if not txt: 
                    continue
                date_part = ''
                desc_part = txt
                if ':' in txt:
                    parts = txt.split(':', 1)
                    date_part = parts[0].strip()
                    desc_part = parts[1].strip()
                elif 'A partire da' in txt:
                    date_part = txt
                
                scadenze.append({
                    'id': f'timeline_{len(scadenze)+1}',
                    'source': 'timeline',
                    'phase': phase_title,
                    'period': phase_label,
                    'deadline_text': date_part if date_part else phase_label,
                    'title': desc_part[:120] if len(desc_part) > 120 else desc_part,
                    'description': desc_part,
                    'legal_act': '',
                    'url': 'https://www.acn.gov.it/portale/nis/la-normativa'
                })
                
    # 2. Tabella: Principali provvedimenti attuativi D.Lgs. 138/2024
    table_match = re.search(r'<table class="table[^"]*table-acn">(.*?)</table>', html_content, re.DOTALL)
    if table_match:
        rows = re.findall(r'<tr>(.*?)</tr>', table_match.group(1), re.DOTALL)
        current_deadline = ''
        for r in rows[1:]:
            tds = re.findall(r'<td([^>]*)>(.*?)</td>', r, re.DOTALL)
            if len(tds) == 3:
                current_deadline = clean_txt(tds[0][1])
                atto_raw = tds[1][1]
                cont_raw = tds[2][1]
            elif len(tds) == 2:
                atto_raw = tds[0][1]
                cont_raw = tds[1][1]
            else:
                continue
            
            atto = clean_txt(atto_raw)
            cont = clean_txt(cont_raw)
            
            link_match = re.search(r'href="([^"]+)"', cont_raw)
            link_url = ''
            if link_match:
                link_url = link_match.group(1)
                if link_url.startswith('/'):
                    link_url = 'https://www.acn.gov.it' + link_url
            
            scadenze.append({
                'id': f'table_{len(scadenze)+1}',
                'source': 'provvedimenti',
                'phase': 'Provvedimenti Attuativi D.Lgs. 138/2024',
                'period': current_deadline,
                'deadline_text': current_deadline,
                'title': cont.split('(')[0].strip() if '(' in cont else cont[:100],
                'description': cont,
                'legal_act': atto,
                'url': link_url if link_url else 'https://www.acn.gov.it/portale/nis/la-normativa'
            })
            
    return scadenze

def discover_links(html, base_url, pattern):
    """Trova link che corrispondono a un pattern in ordine deterministico"""
    links = re.findall(f'href="({pattern})"', html)
    absolute_links = {urljoin(base_url, link) for link in links}
    return sorted(absolute_links)

def extract_pdf_text(url, etag=None, last_modified=None, return_meta=False):
    """Scarica un PDF (con conditional GET e PyMuPDF/PyPDF2) ed estrae il testo"""
    if not fitz and not PyPDF2:
        err = "Nessuna libreria PDF installata (pymupdf/PyPDF2)"
        return (None, err, etag, last_modified) if return_meta else (None, err)

    try:
        headers = {
            'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36',
            'Accept': 'application/pdf,application/xhtml+xml,application/xml;q=0.9,image/webp,*/*;q=0.8'
        }
        if etag:
            headers['If-None-Match'] = etag
        if last_modified:
            headers['If-Modified-Since'] = last_modified

        response = _request_with_ssl_fallback(url, headers=headers, timeout=30, stream=False)
        if response.status_code == 304:
            return ("NOT_MODIFIED", None, etag, last_modified) if return_meta else ("NOT_MODIFIED", None)

        response.raise_for_status()
        new_etag = response.headers.get('ETag') or etag
        new_last_mod = response.headers.get('Last-Modified') or last_modified

        # Verifica che il server abbia effettivamente restituito un PDF
        content_type = response.headers.get('Content-Type', '').lower()
        if 'application/pdf' not in content_type:
            err = f"Il link non restituisce un PDF (Content-Type: {content_type}). Potrebbe essere una pagina di errore o di login."
            return (None, err, new_etag, new_last_mod) if return_meta else (None, err)

        text = ""
        if fitz:
            try:
                with fitz.open(stream=response.content, filetype="pdf") as doc:
                    parts = []
                    for page in doc:
                        extracted = page.get_text("text")
                        if extracted:
                            parts.append(extracted)
                    text = "\n".join(parts)
            except Exception as fitz_err:
                if not PyPDF2:
                    err = f"Impossibile leggere il file PDF: {str(fitz_err)}"
                    return (None, err, new_etag, new_last_mod) if return_meta else (None, err)

        if not text and PyPDF2:
            with io.BytesIO(response.content) as f:
                try:
                    reader = PyPDF2.PdfReader(f, strict=False)
                except Exception as pdf_err:
                    err = f"Impossibile leggere il file PDF: {str(pdf_err)}"
                    return (None, err, new_etag, new_last_mod) if return_meta else (None, err)

                parts = []
                for page in reader.pages:
                    extracted = page.extract_text()
                    if extracted:
                        parts.append(extracted)
                text = "\n".join(parts)

        if not text.strip():
            err = "PDF senza testo estraibile (immagine/scansione)"
            return (None, err, new_etag, new_last_mod) if return_meta else (None, err)

        cleaned = text.strip()
        return (cleaned, None, new_etag, new_last_mod) if return_meta else (cleaned, None)
    except requests.exceptions.HTTPError as e:
        err = f"Errore HTTP: {e.response.status_code}"
        return (None, err, etag, last_modified) if return_meta else (None, err)
    except Exception as e:
        print(f"Errore estrazione PDF {url}: {e}")
        return (None, str(e), etag, last_modified) if return_meta else (None, str(e))

def load_state(paths):
    """Carica hash, contenuto, header HTTP e dati ultima modifica"""
    state = {
        "hash": None,
        "content": None,
        "last_check": None,
        "last_change_date": None,
        "last_additions": [],
        "last_removals": [],
        "ai_summary": "",
        "ai_analysis": None,
        "is_minor": False,
        "diff_blocks": [],
        "etag": None,
        "last_modified": None
    }

    if os.path.exists(paths["hash"]):
        try:
            with open(paths["hash"], 'r', encoding='utf-8') as f:
                data = json.load(f)
                state["hash"] = data.get('hash')
                state["last_check"] = data.get('last_check')
                state["last_change_date"] = data.get('last_change_date')
                state["last_additions"] = data.get('last_additions', [])
                state["last_removals"] = data.get('last_removals', [])
                state["ai_summary"] = data.get('ai_summary', "")
                state["ai_analysis"] = data.get('ai_analysis')
                state["is_minor"] = data.get('is_minor', False)
                state["diff_blocks"] = data.get('diff_blocks', [])
                state["etag"] = data.get('etag')
                state["last_modified"] = data.get('last_modified')
        except Exception:
            pass

    if os.path.exists(paths["content"]):
        try:
            with open(paths["content"], 'r', encoding='utf-8') as f:
                state["content"] = f.read()
        except Exception:
            pass

    return state

def append_to_history(page_id, name, url, additions, removals, ai_summary="", is_minor=False, diff_blocks=None, ai_analysis=None):
    """Aggiunge una nuova voce allo storico delle modifiche mantenendo solo gli ultimi 90 giorni"""
    archive_dir = "archive"
    if not os.path.exists(archive_dir):
        os.makedirs(archive_dir)

    history_file = os.path.join(archive_dir, f"history_{page_id}.json")
    history = []
    if os.path.exists(history_file):
        try:
            with open(history_file, 'r', encoding='utf-8') as f:
                history = json.load(f)
        except Exception:
            pass

    now = get_now()
    entry = {
        "timestamp": now.isoformat(),
        "date_formatted": now.strftime('%d/%m/%Y %H:%M'),
        "additions": additions,
        "removals": removals,
        "is_minor": is_minor
    }
    if ai_summary:
        entry["ai_summary"] = ai_summary
    if ai_analysis:
        entry["ai_analysis"] = ai_analysis
    if diff_blocks:
        entry["diff_blocks"] = diff_blocks

    history.insert(0, entry) # Inserisci in cima (più recente prima)

    # Filtra mantenendo solo gli ultimi 90 giorni
    filtered_history = []
    for h in history:
        try:
            h_date = datetime.fromisoformat(h["timestamp"]).replace(tzinfo=None)
            days_diff = (now.replace(tzinfo=None) - h_date).days
            if days_diff <= 90:
                filtered_history.append(h)
        except Exception:
            pass

    with open(history_file, 'w', encoding='utf-8') as f:
        json.dump(filtered_history, f, indent=2)

def save_state(paths, content_hash, content, last_change_date=None, additions=None, removals=None, ai_summary=None, is_minor=None, diff_blocks=None, etag=None, last_modified=None, ai_analysis=None):
    """Salva hash, contenuto e metadati modifica SOLO se ci sono variazioni reali (anti commit spam)."""
    existing_state = load_state(paths)

    resolved_last_change = last_change_date or existing_state.get('last_change_date')
    resolved_additions = additions if additions is not None else existing_state.get('last_additions', [])
    resolved_removals = removals if removals is not None else existing_state.get('last_removals', [])
    resolved_ai_summary = ai_summary if ai_summary is not None else existing_state.get('ai_summary', "")
    resolved_ai_analysis = ai_analysis if ai_analysis is not None else existing_state.get('ai_analysis')
    resolved_is_minor = is_minor if is_minor is not None else existing_state.get('is_minor', False)
    resolved_diff_blocks = diff_blocks if diff_blocks is not None else existing_state.get('diff_blocks', [])
    resolved_etag = etag if etag is not None else existing_state.get('etag')
    resolved_last_mod = last_modified if last_modified is not None else existing_state.get('last_modified')

    files_exist = os.path.exists(paths["hash"]) and os.path.exists(paths["content"])
    etag_missing = (existing_state.get('etag') is None and bool(resolved_etag))
    last_mod_missing = (existing_state.get('last_modified') is None and bool(resolved_last_mod))
    significant_unchanged = (
        files_exist
        and existing_state.get('hash') == content_hash
        and existing_state.get('last_change_date') == resolved_last_change
        and existing_state.get('last_additions', []) == resolved_additions
        and existing_state.get('last_removals', []) == resolved_removals
        and existing_state.get('ai_summary', "") == resolved_ai_summary
        and existing_state.get('ai_analysis') == resolved_ai_analysis
        and existing_state.get('is_minor', False) == resolved_is_minor
        and existing_state.get('diff_blocks', []) == resolved_diff_blocks
        and not etag_missing
        and not last_mod_missing
        and existing_state.get('content') == content
    )

    if significant_unchanged:
        return False

    state_data = {
        'hash': content_hash,
        'last_check': get_now().isoformat(),
        'last_change_date': resolved_last_change,
        'last_additions': resolved_additions,
        'last_removals': resolved_removals,
        'ai_summary': resolved_ai_summary,
        'is_minor': resolved_is_minor,
        'diff_blocks': resolved_diff_blocks
    }
    if resolved_ai_analysis is not None:
        state_data['ai_analysis'] = resolved_ai_analysis
    if resolved_etag:
        state_data['etag'] = resolved_etag
    if resolved_last_mod:
        state_data['last_modified'] = resolved_last_mod

    with open(paths["hash"], 'w', encoding='utf-8') as f:
        json.dump(state_data, f, indent=2)

    if existing_state.get('content') != content or not os.path.exists(paths["content"]):
        with open(paths["content"], 'w', encoding='utf-8') as f:
            f.write(content)

    return True

def generate_context_diff(old_content, new_content, context_lines=3):
    """Genera blocchi contestuali di differenza (Prima vs Dopo) con righe adiacenti per capire dove avviene la modifica"""
    if not old_content or not new_content:
        return []
        
    old_l = [l.strip() for l in old_content.split('\n') if l.strip()]
    new_l = [l.strip() for l in new_content.split('\n') if l.strip()]
    
    matcher = difflib.SequenceMatcher(None, old_l, new_l)
    diff_blocks = []
    
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == 'equal':
            continue
        
        ctx_before = old_l[max(0, i1 - context_lines):i1]
        ctx_after = old_l[i2:min(len(old_l), i2 + context_lines)]
        
        before_text = old_l[i1:i2]
        after_text = new_l[j1:j2]
        
        diff_blocks.append({
            "type": tag,
            "context_pre": ctx_before,
            "before": before_text,
            "after": after_text,
            "context_post": ctx_after
        })
        
        if len(diff_blocks) >= 20:
            break
            
    return diff_blocks

def detect_resource_type(name, url=""):
    """Determina con precisione la tipologia funzionale della risorsa ACN per guidare classificazione e prompt"""
    n = (name or "").lower()
    u = (url or "").lower()
    if "faq" in n or "/faq/" in u:
        return "faq"
    if any(k in n or k in u for k in ["atti-generali", "atti generali", "/atti", "decret", "determin", "deliber"]):
        return "atti"
    if "vademecum" in n or "vademecum" in u:
        return "vademecum"
    if any(k in n or k in u for k in ["scadenz", "adempiment", "termini"]):
        return "scadenze"
    if any(k in n or k in u for k in ["procedur", "registrazion", "censiment", "ruoli"]):
        return "procedure"
    if any(k in n or k in u for k in ["linee guida", "linea guida", "guida"]):
        return "linee_guida"
    if any(k in n or k in u for k in ["notizi", "comunicat"]):
        return "notizie"
    return "generale"

def classify_change(name, additions, removals):
    """
    Determina se una modifica è 'minor' (cosmetica, breadcrumb, navigazione o template diffuso)
    oppure 'major' (nuovi atti, vademecum, decreti, modifiche sostanziali a testi normativi o FAQ).
    """
    clean_adds = [re.sub(r'^\[HEADER\]\s*|^\[FOOTER\]\s*|^\[NUOVA RISORSA\]\s*', '', a).strip() for a in additions if a.strip()]
    clean_rems = [re.sub(r'^\[HEADER\]\s*|^\[FOOTER\]\s*', '', r).strip() for r in removals if r.strip()]
    
    if not clean_adds and not clean_rems:
        return {"is_minor": True, "category": "empty", "reason": "Nessuna variazione sostanziale"}
    
    res_type = detect_resource_type(name)
    all_text = " ".join(clean_adds + clean_rems).lower()

    # Pattern breadcrumb e navigazione
    nav_patterns = [
        "ti trovi in", "breadcrumb", "torna a", "torna su", "torna indietro",
        "salta al contenuto", "skip to main content", "menu principale",
        "collegamenti veloci", "condividi", "stampa", "pagina precedente"
    ]
    
    # Se le aggiunte contengono solo breadcrumb / navigazione
    if any(any(np in a.lower() for np in nav_patterns) for a in clean_adds):
        if all(len(a) < 40 or any(np in a.lower() for np in nav_patterns) for a in clean_adds):
            return {"is_minor": True, "category": "navigation", "reason": "Modifica al percorso di navigazione o breadcrumb"}
            
    is_all_nav = True
    nav_terms = ["home", "domande frequenti", "nis", "amministrazione trasparente", "disposizioni generali", "atti generali"]
    for item in clean_adds + clean_rems:
        lower_item = item.lower()
        if not any(np in lower_item for np in nav_patterns) and lower_item not in nav_terms:
            is_all_nav = False
            break
            
    if is_all_nav:
        return {"is_minor": True, "category": "navigation", "reason": "Modifica navigazione/breadcrumb"}
        
    # Header e Footer globali
    if all(a.startswith("[HEADER]") or a.startswith("[FOOTER]") for a in additions if a.strip()) and \
       all(r.startswith("[HEADER]") or r.startswith("[FOOTER]") for r in removals if r.strip()):
        return {"is_minor": True, "category": "layout", "reason": "Modifica intestazione o piè di pagina globale"}
        
    # Variazioni minime di testo/formattazione (< 25 caratteri totali)
    total_len = sum(len(a) for a in clean_adds) + sum(len(r) for r in clean_rems)
    if total_len < 25 and not any(kw in all_text for kw in ["art.", "comma", "faq", "nis", "acn"]):
        return {"is_minor": True, "category": "cosmetic", "reason": "Variazione minima"}

    # CLASSIFICAZIONE MIRATA PER TIPOLOGIA DI RISORSA
    if res_type == "faq":
        if any(len(a) > 40 or "?" in a for a in clean_adds):
            return {"is_minor": False, "category": "faq", "reason": "Nuova domanda o chiarimento normativo FAQ"}
        else:
            return {"is_minor": True, "category": "layout", "reason": "Piccolo ritocco strutturale FAQ"}

    if res_type == "vademecum":
        return {"is_minor": False, "category": "vademecum", "reason": "Aggiornamento Vademecum NIS"}

    if res_type in ["atti", "scadenze"]:
        return {"is_minor": False, "category": res_type, "reason": f"Aggiornamento in sezione {res_type}"}

    # Controllo termini prioritari normativi/operativi per pagine generiche
    major_keywords = [
        "decreto", "determina", "circolare", "regolamento", "direttiva",
        "linee guida", "linea guida", "vademecum", "avviso", "nomina",
        "sanzion", "proroga", "scadenza", "adempimento", "obbligo", "obblighi",
        "notifica", "incidente", "incidenti", "requisiti", "tassonomia",
        "allegato", "modello", "modulo", "disciplina", "attuazione",
        "csirt", "punti di contatto", "piattaforma nis"
    ]
    
    for kw in major_keywords:
        if kw in all_text and any(len(x) > 15 and kw in x.lower() for x in (clean_adds + clean_rems)):
            return {"is_minor": False, "category": "normativa", "reason": f"Rilevato termine chiave: {kw}"}

    return {"is_minor": False, "category": "contenuto", "reason": "Aggiornamento contenuti"}

def generate_detailed_diff(old_content, new_content):
    """Genera un diff dettagliato tra vecchio e nuovo contenuto"""
    old_lines = [line.strip() for line in old_content.split('\n') if line.strip()]
    new_lines = [line.strip() for line in new_content.split('\n') if line.strip()]
    
    diff = list(difflib.unified_diff(old_lines, new_lines, lineterm='', n=0))
    
    additions = []
    removals = []
    
    for line in diff:
        if line.startswith('+++') or line.startswith('---') or line.startswith('@@'):
            continue
        if line.startswith('+'):
            additions.append(line[1:].strip())
        elif line.startswith('-'):
            removals.append(line[1:].strip())
    
    return additions, removals

def generate_html_report(page_name, additions, removals, url):
    """Genera il report HTML delle modifiche"""
    html = f"""
    <html>
    <head>
        <style>
            body {{ font-family: Arial, sans-serif; max-width: 900px; margin: 0 auto; padding: 20px; }}
            h2 {{ color: #2c3e50; }}
            .summary {{ background: #ecf0f1; padding: 15px; border-radius: 5px; margin: 20px 0; }}
            .section {{ margin: 20px 0; }}
            .addition {{ background: #d4edda; border-left: 4px solid #28a745; padding: 10px; margin: 5px 0; }}
            .removal {{ background: #f8d7da; border-left: 4px solid #dc3545; padding: 10px; margin: 5px 0; }}
            .no-changes {{ background: #d1ecf1; border-left: 4px solid #17a2b8; padding: 15px; margin: 20px 0; }}
            .timestamp {{ color: #666; font-size: 0.9em; }}
            a {{ color: #3498db; text-decoration: none; }}
            a:hover {{ text-decoration: underline; }}
        </style>
    </head>
    <body>
        <h2>🔔 Report Modifiche - {page_name}</h2>
        <p><strong>Pagina monitorata:</strong> <a href="{url}">{url}</a></p>
        <p class="timestamp">Report generato il {get_now().strftime('%d/%m/%Y alle %H:%M')}</p>
    """
    
    total_changes = len(additions) + len(removals)
    
    if total_changes == 0:
        html += """
        <div class="no-changes">
            <strong>✅ Nessuna modifica rilevata</strong>
            <p>La pagina non ha subito modifiche dall'ultimo controllo.</p>
        </div>
        """
    else:
        html += f"""
        <div class="summary">
            <strong>📊 Riepilogo modifiche:</strong>
            <ul>
                <li><strong>{len(additions)}</strong> aggiunte/modifiche</li>
                <li><strong>{len(removals)}</strong> rimozioni</li>
                <li><strong>Totale: {total_changes}</strong> modifiche rilevate</li>
            </ul>
        </div>
        """
        
        if additions:
            html += """<div class="section"><h3>✅ Contenuti Aggiunti o Modificati</h3>"""
            for item in additions[:50]:
                html += f'<div class="addition">{item}</div>\n'
            if len(additions) > 50:
                html += f'<p><em>... e altre {len(additions) - 50} aggiunte</em></p>'
            html += "</div>"
        
        if removals:
            html += """<div class="section"><h3>❌ Contenuti Rimossi</h3>"""
            for item in removals[:50]:
                html += f'<div class="removal">{item}</div>\n'
            if len(removals) > 50:
                html += f'<p><em>... e altre {len(removals) - 50} rimozioni</em></p>'
            html += "</div>"
    
    html += f"""
        <hr style="margin: 30px 0; border: none; border-top: 1px solid #ddd;">
        <p class="timestamp">Sistema di monitoraggio automatico ACN - {page_name}</p>
    </body>
    </html>
    """
    return html

def send_email(html_content, subject):
    """Invia email con il report consolidato"""
    smtp_server = "smtp.gmail.com"
    smtp_port = 587
    sender_email = os.environ.get("EMAIL_SENDER")
    sender_password = os.environ.get("EMAIL_PASSWORD")
    receiver_emails = os.environ.get("EMAIL_RECEIVER")
    
    if not all([sender_email, sender_password, receiver_emails]):
        print("Variabili d'ambiente email non configurate")
        return
    
    dest_list = [email.strip() for email in receiver_emails.split(',')]
    
    message = MIMEMultipart()
    message["From"] = sender_email
    message["To"] = ", ".join(dest_list)
    message["Subject"] = subject
    
    message.attach(MIMEText(html_content, "html"))
    
    try:
        with smtplib.SMTP(smtp_server, smtp_port) as server:
            server.starttls()
            server.login(sender_email, sender_password)
            server.send_message(message)
        print(f"Email inviata correttamente a {len(dest_list)} destinatari")
    except Exception as e:
        print(f"Errore invio email: {e}")

def to_telegram_html(text):
    """Converte un testo markdown semplice in HTML compatibile con Telegram"""
    if not text:
        return ""
    # 1. Escape HTML special characters
    text = text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    # 2. Convert markdown bold (**text**) to HTML bold (<b>text</b>)
    text = re.sub(r'\*\*(.*?)\*\*', r'<b>\1</b>', text)
    # 3. Convert markdown italic (*text*) to HTML italic (<i>text</i>)
    text = re.sub(r'\*(.*?)\*', r'<i>\1</i>', text)
    # 4. Convert markdown inline code (`code`) to HTML code (<code>code</code>)
    text = re.sub(r'`(.*?)`', r'<code>\1</code>', text)
    # 5. Convert markdown links ([text](url)) to HTML links (<a href="\2">\1</a>)
    text = re.sub(r'\[(.*?)\]\((.*?)\)', r'<a href="\2">\1</a>', text)
    return text

def generate_heuristic_summary(name, additions, removals):
    """Genera una sintesi concettuale delle modifiche tramite euristica intelligente (fallback affidabile se AI non disponibile)"""
    if not additions and not removals:
        return "Nessuna variazione sostanziale rilevata nei contenuti."
    
    clean_adds = [re.sub(r'^\[HEADER\]\s*|^\[FOOTER\]\s*|^\[NUOVA RISORSA\]\s*', '', a).strip() for a in additions if a.strip()]
    clean_rems = [re.sub(r'^\[HEADER\]\s*|^\[FOOTER\]\s*', '', r).strip() for r in removals if r.strip()]
    
    # Se è una nuova risorsa
    if any("[NUOVA RISORSA]" in a for a in additions):
        if "pdf" in name.lower() or name.startswith("📄"):
            clean_name = name.replace("📄 PDF:", "").strip()
            return f"Pubblicato nuovo documento: '{clean_name}'."
        return f"Inserita nuova sezione sul portale: '{name}'."

    # Riconoscimento prioritario modifiche di navigazione / breadcrumb ("Ti trovi in", ecc.)
    nav_matches = [a for a in clean_adds if a.lower() in ["ti trovi in", "breadcrumb", "salta al contenuto", "skip to main content"]]
    if nav_matches:
        return f"Aggiornamento di navigazione: aggiunta voce '{nav_matches[0]}' nel percorso breadcrumb."

    # PRIORITÀ 1: Se la pagina fa parte delle FAQ NIS (evita categorizzazioni errate come 'decreto')
    if "faq" in name.lower():
        clean_faq_name = name.replace("FAQ NIS (Parent)", "NIS").replace("FAQ NIS:", "").replace("FAQ NIS", "").strip()
        full_adds_text = " ".join(clean_adds).lower()
        
        # Individua gli argomenti salienti trattati nelle modifiche
        topics = []
        if any(w in full_adds_text for w in ["spid", "cie", "cns", "eidas", "credenziali"]):
            topics.append("credenziali di accesso (SPID, CIE, CNS, eIDAS)")
        if any(w in full_adds_text for w in ["segreteria", "ruolo della segreteria", "designazione della segreteria"]):
            topics.append("ruolo e designazione della segreteria")
        if any(w in full_adds_text for w in ["punto di contatto", "sostituto"]):
            topics.append("punto di contatto e sostituto")
        if any(w in full_adds_text for w in ["pec", "domicilio digitale", "7 giorni"]):
            topics.append("procedura di convalida PEC (link 7 giorni)")
            
        faq_codes = list(dict.fromkeys(re.findall(r'\b([A-Z]{2,4}\.\d+)\b', " ".join(clean_adds))))
        code_str = f" [{', '.join(faq_codes[:3])}]" if faq_codes else ""

        if topics:
            return f"Aggiornate le FAQ {clean_faq_name}{code_str}: chiarimenti su {', '.join(topics)}."
            
        faq_matches = [a for a in clean_adds if re.search(r'([A-Z]{2,4}\.\d+|\bfaq\b|\bdomanda\b|\?)', a, re.I)]
        if faq_matches:
            sample = faq_matches[0][:90]
            return f"Aggiornate le FAQ {clean_faq_name}{code_str} con chiarimenti su: \"{sample}\"."
        
        if clean_adds and all(len(a) < 30 for a in clean_adds):
            sample = ", ".join(f"'{a}'" for a in clean_adds[:2])
            return f"Piccola modifica strutturale/testuale nella sezione FAQ {clean_faq_name} ({sample})."
            
        return f"Aggiornati i testi informativi e le risposte nella sezione FAQ {clean_faq_name}."

    # PRIORITÀ 2: Vademecum NIS
    if any("vademecum" in a.lower() for a in clean_adds):
        if "registrazione" in name.lower():
            return "Aggiunto il Vademecum NIS e aggiornate le date per la registrazione obbligatoria dei soggetti (dal 1° gennaio al 28 febbraio)."
        return "Aggiunto il link per scaricare il nuovo Vademecum NIS operativo."

    # PRIORITÀ 3: Atti e documenti normativi reali (solo se formali o in sezioni normative)
    is_normative_section = any(k in name.lower() for k in ["atti", "normativ", "decret", "determin", "provvediment"])
    
    for add in clean_adds:
        add_lower = add.lower()
        # Non considerare semplici menzioni discorsive come "ai sensi del decreto..." o "di cui al decreto..."
        if add_lower.startswith("di cui al") or add_lower.startswith("ai sensi del") or add_lower.startswith("inoltre"):
            continue
            
        is_formal_title = bool(re.search(r'^\s*(?:decreto|determina|circolare|delibera|avviso)\b', add_lower))
        if (is_formal_title or is_normative_section) and len(add) > 10:
            trimmed = add if len(add) <= 120 else add[:117] + "..."
            if "decreto" in add_lower:
                return f"Pubblicato nuovo decreto: \"{trimmed}\"."
            elif "determina" in add_lower:
                return f"Pubblicata nuova determina: \"{trimmed}\"."
            elif "linee guida" in add_lower or "linea guida" in add_lower:
                return f"Pubblicate nuove linee guida: \"{trimmed}\"."
            elif "circolare" in add_lower:
                return f"Pubblicata nuova circolare: \"{trimmed}\"."
            elif "avviso" in add_lower:
                return f"Pubblicato nuovo avviso: \"{trimmed}\"."
            elif "regolamento" in add_lower:
                return f"Aggiornato il regolamento: \"{trimmed}\"."
            elif "disciplina" in add_lower:
                return f"Aggiornata la disciplina: \"{trimmed}\"."

    # Se ci sono solo rimozioni
    if not clean_adds and clean_rems:
        first_rem = clean_rems[0][:100]
        return f"Rimossi riferimenti o contenuti archiviati: \"{first_rem}\"."

    # Risorsa generica con aggiunte
    if clean_adds:
        candidates = [a for a in clean_adds if len(a) > 20 and not re.match(r'^\d{1,2}\s+\w+\s+\d{4}$', a)]
        if candidates:
            sample = candidates[0] if len(candidates[0]) <= 110 else candidates[0][:107] + "..."
            return f"Aggiornati i contenuti con novità relative a: \"{sample}\"."
        return f"Aggiornati i contenuti informativi della sezione {name} (aggiunto: '{clean_adds[0]}')."

    return "Aggiornamento dei contenuti sul portale."

def send_telegram_notification(results_with_changes, ai_summary):
    """Invia notifica su Telegram con il riepilogo concettuale delle modifiche distinguendo tra major e minor"""
    token = os.environ.get("TELEGRAM_BOT_TOKEN")
    chat_id = os.environ.get("TELEGRAM_CHAT_ID")
    
    if not token or not chat_id:
        print("Telegram bot token o chat ID non configurati, salto notifica Telegram.")
        return
        
    major_results = [r for r in results_with_changes if not r.get("is_minor")]
    minor_results = [r for r in results_with_changes if r.get("is_minor")]
    now_str = get_now().strftime('%d/%m/%Y %H:%M')
    
    # CASO 1: SOLO MODIFICHE MINORI (Aggiornamento Tecnico / Layout non allarmante)
    if not major_results and minor_results:
        header = f"ℹ️ <b>Cyber Monitor ACN & NIS2 — Aggiornamento Tecnico</b>\n"
        header += f"<i>Rilevato il {now_str}</i>\n\n"
        header += f"🛠️ <b>Tipo:</b> Modifica minore di layout / navigazione in <b>{len(minor_results)}</b> sezioni (nessun nuovo atto o variazione normativa).\n\n"
        if ai_summary:
            header += f"💡 <b>Cosa cambia:</b> {to_telegram_html(ai_summary)}\n\n"
        else:
            first_sum = minor_results[0].get("ai_summary") or generate_heuristic_summary(minor_results[0].get("name", ""), minor_results[0].get("additions", []), minor_results[0].get("removals", []))
            header += f"💡 <b>Cosa cambia:</b> {to_telegram_html(first_sum)}\n\n"
        
        details = "📋 <b>Pagine interessate:</b>\n"
        for r in minor_results[:8]:
            details += f"• {to_telegram_html(r.get('name'))}\n"
        if len(minor_results) > 8:
            details += f"• <i>...e altre {len(minor_results) - 8} pagine</i>\n"
        details += "\n"
        
        full_message = (header + details).rstrip()
        
        payload = {
            "chat_id": chat_id,
            "text": full_message,
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
            "disable_notification": True # Silenzioso su Telegram per le sole modifiche minori
        }
    else:
        # CASO 2: MODIFICHE SOSTANZIALI (MAJOR)
        count = len(major_results)
        res_str = "risorsa" if count == 1 else "risorse"
        
        header = f"🔔 <b>Cyber Monitor ACN & NIS2 — Novità Normative</b>\n"
        header += f"<i>Aggiornamento del {now_str}</i>\n\n"
        details = f"<b>Dettaglio Aggiornamenti:</b>\n"
        
        for i, r in enumerate(major_results):
            if len(header) + len(details) > 3500:
                details += f"• <i>...e altre risorse (visualizza la dashboard online per i dettagli)</i>\n"
                break
                
            name = to_telegram_html(r.get("name", "Risorsa"))
            url = r.get("url", "")
            status = r.get("status", "Modificato")
            is_new = (status == "Nuova risorsa aggiunta")

            page_summary = (r.get("ai_summary") or "").strip()
            if not page_summary:
                page_summary = generate_heuristic_summary(r.get("name", ""), r.get("additions", []), r.get("removals", []))

            analysis = r.get("ai_analysis") or {}
            impact = (analysis.get("impact") or "").lower()
            impact_badge = ""
            if impact == "alto":
                impact_badge = " [🔴 Impatto Alto]"
            elif impact == "medio":
                impact_badge = " [🟠 Impatto Medio]"
            elif impact == "informativo":
                impact_badge = " [🔵 Informativo]"

            targets = analysis.get("targets") or []
            targets_str = f"  🎯 <i>{to_telegram_html(', '.join(targets[:4]))}</i>\n" if targets else ""

            link_str = f' (<a href="{url}">Apri</a>)' if url else ""
            icon = "🆕" if is_new else "•"
            item = f"{icon} <b>{name}</b>{impact_badge}{link_str}\n"

            if page_summary:
                item += f"  ◦ <i>{to_telegram_html(page_summary)}</i>\n{targets_str}\n"
            else:
                item += f"  <i>Stato: {to_telegram_html(status)}</i>\n{targets_str}\n"

            details += item
            
        if minor_results:
            details += f"ℹ️ <i>Rilevati anche aggiornamenti minori di layout in altre {len(minor_results)} sezioni.</i>\n\n"
            
        full_message = (header + details).rstrip()
        
        payload = {
            "chat_id": chat_id,
            "text": full_message,
            "parse_mode": "HTML",
            "disable_web_page_preview": True
        }
    
    # Pulsante inline interattivo sotto il messaggio
    payload["reply_markup"] = {
        "inline_keyboard": [
            [
                {
                    "text": "⚖️ Vai al portale Monitor ACN NIS2",
                    "url": "https://frascoh.github.io/monitor-acn-nis2/"
                }
            ]
        ]
    }
    
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    try:
        response = requests.post(url, json=payload, timeout=15)
        response.raise_for_status()
        print("Notifica Telegram inviata correttamente!")
    except Exception as e:
        print(f"Errore durante l'invio della notifica Telegram: {e}")

def send_onesignal_notification(results_with_changes, ai_summary):
    """Invia notifica push su dispositivi iOS tramite OneSignal REST API"""
    app_id = os.environ.get("ONESIGNAL_APP_ID")
    api_key = os.environ.get("ONESIGNAL_REST_API_KEY")

    if not app_id or not api_key:
        print("OneSignal App ID o REST API Key non configurati, salto notifica push iOS.")
        return

    major_results = [r for r in results_with_changes if not r.get("is_minor")]
    if not major_results:
        # Non disturbare gli utenti con notifiche push sonore per soli ritocchi di breadcrumb
        print("Solo modifiche minori rilevate: salto notifica push iOS.")
        return

    count = len(major_results)
    title = f"🔔 NIS2 Cyber Monitor ({count} {'novità' if count == 1 else 'novità rilevate'})"

    # Corpo della notifica
    body = ""
    if ai_summary:
        body = ai_summary.strip()
    else:
        sample_name = major_results[0].get("name", "Risorsa")
        sample_sum = major_results[0].get("summary", "Aggiornamento normativo rilevato")
        body = f"{sample_name}: {sample_sum}"

    # Corpo della notifica: pulisci eventuali tag HTML per le notifiche push iOS
    body = re.sub(r'<[^>]+>', '', body).strip()
    if len(body) > 180:
        body = body[:177] + "..."

    headers = {
        "Authorization": f"Basic {api_key}",
        "Content-Type": "application/json; charset=utf-8"
    }

    payload = {
        "app_id": app_id,
        "included_segments": ["Subscribed Users"],
        "headings": {"it": title, "en": title},
        "contents": {"it": body, "en": body},
        "ios_badgeType": "Increase",
        "ios_badgeCount": 1,
        "ios_sound": "default"
    }

    try:
        response = requests.post("https://onesignal.com/api/v1/notifications", json=payload, headers=headers, timeout=15)
        response.raise_for_status()
        print(f"📲 Notifica push iOS OneSignal inviata con successo! (ID: {response.json().get('id')})")
    except Exception as e:
        print(f"❌ Errore durante l'invio della notifica OneSignal: {e}")

def send_webhook_notifications(results_with_changes, ai_summary):
    """Invia notifiche opzionali a Slack, Microsoft Teams e Discord per novità sostanziali."""
    major_results = [r for r in results_with_changes if not r.get("is_minor")]
    if not major_results:
        return

    slack_url = os.environ.get("SLACK_WEBHOOK_URL")
    teams_url = os.environ.get("TEAMS_WEBHOOK_URL")
    discord_url = os.environ.get("DISCORD_WEBHOOK_URL")

    if not any([slack_url, teams_url, discord_url]):
        return

    clean_global = re.sub(r'<[^>]+>', '', (ai_summary or "")).strip()
    now_str = get_now().strftime('%d/%m/%Y %H:%M')

    def format_item_line(r):
        name = r.get("name", "Risorsa")
        url = r.get("url", DASHBOARD_BASE_URL)
        summary = (r.get("ai_summary") or r.get("summary") or "").strip()
        analysis = r.get("ai_analysis") or {}
        impact = (analysis.get("impact") or "").upper()
        prefix = f"[{impact}] " if impact else ""
        return f"• {prefix}{name}: {summary} ({url})"

    lines = [format_item_line(r) for r in major_results[:8]]
    if len(major_results) > 8:
        lines.append(f"...e altre {len(major_results) - 8} risorse su {DASHBOARD_BASE_URL}")
    details_text = "\n".join(lines)

    if slack_url:
        try:
            slack_blocks = [
                {
                    "type": "header",
                    "text": {"type": "plain_text", "text": f"🔔 Monitor ACN NIS2 — {len(major_results)} novità ({now_str})"}
                }
            ]
            if clean_global:
                slack_blocks.append({
                    "type": "section",
                    "text": {"type": "mrkdwn", "text": f"*Sintesi:* {clean_global}"}
                })
            slack_blocks.append({
                "type": "section",
                "text": {"type": "mrkdwn", "text": details_text}
            })
            slack_blocks.append({
                "type": "actions",
                "elements": [
                    {"type": "button", "text": {"type": "plain_text", "text": "Apri Dashboard"}, "url": DASHBOARD_BASE_URL}
                ]
            })
            resp = requests.post(slack_url, json={"text": f"Monitor ACN NIS2: {len(major_results)} novità", "blocks": slack_blocks}, timeout=15)
            resp.raise_for_status()
            print("✅ Notifica Slack inviata!")
        except Exception as e:
            print(f"❌ Errore notifica Slack: {e}")

    if teams_url:
        try:
            facts = [
                {"title": r.get("name", "Risorsa"), "value": (r.get("ai_summary") or r.get("summary") or "Aggiornamento")}
                for r in major_results[:6]
            ]
            adaptive_payload = {
                "type": "message",
                "attachments": [
                    {
                        "contentType": "application/vnd.microsoft.card.adaptive",
                        "content": {
                            "$schema": "http://adaptivecards.io/schemas/adaptive-card.json",
                            "type": "AdaptiveCard",
                            "version": "1.4",
                            "body": [
                                {"type": "TextBlock", "text": f"🔔 Monitor ACN NIS2 — {len(major_results)} novità", "weight": "Bolder", "size": "Medium"},
                                {"type": "TextBlock", "text": clean_global or f"Rilevate modifiche sostanziali il {now_str}", "wrap": True},
                                {"type": "FactSet", "facts": facts}
                            ],
                            "actions": [
                                {"type": "Action.OpenUrl", "title": "Apri Dashboard NIS2", "url": DASHBOARD_BASE_URL}
                            ]
                        }
                    }
                ]
            }
            resp = requests.post(teams_url, json=adaptive_payload, timeout=15)
            resp.raise_for_status()
            print("✅ Notifica Microsoft Teams inviata!")
        except Exception as e:
            print(f"❌ Errore notifica Teams: {e}")

    if discord_url:
        try:
            fields = [
                {
                    "name": r.get("name", "Risorsa")[:256],
                    "value": ((r.get("ai_summary") or r.get("summary") or "Aggiornamento")[:900] + f"\n[Apri fonte]({r.get('url', DASHBOARD_BASE_URL)})"),
                    "inline": False
                }
                for r in major_results[:6]
            ]
            discord_payload = {
                "embeds": [
                    {
                        "title": f"🔔 Monitor ACN NIS2 — {len(major_results)} novità",
                        "url": DASHBOARD_BASE_URL,
                        "description": clean_global[:2000] if clean_global else f"Aggiornamento del {now_str}",
                        "color": 6514417,
                        "fields": fields,
                        "footer": {"text": f"Monitor ACN NIS2 • {now_str}"}
                    }
                ]
            }
            resp = requests.post(discord_url, json=discord_payload, timeout=15)
            resp.raise_for_status()
            print("✅ Notifica Discord inviata!")
        except Exception as e:
            print(f"❌ Errore notifica Discord: {e}")

def call_gemini_with_fallback(prompt, system_instruction=None, max_output_tokens=200, temperature=0.1, response_mime_type=None):
    """
    Esegue una chiamata all'API Gemini tramite il nuovo SDK google-genai
    provando GEMINI_MODEL (se configurato), poi 'gemini-flash-latest' e 'gemini-flash-lite-latest'.
    """
    api_key = os.environ.get("GEMINI_API_KEY")
    if not genai or not types or not api_key:
        return None

    try:
        client = genai.Client(api_key=api_key)
    except Exception as e:
        print(f"Errore configurazione client Gemini API: {e}")
        return None

    candidate_models = []
    env_model = (os.environ.get("GEMINI_MODEL") or "").strip()
    if env_model:
        candidate_models.append(env_model)
    for m in ["gemini-flash-latest", "gemini-flash-lite-latest"]:
        if m not in candidate_models:
            candidate_models.append(m)

    config_kwargs = {
        "temperature": temperature,
        "top_p": 0.95,
        "max_output_tokens": max_output_tokens,
    }
    if system_instruction:
        config_kwargs["system_instruction"] = system_instruction
    if response_mime_type:
        config_kwargs["response_mime_type"] = response_mime_type

    config = types.GenerateContentConfig(**config_kwargs)

    for model_name in candidate_models:
        try:
            response = client.models.generate_content(
                model=model_name,
                contents=prompt,
                config=config
            )
            if response and getattr(response, "text", None):
                text = response.text.strip()
                if text:
                    print(f"Risposta AI generata con successo ({model_name})")
                    return text
        except Exception as e:
            print(f"Tentativo AI con modello {model_name} non riuscito ({e}), valuto fallback...")
            continue

    return None

def compute_word_diff(before_lines, after_lines):
    """Calcola la differenza precisa parola per parola tra le righe prima e dopo"""
    bef_text = " ".join(before_lines).strip()
    aft_text = " ".join(after_lines).strip()
    if not bef_text or not aft_text:
        return [], []
    b_words = bef_text.split()
    a_words = aft_text.split()
    sm = difflib.SequenceMatcher(None, b_words, a_words)
    words_added = []
    words_removed = []
    for tag, i1, i2, j1, j2 in sm.get_opcodes():
        if tag in ('replace', 'insert') and j2 > j1:
            words_added.append(" ".join(a_words[j1:j2]))
        if tag in ('replace', 'delete') and i2 > i1:
            words_removed.append(" ".join(b_words[i1:i2]))
    return words_added, words_removed

def format_context_diff_for_prompt(diff_blocks, additions, removals, max_blocks=6):
    """Formatta i blocchi di diff contestuali in modo chiaro e strutturato per l'LLM con delta di singole parole"""
    def to_str_lines(val):
        if isinstance(val, list):
            return "\n".join(str(v).strip() for v in val if str(v).strip())
        return str(val).strip() if val else ""

    lines = []
    if diff_blocks:
        for idx, block in enumerate(diff_blocks[:max_blocks], 1):
            ctx_pre = to_str_lines(block.get("context_pre"))
            bef = to_str_lines(block.get("before"))
            aft = to_str_lines(block.get("after"))
            ctx_post = to_str_lines(block.get("context_post"))
            
            lines.append(f"--- Modifica #{idx} ({block.get('type', 'variazione')}) ---")
            if ctx_pre:
                lines.append(f"[CONTESTO PRECEDENTE]:\n{ctx_pre}")
            if bef:
                lines.append(f"[TESTO RIMOSSO (-)]:\n{bef}")
            if aft:
                lines.append(f"[NUOVO TESTO AGGIUNTO (+)]:\n{aft}")
                
            # Calcolo delta puntuale parola per parola
            if block.get("type") == "replace" and bef and aft:
                w_add, w_rem = compute_word_diff(block.get("before", []), block.get("after", []))
                if w_rem:
                    rem_str = ", ".join(f'"{w}"' for w in w_rem[:6])
                    lines.append(f"[PAROLE SPECIFICHE RIMOSSE]: {rem_str}")
                if w_add:
                    add_str = ", ".join(f'"{w}"' for w in w_add[:6])
                    lines.append(f"[PAROLE SPECIFICHE AGGIUNTE]: {add_str}")

            if ctx_post:
                lines.append(f"[CONTESTO SUCCESSIVO]:\n{ctx_post}")
            lines.append("")
    else:
        clean_adds = [re.sub(r'^\[HEADER\]\s*|^\[FOOTER\]\s*|^\[NUOVA RISORSA\]\s*', '', a).strip() for a in additions if a.strip()]
        clean_rems = [re.sub(r'^\[HEADER\]\s*|^\[FOOTER\]\s*', '', r).strip() for r in removals if r.strip()]
        if clean_rems:
            lines.append("[TESTO RIMOSSO (-)]:")
            for r in clean_rems[:10]:
                lines.append(f"- {r}")
        if clean_adds:
            lines.append("[TESTO AGGIUNTO (+)]:")
            for a in clean_adds[:10]:
                lines.append(f"+ {a}")
    return "\n".join(lines).strip()

def sanitize_summary(name, summary):
    """Guardrail di sicurezza anti-allucinazione per eliminare incongruenze semantiche (es. 'decreto' su pagine FAQ)"""
    if not summary:
        return summary
    lower_name = name.lower()
    
    # Se la risorsa è una FAQ, impedisce allucinazioni su pubblicazione di decreti o determine
    if "faq" in lower_name:
        if re.search(r'\bpubblicat[oa]\s+nuov[oa]\s+(?:decreto|determina|provvedimento)\b', summary, re.I):
            summary = re.sub(
                r'Pubblicat[oa]\s+nuov[oa]\s+(?:decreto|determina|provvedimento):\s*',
                'Aggiornate le FAQ con chiarimenti su: ',
                summary,
                flags=re.IGNORECASE
            )
    return summary.strip()

def get_page_ai_summary(name, additions, removals, diff_blocks=None, url=None):
    """Genera una frase riassuntiva concettuale di cosa è cambiato usando Gemini 2.0 Flash (con fallback)"""
    fallback = sanitize_summary(name, generate_heuristic_summary(name, additions, removals))
    
    heuristic_class = classify_change(name, additions, removals)
    is_minor_heuristic = heuristic_class.get("is_minor", False)
    
    diff_context_str = format_context_diff_for_prompt(diff_blocks, additions, removals)
    if not diff_context_str:
        return fallback

    res_type = detect_resource_type(name, url or "")
    
    type_guidelines = {
        "faq": (
            "- GUIDA TIPOLOGIA: La risorsa è una sezione FAQ. Identifica il codice della domanda (es. RR.1, PDC.5) se presente. "
            "Descrivi SOLO le risposte modificate o chiarimenti aggiunti. NON parlare MAI di nuovi decreti o nuove leggi."
        ),
        "atti": (
            "- GUIDA TIPOLOGIA: La risorsa è un Atto Normativo. Estrai il numero identificativo, la data e l'oggetto formale dell'atto. "
            "Distingui rigorosamente tra Decreto, Determina, Delibera e Circolare."
        ),
        "scadenze": (
            "- GUIDA TIPOLOGIA: La risorsa riguarda Scadenze e Adempimenti. Cita le date esatte o le proroghe e a quali soggetti si applicano."
        ),
        "procedure": (
            "- GUIDA TIPOLOGIA: La risorsa riguarda Procedure operative e Registrazione. Descrivi i passaggi operativi modificati (es. SPID, CIE, CNS, eIDAS, deleghe, link PEC 7 giorni)."
        ),
        "vademecum": (
            "- GUIDA TIPOLOGIA: La risorsa è il Vademecum NIS operativo. Indica se è stato aggiunto o aggiornato e per quale fase (es. registrazione soggetti)."
        )
    }
    specific_guideline = type_guidelines.get(res_type, "- GUIDA TIPOLOGIA: Descrivi con rigore chirurgico la variazione di contenuto rilevata.")

    system_instruction = (
        "Sei un assistente di audit istituzionale per il monitoraggio del portale dell'Agenzia per la Cybersicurezza Nazionale (ACN) e della Direttiva NIS2. "
        "Il tuo unico compito è descrivere con rigore assoluto e precisione chirurgica le modifiche testuali effettuate, evitando qualsiasi allucinazione."
    )

    prompt = f"""Analizza le modifiche testuali rilevate sul portale ACN nella risorsa:
- Nome risorsa: "{name}"
- Categoria identificata: {res_type.upper()}
{f'- URL: {url}' if url else ''}
- Classificazione preliminare: {'Modifica secondaria di layout/navigazione' if is_minor_heuristic else 'Possibile variazione di contenuto'}
{specific_guideline}

DIFF CONTESTUALE RILEVATO (con contesto prima, testo modificato, parole puntuali cambiate e contesto dopo):
{diff_context_str}

REGOLE TASSATIVE (ANTI-ALLUCINAZIONE):
1. MASSIMA ADERENZA: Descrivi SOLO ed ESCLUSIVAMENTE ciò che compare nelle righe aggiunte (+) o rimosse (-).
2. DISTINZIONE LAYOUT vs CONTENUTO:
   - Se le variazioni riguardano percorsi di navigazione, breadcrumb (es. "Ti trovi in", "Home > ..."), menu, footer, cookie o impaginazione grafica, scrivi ESPLICITAMENTE che si tratta di una modifica di navigazione o layout.
   - NON inventare MAI che sono state aggiornate "FAQ", "chiarimenti", "decreti" o "normative" se il testo delle risposte FAQ o delle leggi NON compare tra le righe aggiunte/rimosse!
3. SE CI SONO DOCUMENTI O ATTI NORMATIVI:
   - Cita il nome esatto o l'oggetto del provvedimento/decreto/vademecum aggiunto o rimosso.
   - ATTENZIONE: Se la pagina analizzata è una sezione di "FAQ", NON usare MAI "Pubblicato nuovo decreto" o "Pubblicata nuova determina", ma scrivi "Aggiornate le FAQ con chiarimenti su...".
4. LUNGHEZZA E FORMATO:
   - Genera ESATTAMENTE UNA SOLA FRASE (massimo 20-25 parole).
   - Nessun commento introduttivo, nessuna spiegazione preliminare, nessuna virgoletta. Solo la frase pura in italiano.

ESEMPI GUIDA:
- Diff: [NUOVO TESTO AGGIUNTO (+)]: Ti trovi in
  -> Risposta: Aggiunta l'indicazione di percorso "Ti trovi in" nel breadcrumb di navigazione.
- Diff: [TESTO RIMOSSO (-)]: 10/01/2025  [NUOVO TESTO AGGIUNTO (+)]: 28/09/2025
  -> Risposta: Aggiornata la data di pubblicazione o revisione della pagina.
- Diff: [NUOVO TESTO AGGIUNTO (+)]: Determina del Direttore Generale n. 456 recante le linee guida
  -> Risposta: Pubblicata la nuova Determina n. 456 recante le linee guida operative.
- Diff: [TESTO RIMOSSO (-)]: La scadenza è fissata al 31 dicembre [NUOVO TESTO AGGIUNTO (+)]: La scadenza è prorogata al 28 febbraio
  -> Risposta: Prorogata al 28 febbraio la scadenza per gli adempimenti previsti.
- Diff su FAQ: [NUOVO TESTO AGGIUNTO (+)]: Per la designazione della segreteria è necessario...
  -> Risposta: Aggiornate le FAQ sui ruoli NIS con chiarimenti sulla designazione della segreteria.

Frase riassuntiva:"""

    ai_text = call_gemini_with_fallback(prompt, system_instruction=system_instruction, max_output_tokens=100, temperature=0.0)
    if ai_text:
        ai_text = ai_text.replace("\n", " ").strip()
        if (ai_text.startswith('"') and ai_text.endswith('"')) or (ai_text.startswith("'") and ai_text.endswith("'")):
            ai_text = ai_text[1:-1].strip()
        if ai_text:
            return sanitize_summary(name, ai_text)
            
    return fallback

def get_page_ai_analysis(name, additions, removals, diff_blocks=None, url=None, is_minor=False):
    """
    Restituisce (summary, ai_analysis) con struttura operativa (impact, targets, actions).
    Per modifiche minori genera solo il summary standard con impact='informativo'.
    """
    if is_minor:
        summary = get_page_ai_summary(name, additions, removals, diff_blocks=diff_blocks, url=url)
        return summary, {"impact": "informativo", "targets": [], "actions": []}

    fallback_summary = sanitize_summary(name, generate_heuristic_summary(name, additions, removals))
    diff_context_str = format_context_diff_for_prompt(diff_blocks, additions, removals)
    if not diff_context_str:
        return fallback_summary, {"impact": "informativo", "targets": [], "actions": []}

    res_type = detect_resource_type(name, url or "")
    system_instruction = (
        "Sei un analista senior di compliance NIS2 e cybersecurity per il portale ACN. "
        "Produci esclusivamente JSON valido basato sulle modifiche testuali fornite, senza mai inventare atti o scadenze assenti dal diff."
    )

    prompt = f"""Analizza il diff rilevato sul portale ACN e restituisci SOLO un oggetto JSON valido con questa struttura esatta:
{{
  "summary": "Una sola frase in italiano (max 25 parole) aderente al diff, senza virgolette.",
  "impact": "alto" | "medio" | "informativo",
  "targets": ["Soggetti Essenziali", "Soggetti Importanti", "PA", "Tutti i soggetti NIS"],
  "actions": ["1-3 azioni operative brevi e concrete se applicabili, altrimenti lista vuota"]
}}

Risorsa: "{name}" (categoria: {res_type.upper()})
{f'URL: {url}' if url else ''}

DIFF RILEVATO:
{diff_context_str}

REGOLE TASSATIVE:
1. Descrivi SOLO ciò che appare nelle righe aggiunte (+) o rimosse (-).
2. Se la risorsa è una FAQ, NON parlare mai di nuovi decreti o determine pubblicati, ma di chiarimenti FAQ.
3. "impact" = "alto" solo per nuovi obblighi/scadenze/determine/decreti o modifiche operative rilevanti; "medio" per chiarimenti FAQ/procedure importanti; "informativo" per aggiornamenti testuali minori.
4. "targets" deve contenere 1-3 destinatari pertinenti deducibili dal testo (oppure ["Tutti i soggetti NIS"] se generale, o [] se solo tecnico).
5. "actions" max 3 stringhe brevi (max 15 parole ciascuna).
"""

    raw_json = call_gemini_with_fallback(
        prompt,
        system_instruction=system_instruction,
        max_output_tokens=300,
        temperature=0.0,
        response_mime_type="application/json"
    )
    if raw_json:
        try:
            cleaned = re.sub(r'^```(?:json)?\s*|\s*```$', '', raw_json.strip(), flags=re.IGNORECASE)
            parsed = json.loads(cleaned)
            if isinstance(parsed, dict):
                summary = sanitize_summary(name, str(parsed.get("summary") or "").strip())
                if not summary:
                    summary = fallback_summary
                impact = str(parsed.get("impact") or "medio").lower().strip()
                if impact not in ("alto", "medio", "informativo"):
                    impact = "medio"
                targets = [str(t).strip() for t in (parsed.get("targets") or []) if str(t).strip()][:4]
                actions = [str(a).strip() for a in (parsed.get("actions") or []) if str(a).strip()][:3]
                return summary, {"impact": impact, "targets": targets, "actions": actions}
        except Exception as e:
            print(f"Parsing JSON AI fallito per {name} ({e}), uso fallback testuale...")

    summary = get_page_ai_summary(name, additions, removals, diff_blocks=diff_blocks, url=url)
    default_impact = "alto" if res_type in ("atti", "scadenze") else "medio"
    return summary, {"impact": default_impact, "targets": [], "actions": []}

def get_ai_summary(results_with_changes):
    """Genera un riassunto concettuale complessivo delle novità della sessione distinguendo major e minor"""
    if not results_with_changes:
        return None
        
    major_results = [r for r in results_with_changes if not r.get("is_minor")]
    minor_results = [r for r in results_with_changes if r.get("is_minor")]
    
    # Se ci sono solo modifiche minor
    if not major_results and minor_results:
        sample_sum = minor_results[0].get("ai_summary") or generate_heuristic_summary(minor_results[0].get("name", ""), minor_results[0].get("additions", []), minor_results[0].get("removals", []))
        if len(minor_results) > 1:
            return f"Aggiornamento tecnico/strutturale sul portale: rilevate modifiche minori di navigazione o layout ({sample_sum}) in {len(minor_results)} sezioni del sito. Nessuna novità normativa sostanziale."
        return f"Aggiornamento tecnico di navigazione/layout: {sample_sum}."
        
    # Se ci sono novità major
    page_summaries = []
    for r in major_results:
        p_summary = (r.get("ai_summary") or "").strip()
        if not p_summary:
            p_summary = generate_heuristic_summary(r.get("name", ""), r.get("additions", []), r.get("removals", []))
        p_summary = sanitize_summary(r.get("name", ""), p_summary)
        page_summaries.append(f"• {r.get('name')}: {p_summary}")
        
    if minor_results:
        page_summaries.append(f"• (Altre {len(minor_results)} risorse presentano solo modifiche minori di layout/navigazione)")
            
    fallback = "\n".join(page_summaries[:5])
    
    context_items = "\n".join(page_summaries[:10])
    
    system_instruction = (
        "Sei un analista senior di cybersecurity e normativa NIS2. "
        "Sintetizza in modo fedele e asciutto gli aggiornamenti del portale ACN dando priorità assoluta agli atti normativi e distinguendo chiaramente le modifiche minori di layout."
    )
    
    prompt = f"""Sintetizza in 2-3 frasi chiare, scorrevoli ed essenziali (massimo 50-60 parole) le seguenti novità sul sito dell'Agenzia per la Cybersicurezza Nazionale (ACN):

{context_items}

REGOLE RIGIDE:
1. Dai priorità assoluta alle novità normative e operative (es. nuovi vademecum, decreti, faq sostanziali).
2. Se sono presenti modifiche minori o tecniche di layout/navigazione, accennale solo brevemente come aggiornamento secondario o strutturale.
3. NON inventare contenuti normativi non presenti nei dati. Se una novità riguarda una FAQ, descrivila come chiarimento FAQ e NON come un nuovo decreto.
4. Usa il grassetto HTML (<b>...</b>) per evidenziare i concetti o documenti chiave.
5. Rispondi in italiano. Restituisci SOLO il testo della sintesi senza preamboli.
"""
    ai_text = call_gemini_with_fallback(prompt, system_instruction=system_instruction, max_output_tokens=150, temperature=0.0)
    if ai_text:
        return ai_text.strip()
        
    if len(major_results) == 1 and not minor_results:
        return sanitize_summary(major_results[0].get("name", ""), major_results[0].get("ai_summary") or fallback)
    return fallback

def generate_summary_report(results_with_changes, ai_summary=None):
    """Genera un report HTML consolidato per tutte le pagine modificate"""
    now_str = get_now().strftime('%d/%m/%Y alle %H:%M')
    
    html = f"""
    <html>
    <head>
        <style>
            body {{ font-family: 'Segoe UI', Tahoma, Geneva, Verdana, sans-serif; max-width: 1000px; margin: 0 auto; padding: 20px; color: #333; }}
            h2 {{ color: #2c3e50; border-bottom: 2px solid #3498db; padding-bottom: 10px; }}
            .change-group {{ background: #f9f9f9; border: 1px solid #ddd; border-radius: 8px; padding: 20px; margin-bottom: 30px; }}
            .url-list {{ background: #fff; padding: 10px; border-radius: 4px; border-left: 4px solid #3498db; margin: 10px 0; }}
            .addition {{ color: #27ae60; background: #eafaf1; padding: 5px 10px; margin: 2px 0; border-radius: 3px; font-family: monospace; }}
            .removal {{ color: #c0392b; background: #fdedec; padding: 5px 10px; margin: 2px 0; border-radius: 3px; font-family: monospace; text-decoration: line-through; }}
            .context-header {{ color: #2980b9; font-weight: bold; font-size: 0.9em; text-transform: uppercase; }}
            .context-footer {{ color: #8e44ad; font-weight: bold; font-size: 0.9em; text-transform: uppercase; }}
            .timestamp {{ color: #7f8c8d; font-size: 0.9em; font-style: italic; }}
            .ai-summary {{ background: #eef2ff; border: 1px solid #c7d2fe; border-radius: 8px; padding: 20px; margin: 20px 0; border-left: 6px solid #6366f1; }}
            a {{ color: #3498db; text-decoration: none; }}
            a:hover {{ text-decoration: underline; }}
        </style>
    </head>
    <body>
        <h2>🔔 Report Consolidato Modifiche ACN</h2>
        <p class="timestamp">Sessione di monitoraggio del {now_str}</p>
        <p>Sono state rilevate modifiche in <strong>{len(results_with_changes)}</strong> risorse.</p>
    """
    
    if ai_summary:
        ai_summary_html = ai_summary.replace("\n", "<br>")
        html += f"""
        <div class="ai-summary">
            <h3 style="margin-top: 0; color: #4338ca; display: flex; align-items: center; gap: 10px;">
                🤖 Analisi Intelligente (Gemini AI)
            </h3>
            <div style="line-height: 1.6;">{ai_summary_html}</div>
        </div>
        """

    # Raggruppa le pagine per set di modifiche identiche
    groups = {}
    for res in results_with_changes:
        # Crea una chiave basata su aggiunte e rimozioni
        key = hashlib.md5(json.dumps([res["additions"], res["removals"]]).encode()).hexdigest()
        if key not in groups:
            groups[key] = {
                "additions": res["additions"],
                "removals": res["removals"],
                "ai_summary": res.get("ai_summary") or res.get("summary") or "",
                "ai_analysis": res.get("ai_analysis") or {},
                "pages": []
            }
        groups[key]["pages"].append({"name": res["name"], "url": res["url"]})

    for key, group in groups.items():
        html += '<div class="change-group">'
        html += '<h3>Pagine interessate:</h3>'
        html += '<div class="url-list">'
        for p in group["pages"]:
            html += f'• <a href="{p["url"]}">{p["name"]}</a><br>'
        html += '</div>'

        analysis = group.get("ai_analysis") or {}
        if group.get("ai_summary"):
            impact = (analysis.get("impact") or "").upper()
            targets = analysis.get("targets") or []
            actions = analysis.get("actions") or []
            meta_bits = []
            if impact:
                meta_bits.append(f"<strong>Impatto:</strong> {xml_escape(impact)}")
            if targets:
                meta_bits.append(f"<strong>Destinatari:</strong> {xml_escape(', '.join(targets))}")
            meta_line = f"<div style='font-size: 0.9em; color: #4338ca; margin-top: 6px;'>{' | '.join(meta_bits)}</div>" if meta_bits else ""
            actions_html = ""
            if actions:
                actions_html = "<ul style='margin: 6px 0 0 18px;'>" + "".join(f"<li>{xml_escape(a)}</li>" for a in actions) + "</ul>"
            html += f'<div class="ai-summary" style="padding: 12px 16px; margin: 12px 0;"><strong>💡 Sintesi:</strong> {xml_escape(group["ai_summary"])}{meta_line}{actions_html}</div>'
        
        if group["additions"]:
            html += '<h4>✅ Aggiunte o Modifiche:</h4>'
            for item in group["additions"][:30]:
                content = item
                label = ""
                if item.startswith("[HEADER]"):
                    label = '<span class="context-header">[HEADER]</span> '
                    content = item.replace("[HEADER] ", "")
                elif item.startswith("[FOOTER]"):
                    label = '<span class="context-footer">[FOOTER]</span> '
                    content = item.replace("[FOOTER] ", "")
                
                html += f'<div class="addition">{label}{content}</div>'
            if len(group["additions"]) > 30:
                html += f'<p><em>... e altre {len(group["additions"]) - 30} righe</em></p>'

        if group["removals"]:
            html += '<h4>❌ Rimozioni:</h4>'
            for item in group["removals"][:30]:
                content = item
                label = ""
                if item.startswith("[HEADER]"):
                    label = '<span class="context-header">[HEADER]</span> '
                    content = item.replace("[HEADER] ", "")
                elif item.startswith("[FOOTER]"):
                    label = '<span class="context-footer">[FOOTER]</span> '
                    content = item.replace("[FOOTER] ", "")
                
                html += f'<div class="removal">{label}{content}</div>'
            if len(group["removals"]) > 30:
                html += f'<p><em>... e altre {len(group["removals"]) - 30} righe</em></p>'
        
        html += '</div>'

    html += """
        <hr style="margin: 40px 0; border: none; border-top: 1px solid #eee;">
        <p class="timestamp">Sistema di monitoraggio automatico ACN &amp; NIS2</p>
    </body>
    </html>
    """
    return html

def generate_rss_feed(all_results, output_path="feed.xml", max_items=50):
    """Genera un feed RSS 2.0 statico con gli ultimi aggiornamenti normativi sostanziali."""
    page_meta = {r.get("id"): r for r in (all_results or []) if r.get("id")}
    items = []

    archive_dir = "archive"
    if os.path.exists(archive_dir):
        for fname in sorted(os.listdir(archive_dir)):
            if not (fname.startswith("history_") and fname.endswith(".json")):
                continue
            page_id = fname[len("history_"):-len(".json")]
            fpath = os.path.join(archive_dir, fname)
            try:
                with open(fpath, "r", encoding="utf-8") as f:
                    history = json.load(f)
            except Exception:
                continue
            if not isinstance(history, list):
                continue

            meta = page_meta.get(page_id, {})
            page_name = meta.get("name") or page_id.replace("_", " ").title()
            for entry in history:
                if entry.get("is_minor"):
                    continue
                ts = entry.get("timestamp")
                if not ts:
                    continue
                try:
                    dt = datetime.fromisoformat(ts)
                    if dt.tzinfo is None:
                        dt = dt.replace(tzinfo=ZoneInfo("Europe/Rome"))
                except Exception:
                    continue

                summary = (entry.get("ai_summary") or "").strip()
                if not summary:
                    summary = generate_heuristic_summary(
                        page_name,
                        entry.get("additions", []),
                        entry.get("removals", [])
                    )
                analysis = entry.get("ai_analysis") or {}
                items.append({
                    "page_id": page_id,
                    "name": page_name,
                    "source_url": meta.get("url", ""),
                    "dt": dt,
                    "timestamp": ts,
                    "summary": summary,
                    "impact": analysis.get("impact", ""),
                    "targets": analysis.get("targets") or [],
                    "actions": analysis.get("actions") or [],
                    "add_count": len(entry.get("additions") or []),
                    "rem_count": len(entry.get("removals") or [])
                })

    items.sort(key=lambda x: x["dt"], reverse=True)
    items = items[:max_items]

    last_build = format_datetime(items[0]["dt"]) if items else format_datetime(get_now())

    xml_parts = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        '<rss version="2.0" xmlns:atom="http://www.w3.org/2005/Atom">',
        '  <channel>',
        '    <title>Monitor ACN NIS2 — Aggiornamenti Normativi</title>',
        f'    <link>{xml_escape(DASHBOARD_BASE_URL)}</link>',
        f'    <atom:link href="{xml_escape(DASHBOARD_BASE_URL)}feed.xml" rel="self" type="application/rss+xml" />',
        '    <description>Monitoraggio in tempo reale delle variazioni normative ACN e Direttiva NIS2 in Italia.</description>',
        '    <language>it-IT</language>',
        f'    <lastBuildDate>{xml_escape(last_build)}</lastBuildDate>'
    ]

    for item in items:
        card_link = f"{DASHBOARD_BASE_URL}#card-{item['page_id']}"
        impact_prefix = f"[{item['impact'].upper()}] " if item["impact"] else ""
        title_str = f"{impact_prefix}{item['name']}"
        guid_str = f"{item['page_id']}-{item['timestamp']}"
        pub_date = format_datetime(item["dt"])

        desc_lines = [item["summary"]]
        if item["targets"]:
            desc_lines.append(f"Destinatari: {', '.join(item['targets'])}")
        if item["actions"]:
            desc_lines.append("Azioni consigliate: " + "; ".join(item["actions"]))
        desc_lines.append(f"Variazioni rilevate: +{item['add_count']} aggiunte / -{item['rem_count']} rimozioni.")
        if item["source_url"]:
            desc_lines.append(f"Fonte ufficiale ACN: {item['source_url']}")
        desc_text = "\n".join(desc_lines)

        xml_parts.extend([
            '    <item>',
            f'      <title>{xml_escape(title_str)}</title>',
            f'      <link>{xml_escape(card_link)}</link>',
            f'      <guid isPermaLink="false">{xml_escape(guid_str)}</guid>',
            f'      <pubDate>{xml_escape(pub_date)}</pubDate>',
            f'      <description>{xml_escape(desc_text)}</description>',
            '    </item>'
        ])

    xml_parts.extend([
        '  </channel>',
        '</rss>',
        ''
    ])
    rss_content = "\n".join(xml_parts)

    # Evita scritture inutili se i contenuti degli item non sono cambiati
    if os.path.exists(output_path):
        try:
            with open(output_path, "r", encoding="utf-8") as f:
                existing = f.read()
            strip_build = lambda s: re.sub(r'<lastBuildDate>.*?</lastBuildDate>', '', s)
            if strip_build(existing) == strip_build(rss_content):
                return False
        except Exception:
            pass

    with open(output_path, "w", encoding="utf-8") as f:
        f.write(rss_content)
    print(f"✅ {output_path} aggiornato ({len(items)} eventi)")
    return True

def monitor_page(page_config, always_fetch_html=False):
    name = page_config["name"]
    url = page_config["url"]
    page_id = page_config["id"]
    is_pdf = url.lower().endswith('.pdf')

    print(f"\n--- Monitoraggio: {name} ---")
    print(f"URL: {url}")

    # Risultato per la dashboard
    result = {
        "id": page_id,
        "name": name,
        "url": url,
        "last_check": get_now().strftime('%d/%m/%Y %H:%M'),
        "status": "Inizializzato",
        "has_changes": False,
        "has_history": os.path.exists(os.path.join("archive", f"history_{page_id}.json")),
        "summary": "",
        "additions": [],
        "removals": [],
        "atti_list": [] # Elenco documenti se è la pagina Atti Generali
    }

    paths = get_state_paths(page_id)
    old_state = load_state(paths)
    old_hash = old_state["hash"]
    old_text = old_state["content"]

    needs_full_html = (
        always_fetch_html
        or page_config.get("discover_subpages")
        or "atti-generali" in url
        or "nis/la-normativa" in url
    )
    can_use_conditional = bool(old_text) and (is_pdf or not needs_full_html)
    cond_etag = old_state.get("etag") if can_use_conditional else None
    cond_last_mod = old_state.get("last_modified") if can_use_conditional else None
    new_etag = cond_etag
    new_last_mod = cond_last_mod
    raw_content = None
    header_text = None
    footer_text = None

    if is_pdf:
        current_text, error_msg, new_etag, new_last_mod = extract_pdf_text(
            url, etag=cond_etag, last_modified=cond_last_mod, return_meta=True
        )
        if current_text == "NOT_MODIFIED" and old_text:
            print(f"⚡ 304 Not Modified (PDF invariato in cache HTTP): {name}")
            current_text = old_text
            error_msg = None
        raw_content = current_text
        if error_msg:
            # Se è un falso PDF (pagina HTML), nascondilo dalla dashboard ignorandolo
            if "non restituisce un PDF" in error_msg:
                return [], None, None, None
            result["status"] = f"Errore: {error_msg}"
            result["summary"] = error_msg
    else:
        raw_content, status_code, new_etag, new_last_mod = get_page_content(
            url, etag=cond_etag, last_modified=cond_last_mod, return_meta=True
        )
        if status_code == 304 and old_text:
            print(f"⚡ 304 Not Modified (HTML invariato in cache HTTP): {name}")
            current_text = old_text
        elif raw_content:
            current_text, header_text, footer_text = clean_html(raw_content, extract_parts=True)
        else:
            current_text = None
            result["status"] = "Errore download/lettura"

    if not current_text:
        return [], result, None, None

    # Se è la pagina Atti Generali, estraiamo la lista documenti
    if raw_content and "atti-generali" in url:
        result["atti_list"] = extract_document_list(raw_content)
        print(f"📊 Estratti {len(result['atti_list'])} documenti dalla lista atti")

    # Se è la pagina NIS La Normativa, estraiamo le scadenze e la timeline NIS2, oltre agli atti/determine specifici NIS2
    if raw_content and "nis/la-normativa" in url:
        result["scadenze"] = parse_scadenze(raw_content)
        result["nis_atti"] = extract_nis_documents_from_html(raw_content, url)
        print(f"📅 Estratte {len(result['scadenze'])} scadenze NIS2 e {len(result['nis_atti'])} determine/provvedimenti NIS2")

    # Scoperta sub-pagine e PDF (solo per pagine HTML)
    discovered_urls = []
    if not is_pdf and raw_content:
        if page_config.get("discover_subpages") and page_config.get("subpage_pattern"):
            discovered_urls = discover_links(raw_content, url, page_config["subpage_pattern"])

        # Trova anche i PDF nella pagina
        pdf_links = re.findall(r'href="([^"]+\.pdf)"', raw_content, re.IGNORECASE)
        for pdf in pdf_links:
            discovered_urls.append(urljoin(url, pdf))

    current_hash = hashlib.sha256(current_text.encode('utf-8')).hexdigest()

    # Logica dei 15 giorni
    change_date_str = old_state.get("last_change_date")
    is_within_15_days = False
    if change_date_str:
        change_date = datetime.fromisoformat(change_date_str)
        days_since = (get_now().replace(tzinfo=None) - change_date.replace(tzinfo=None)).days
        if days_since <= 15:
            is_within_15_days = True
            result["last_change_date"] = change_date.strftime('%d/%m/%Y %H:%M')

    if old_hash and old_text:
        if current_hash != old_hash:
            print(f"⚠️ MODIFICHE RILEVATE per {name}!")
            additions, removals = generate_detailed_diff(old_text, current_text)
            diff_blocks = generate_context_diff(old_text, current_text)
            classification = classify_change(name, additions, removals)
            is_minor = classification["is_minor"]

            # Salva la versione precedente per il confronto completo Prima/Dopo
            try:
                with open(f"page_prev_content_{page_id}.txt", "w", encoding="utf-8") as f:
                    f.write(old_text)
            except Exception as e:
                print(f"Errore salvataggio testo precedente {page_id}: {e}")

            ai_summary, ai_analysis = get_page_ai_analysis(
                name, additions, removals, diff_blocks=diff_blocks, url=url, is_minor=is_minor
            )

            # Salva nello storico permanente
            append_to_history(
                page_id, name, url, additions, removals, ai_summary,
                is_minor=is_minor, diff_blocks=diff_blocks, ai_analysis=ai_analysis
            )
            result["has_history"] = True

            now_str = get_now().isoformat()
            result["has_changes"] = True
            result["is_minor"] = is_minor
            result["status"] = "Modificato (Minore)" if is_minor else "Modificato"
            result["summary"] = ai_summary or f"+{len(additions)} aggiunte, -{len(removals)} rimozioni"
            result["additions"] = additions
            result["removals"] = removals
            result["diff_blocks"] = diff_blocks
            result["ai_summary"] = ai_summary
            result["ai_analysis"] = ai_analysis
            result["last_change_date"] = get_now().strftime('%d/%m/%Y %H:%M')

            save_state(
                paths, current_hash, current_text, now_str, additions, removals, ai_summary,
                is_minor=is_minor, diff_blocks=diff_blocks, etag=new_etag, last_modified=new_last_mod,
                ai_analysis=ai_analysis
            )
        else:
            print(f"✅ Nessuna modifica per {name}")
            if is_within_15_days:
                result["has_changes"] = True
                result["additions"] = old_state.get("last_additions", [])
                result["removals"] = old_state.get("last_removals", [])
                result["diff_blocks"] = old_state.get("diff_blocks", [])

                classification = classify_change(name, result["additions"], result["removals"])
                is_minor = classification["is_minor"]
                result["is_minor"] = is_minor
                result["status"] = "Modificato (Minore - Recente)" if is_minor else "Modificato (Recente)"

                ai_sum = (old_state.get("ai_summary") or "").strip()
                is_stale_generic = any(s in ai_sum.lower() for s in ["aggiornate le risposte", "chiarimenti nella sezione faq", "aggiornati i chiarimenti", "risposte e i chiarimenti"])
                if not ai_sum or (is_minor and is_stale_generic):
                    if result["additions"] or result["removals"]:
                        ai_sum = generate_heuristic_summary(name, result["additions"], result["removals"])
                result["ai_summary"] = ai_sum
                if old_state.get("ai_analysis") is not None:
                    result["ai_analysis"] = old_state.get("ai_analysis")
                result["summary"] = ai_sum or f"+{len(result['additions'])} aggiunte, -{len(result['removals'])} rimozioni"
                save_state(
                    paths, current_hash, current_text,
                    additions=result["additions"], removals=result["removals"],
                    ai_summary=ai_sum, is_minor=is_minor, diff_blocks=result["diff_blocks"],
                    etag=new_etag, last_modified=new_last_mod
                )
            else:
                result["status"] = "Nessuna modifica"
                result["has_changes"] = False
                result["is_minor"] = False
                save_state(paths, current_hash, current_text, etag=new_etag, last_modified=new_last_mod)
    else:
        print(f"📝 Prima esecuzione per {name} - salvataggio stato")
        now_iso = get_now().isoformat()
        now_fmt = get_now().strftime('%d/%m/%Y %H:%M')
        init_summary = generate_heuristic_summary(name, ["[NUOVA RISORSA]"], [])
        save_state(
            paths, current_hash, current_text, last_change_date=now_iso,
            ai_summary=init_summary, is_minor=False, diff_blocks=[],
            etag=new_etag, last_modified=new_last_mod
        )
        result["status"] = "Nuova risorsa aggiunta"
        result["last_change_date"] = now_fmt
        result["ai_summary"] = init_summary
        result["summary"] = init_summary
        result["is_minor"] = False
        result["diff_blocks"] = []

    return sorted(set(discovered_urls)), result, header_text, footer_text

def check_text_component(name, page_id, current_text, source_url):
    """Funzione helper per monitorare stringhe di testo generiche come Header e Footer"""
    if not current_text: return None
    
    result = {
        "id": page_id,
        "name": name,
        "url": source_url,
        "last_check": get_now().strftime('%d/%m/%Y %H:%M'),
        "status": "Inizializzato",
        "has_changes": False,
        "has_history": os.path.exists(os.path.join("archive", f"history_{page_id}.json")),
        "summary": "",
        "additions": [],
        "removals": [],
        "atti_list": [],
        "is_minor": True,
        "diff_blocks": []
    }
    
    current_hash = hashlib.sha256(current_text.encode('utf-8')).hexdigest()
    paths = get_state_paths(page_id)
    old_state = load_state(paths)
    old_hash = old_state["hash"]
    old_text = old_state["content"]
    
    change_date_str = old_state.get("last_change_date")
    is_within_15_days = False
    if change_date_str:
        change_date = datetime.fromisoformat(change_date_str)
        if (get_now().replace(tzinfo=None) - change_date.replace(tzinfo=None)).days <= 15:
            is_within_15_days = True
            result["last_change_date"] = change_date.strftime('%d/%m/%Y %H:%M')

    if old_hash and old_text:
        if current_hash != old_hash:
            additions, removals = generate_detailed_diff(old_text, current_text)
            diff_blocks = generate_context_diff(old_text, current_text)
            classification = classify_change(name, additions, removals)
            is_minor = classification["is_minor"]
            
            try:
                with open(f"page_prev_content_{page_id}.txt", "w", encoding="utf-8") as f:
                    f.write(old_text)
            except Exception as e:
                print(f"Errore salvataggio testo precedente component {page_id}: {e}")
                
            ai_summary, ai_analysis = get_page_ai_analysis(
                name, additions, removals, diff_blocks=diff_blocks, url=source_url, is_minor=is_minor
            )
            append_to_history(
                page_id, name, source_url, additions, removals, ai_summary,
                is_minor=is_minor, diff_blocks=diff_blocks, ai_analysis=ai_analysis
            )
            result["has_history"] = True
            result["has_changes"] = True
            result["is_minor"] = is_minor
            result["status"] = "Modificato (Minore)" if is_minor else "Modificato"
            result["summary"] = ai_summary or f"+{len(additions)} aggiunte, -{len(removals)} rimozioni"
            result["additions"] = additions
            result["removals"] = removals
            result["diff_blocks"] = diff_blocks
            result["ai_summary"] = ai_summary
            result["ai_analysis"] = ai_analysis
            result["last_change_date"] = get_now().strftime('%d/%m/%Y %H:%M')
            save_state(
                paths, current_hash, current_text, get_now().isoformat(), additions, removals,
                ai_summary, is_minor=is_minor, diff_blocks=diff_blocks, ai_analysis=ai_analysis
            )
        else:
            if is_within_15_days:
                result["has_changes"] = True
                result["additions"] = old_state.get("last_additions", [])
                result["removals"] = old_state.get("last_removals", [])
                result["diff_blocks"] = old_state.get("diff_blocks", [])
                classification = classify_change(name, result["additions"], result["removals"])
                is_minor = classification["is_minor"]
                result["is_minor"] = is_minor
                result["status"] = "Modificato (Minore - Recente)" if is_minor else "Modificato (Recente)"
                ai_sum = (old_state.get("ai_summary") or "").strip()
                is_stale_generic = any(s in ai_sum.lower() for s in ["aggiornate le risposte", "chiarimenti nella sezione faq", "aggiornati i chiarimenti", "risposte e i chiarimenti"])
                if not ai_sum or (is_minor and is_stale_generic):
                    if result["additions"] or result["removals"]:
                        ai_sum = generate_heuristic_summary(name, result["additions"], result["removals"])
                result["ai_summary"] = ai_sum
                if old_state.get("ai_analysis") is not None:
                    result["ai_analysis"] = old_state.get("ai_analysis")
                result["summary"] = ai_sum or f"+{len(result['additions'])} aggiunte, -{len(result['removals'])} rimozioni"
                save_state(paths, current_hash, current_text, additions=result["additions"], removals=result["removals"], ai_summary=ai_sum, is_minor=is_minor, diff_blocks=result["diff_blocks"])
            else:
                result["status"] = "Nessuna modifica"
                result["has_changes"] = False
                result["is_minor"] = False
                save_state(paths, current_hash, current_text)
    else:
        now_iso = get_now().isoformat()
        init_summary = generate_heuristic_summary(name, ["[NUOVA RISORSA]"], [])
        save_state(paths, current_hash, current_text, last_change_date=now_iso, ai_summary=init_summary, is_minor=True, diff_blocks=[])
        result["status"] = "Nuova risorsa aggiunta"
        result["last_change_date"] = get_now().strftime('%d/%m/%Y %H:%M')
        result["ai_summary"] = init_summary
        result["summary"] = init_summary
        result["is_minor"] = True
        result["diff_blocks"] = []
    
    return result

def _build_discovered_page_config(d_url):
    is_pdf = d_url.lower().endswith('.pdf')
    url_slug = d_url.strip('/').split('/')[-1]
    if is_pdf:
        return {
            "name": f"📄 PDF: {url_slug}",
            "url": d_url,
            "id": f"pdf_{hashlib.md5(d_url.encode()).hexdigest()[:10]}"
        }
    prefix = "NIS" if "/portale/nis/" in d_url else "FAQ NIS"
    return {
        "name": f"{prefix}: {url_slug.replace('-', ' ').title()}",
        "url": d_url,
        "id": f"{prefix.lower().replace(' ', '_')}_{url_slug.replace('-', '_')}"
    }

def _strip_volatile_fields(status_payload):
    """Rimuove i timestamp di solo polling (last_update, last_check) per evitare commit inutili."""
    if not isinstance(status_payload, dict):
        return None
    cleaned_pages = []
    for p in status_payload.get("pages", []):
        p_copy = dict(p)
        p_copy.pop("last_check", None)
        cleaned_pages.append(p_copy)
    cleaned_pages.sort(key=lambda r: r.get("id", ""))
    return {
        "global_summary": status_payload.get("global_summary", ""),
        "scadenze": status_payload.get("scadenze", []),
        "pages": cleaned_pages
    }

def main():
    print(f"=== Inizio sessione monitoraggio: {get_now()} ===")

    processed_urls = set()
    pending_pages = [dict(p) for p in PAGES_TO_MONITOR]
    all_results = []
    global_components_checked = False
    is_root_wave = True

    while pending_pages:
        wave = []
        for p in pending_pages:
            if p["url"] not in processed_urls:
                processed_urls.add(p["url"])
                wave.append(p)
        if not wave:
            break

        wave_outputs = [None] * len(wave)
        with ThreadPoolExecutor(max_workers=4) as executor:
            future_to_idx = {
                executor.submit(monitor_page, page, is_root_wave and idx == 0): idx
                for idx, page in enumerate(wave)
            }
            for future in as_completed(future_to_idx):
                idx = future_to_idx[future]
                try:
                    wave_outputs[idx] = future.result()
                except Exception as e:
                    print(f"❌ Errore durante monitoraggio {wave[idx].get('url')}: {e}")
                    wave_outputs[idx] = ([], None, None, None)

        next_urls = []
        for idx, output in enumerate(wave_outputs):
            if not output:
                continue
            discovered, res, h_text, f_text = output
            if res is not None:
                all_results.append(res)

            if h_text and f_text and not global_components_checked:
                print("\n--- Monitoraggio Componenti Globali ---")
                res_h = check_text_component("Header Globale ACN", "global_header", h_text, wave[idx]["url"])
                res_f = check_text_component("Footer Globale ACN", "global_footer", f_text, wave[idx]["url"])
                if res_h: all_results.append(res_h)
                if res_f: all_results.append(res_f)
                global_components_checked = True

            for d_url in discovered:
                if d_url not in processed_urls:
                    next_urls.append(d_url)

        is_root_wave = False
        pending_pages = [_build_discovered_page_config(u) for u in sorted(set(next_urls))]

    # Ordine deterministico delle risorse
    all_results.sort(key=lambda r: r.get("id", ""))

    # Gestione notifiche consolidate (notifica solo modifiche fresche, non quelle già notificate nei 15 giorni precedenti)
    results_with_changes = [r for r in all_results if r.get("has_changes") and not r.get("status") == "Nessuna modifica" and "Recente" not in r.get("status")]

    # Includiamo anche i "Nuova risorsa aggiunta" se vogliamo notificarli
    new_resources = [r for r in all_results if r.get("status") == "Nuova risorsa aggiunta"]

    ai_summary = None
    if results_with_changes or new_resources:
        print(f"\n📧 Preparazione invio notifiche per {len(results_with_changes)} modifiche...")

        # Per le nuove risorse, creiamo dei fake "additions" per il report
        for nr in new_resources:
            nr["has_changes"] = True
            nr["additions"] = ["[NUOVA RISORSA] Contenuto inizializzato correttamente"]
            nr["removals"] = []
            results_with_changes.append(nr)

        subject = f"🔔 Monitor ACN: {len(results_with_changes)} modifiche rilevate - {get_now().strftime('%d/%m/%Y %H:%M')}"

        # Ottieni il riassunto AI una sola volta
        ai_summary = get_ai_summary(results_with_changes)

        # Invia Email
        html_report = generate_summary_report(results_with_changes, ai_summary)
        send_email(html_report, subject)

        # Invia Telegram
        send_telegram_notification(results_with_changes, ai_summary)

        # Invia Notifiche Push iOS (OneSignal)
        send_onesignal_notification(results_with_changes, ai_summary)

        # Invia Webhook opzionali (Slack / Microsoft Teams / Discord)
        send_webhook_notifications(results_with_changes, ai_summary)
    else:
        print("\n✅ Nessuna nuova modifica rilevante da notificare.")

    # Recupera eventuale global_summary e status precedente
    old_status = None
    existing_global_summary = ""
    if os.path.exists("status.json"):
        try:
            with open("status.json", "r", encoding="utf-8") as f:
                old_status = json.load(f)
                existing_global_summary = old_status.get("global_summary", "")
        except Exception:
            pass

    current_global_summary = ai_summary if (results_with_changes or new_resources) and ai_summary else existing_global_summary

    # Recupera scadenze estratte
    all_scadenze = []
    for p in all_results:
        if p.get("scadenze"):
            all_scadenze.extend(p["scadenze"])

    # Integrazione: Aggiungi gli atti/determine specifici NIS2 (es. Determina 314287/2026, CVD 301868)
    # dentro atti_list della pagina 'atti_generali' se non già presenti
    atti_page = next((p for p in all_results if p.get("id") == "atti_generali"), None)
    if atti_page is not None and "atti_list" in atti_page:
        existing_urls = {a.get("url", "").rstrip("/") for a in atti_page["atti_list"]}
        new_nis_atti = []
        for p in all_results:
            for atto in p.get("nis_atti", []):
                u = atto.get("url", "").rstrip("/")
                if u and u not in existing_urls:
                    new_nis_atti.append(atto)
                    existing_urls.add(u)

        if new_nis_atti:
            print(f"🔗 Integrati {len(new_nis_atti)} atti NIS2 (es. Determina 314287/2026) in Documentazione Generale")
            atti_page["atti_list"] = new_nis_atti + atti_page["atti_list"]

    new_status_payload = {
        "last_update": get_now().strftime('%d/%m/%Y %H:%M'),
        "global_summary": current_global_summary,
        "scadenze": all_scadenze,
        "pages": all_results
    }

    # Salva status.json SOLO se ci sono variazioni semantiche reali (evita commit spam)
    if old_status is not None and _strip_volatile_fields(old_status) == _strip_volatile_fields(new_status_payload):
        print("\n⚡ Nessuna variazione semantica in status.json: salto scrittura file.")
    else:
        try:
            with open("status.json", "w", encoding="utf-8") as f:
                json.dump(new_status_payload, f, indent=2)
            print("\n✅ status.json aggiornato correttamente")
        except Exception as e:
            print(f"\n❌ Errore salvataggio status.json: {e}")

    # Aggiorna feed RSS statico (scrive solo se cambia contenuto)
    generate_rss_feed(all_results)

    print(f"\n=== Fine sessione: {get_now()} ===")

if __name__ == "__main__":
    main()
