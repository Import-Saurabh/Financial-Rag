"""
Screener.in Fallback Document Scraper & Ingestion Tracker.

Used when Lambda API / MinIO fails to return filings for a stock symbol, or
when an admin searches Screener.in directly from the Admin Panel to discover
and ingest Annual Reports, Concall Transcripts, and Investor Presentations.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import os
import re
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Set, Tuple
from urllib.parse import urlparse

import requests
from bs4 import BeautifulSoup

log = logging.getLogger(__name__)

SCREENER_BASE = "https://www.screener.in"
_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)
_YEAR_RE = re.compile(r"(?<!\d)(20\d{2})(?!\d)")
_PERIOD_RE = re.compile(r"\b(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)\s+(20\d{2})\b", re.I)
_SAFE_FILE_RE = re.compile(r"[^\w.\-]+")
_TRACKER_LOCK = threading.Lock()


def _default_wiki_dir() -> Path:
    return Path(__file__).resolve().parent.parent / "data" / "openkb_wiki"


def _tracker_path(wiki_dir: Optional[str | Path] = None) -> Path:
    root = Path(wiki_dir) if wiki_dir else _default_wiki_dir()
    return root / ".openkb" / "screener_ingested.json"


def _url_hash(url: str) -> str:
    return hashlib.sha256((url or "").strip().encode("utf-8")).hexdigest()[:16]


def _load_tracker(wiki_dir: Optional[str | Path] = None) -> Dict[str, Any]:
    path = _tracker_path(wiki_dir)
    if not path.exists():
        return {"by_url_hash": {}, "by_doc_name": {}}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            data.setdefault("by_url_hash", {})
            data.setdefault("by_doc_name", {})
            return data
    except Exception as exc:
        log.warning(f"[screener] Failed reading tracker {path}: {exc}")
    return {"by_url_hash": {}, "by_doc_name": {}}


def _save_tracker(data: Dict[str, Any], wiki_dir: Optional[str | Path] = None) -> None:
    path = _tracker_path(wiki_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")


def record_screener_ingested(
    *,
    url: str,
    symbol: str,
    doc_name: str,
    doc_type: str,
    title: str = "",
    year: int = 0,
    period_label: str = "",
    pages_processed: int = 0,
    ingest_mode: str = "",
    ingest_model: str = "",
    wiki_dir: Optional[str | Path] = None,
) -> Dict[str, Any]:
    """Persistently record a Screener.in document as ingested."""
    uhash = _url_hash(url)
    entry = {
        "url": url,
        "url_hash": uhash,
        "symbol": (symbol or "GENERAL").upper(),
        "doc_name": doc_name,
        "doc_type": doc_type,
        "title": title,
        "year": int(year or 0),
        "period_label": period_label,
        "pages_processed": int(pages_processed or 0),
        "ingest_mode": ingest_mode,
        "ingest_model": ingest_model,
        "ingested_at": time.strftime("%Y-%m-%d %H:%M:%S"),
    }
    with _TRACKER_LOCK:
        data = _load_tracker(wiki_dir)
        data["by_url_hash"][uhash] = entry
        if doc_name:
            data["by_doc_name"][doc_name] = entry
        _save_tracker(data, wiki_dir)
    return entry


def list_screener_ingested(
    symbol: Optional[str] = None,
    wiki_dir: Optional[str | Path] = None,
) -> List[Dict[str, Any]]:
    """Return tracked Screener-ingested documents (newest first)."""
    with _TRACKER_LOCK:
        data = _load_tracker(wiki_dir)
    entries = list(data.get("by_url_hash", {}).values())
    if symbol:
        target = symbol.strip().upper()
        entries = [e for e in entries if (e.get("symbol") or "").upper() == target]
    entries.sort(key=lambda e: e.get("ingested_at", ""), reverse=True)
    return entries


def _existing_ingested_doc_names(wiki_dir: Optional[str | Path] = None) -> Set[str]:
    root = Path(wiki_dir) if wiki_dir else _default_wiki_dir()
    names: Set[str] = set()
    summaries_dir = root / "wiki" / "summaries"
    if summaries_dir.exists():
        for md in summaries_dir.glob("*.md"):
            names.add(md.stem.lower())
    db_path = root / ".openkb" / "pageindex.db"
    if db_path.exists():
        try:
            with contextlib.closing(sqlite3.connect(str(db_path))) as conn:
                rows = conn.execute("SELECT doc_name FROM documents").fetchall()
            for (dname,) in rows:
                if dname:
                    names.add(str(dname).lower())
        except Exception:
            pass
    return names


def _build_canonical_filename(
    symbol: str,
    doc_type: str,
    year: int,
    period_label: str,
    link_kind: str,
    url: str,
) -> str:
    sym = re.sub(r"[^A-Z0-9_&-]", "", (symbol or "GENERAL").upper()) or "GENERAL"
    if doc_type == "annual_report":
        yr_part = str(year) if year else "Unknown"
        return f"{sym}_{yr_part}_Annual_Report.pdf"

    period_clean = _SAFE_FILE_RE.sub("_", (period_label or "").strip()).strip("_")
    if not period_clean and year:
        period_clean = str(year)
    kind_suffix = "PPT" if link_kind.upper() == "PPT" else "Transcript"
    short_hash = _url_hash(url)[:6]
    if period_clean:
        return f"{sym}_{period_clean}_{kind_suffix}_{short_hash}.pdf"
    return f"{sym}_Concall_{kind_suffix}_{short_hash}.pdf"


def parse_screener_documents_html(
    html_text: str,
    *,
    symbol: str,
    screener_url: str = "",
    include_ppts: bool = True,
) -> Dict[str, Any]:
    """Parse Screener.in company page HTML into structured Annual Report & Concall items."""
    soup = BeautifulSoup(html_text or "", "html.parser")

    h1 = soup.find("h1")
    company_name = h1.get_text(" ", strip=True) if h1 else symbol.upper()

    docs_section = soup.find(id="documents")
    if not docs_section:
        return {
            "symbol": symbol.upper(),
            "company_name": company_name,
            "screener_url": screener_url,
            "documents": [],
        }

    items: List[Dict[str, Any]] = []
    seen_urls: Set[str] = set()

    for block in docs_section.select(".documents"):
        hdr = block.find(["h3", "h4"])
        section_title = (hdr.get_text(" ", strip=True) if hdr else "").lower()

        is_annual = "annual" in section_title
        is_concall = "concall" in section_title
        if not (is_annual or is_concall):
            continue

        for li in block.find_all("li"):
            li_text = li.get_text(" ", strip=True)
            links = li.find_all("a", href=True)
            if not links:
                continue

            if is_annual:
                for a in links:
                    href = str(a["href"]).strip()
                    label = a.get_text(" ", strip=True)
                    if not href or href.startswith("#") or "ai summary" in label.lower():
                        continue
                    if href in seen_urls:
                        continue
                    seen_urls.add(href)
                    m_yr = _YEAR_RE.search(label) or _YEAR_RE.search(li_text)
                    yr = int(m_yr.group(1)) if m_yr else 0
                    src_tag = ""
                    low_li = li_text.lower()
                    if "from bse" in low_li:
                        src_tag = "BSE"
                    elif "from nse" in low_li:
                        src_tag = "NSE"
                    filename = _build_canonical_filename(
                        symbol, "annual_report", yr, f"FY{yr}" if yr else "", "Annual Report", href
                    )
                    items.append({
                        "title": label or f"Annual Report {yr or ''}".strip(),
                        "symbol": symbol.upper(),
                        "doc_type": "annual_report",
                        "doc_type_label": "Annual Report",
                        "link_kind": "Annual Report",
                        "year": yr,
                        "period_label": f"FY{yr}" if yr else "",
                        "source": src_tag or "Screener.in",
                        "url": href,
                        "url_hash": _url_hash(href),
                        "filename": filename,
                        "doc_name": Path(filename).stem,
                    })

            elif is_concall:
                m_per = _PERIOD_RE.search(li_text)
                period_label = f"{m_per.group(1).title()} {m_per.group(2)}" if m_per else ""
                m_yr = _YEAR_RE.search(li_text)
                yr = int(m_per.group(2)) if m_per else (int(m_yr.group(1)) if m_yr else 0)

                for a in links:
                    href = str(a["href"]).strip()
                    label = a.get_text(" ", strip=True)
                    low_label = label.lower()
                    low_href = href.lower()
                    # Skip audio recordings (.mp3 / REC) and non-PDF summary pills
                    if not href or href.startswith("#") or low_label in ("rec", "ai summary", "notes"):
                        continue
                    if low_href.endswith((".mp3", ".wav", ".m4a", ".mp4")):
                        continue
                    if "ppt" in low_label and not include_ppts:
                        continue
                    if "transcript" not in low_label and "ppt" not in low_label:
                        continue
                    if href in seen_urls:
                        continue
                    seen_urls.add(href)

                    link_kind = "PPT" if "ppt" in low_label else "Transcript"
                    title_prefix = period_label or (f"FY{yr}" if yr else "Concall")
                    title = f"{title_prefix} {link_kind}".strip()
                    filename = _build_canonical_filename(
                        symbol, "concall", yr, period_label, link_kind, href
                    )
                    items.append({
                        "title": title,
                        "symbol": symbol.upper(),
                        "doc_type": "concall",
                        "doc_type_label": f"Concall {link_kind}",
                        "link_kind": link_kind,
                        "year": yr,
                        "period_label": period_label,
                        "source": "Screener.in",
                        "url": href,
                        "url_hash": _url_hash(href),
                        "filename": filename,
                        "doc_name": Path(filename).stem,
                    })

    return {
        "symbol": symbol.upper(),
        "company_name": company_name,
        "screener_url": screener_url,
        "documents": items,
    }


def _annotate_ingested_status(
    documents: List[Dict[str, Any]],
    wiki_dir: Optional[str | Path] = None,
) -> List[Dict[str, Any]]:
    with _TRACKER_LOCK:
        tracker = _load_tracker(wiki_dir)
    by_hash = tracker.get("by_url_hash", {})
    by_doc = tracker.get("by_doc_name", {})
    existing_names = _existing_ingested_doc_names(wiki_dir)

    for item in documents:
        uhash = item.get("url_hash") or _url_hash(item.get("url", ""))
        dname = item.get("doc_name") or Path(item.get("filename", "")).stem
        tracked = by_hash.get(uhash) or by_doc.get(dname)
        is_in_kb = dname.lower() in existing_names
        if tracked:
            item["ingested"] = True
            item["status"] = "ingested"
            item["ingested_at"] = tracked.get("ingested_at", "")
            item["pages_processed"] = tracked.get("pages_processed", 0)
            item["ingest_mode"] = tracked.get("ingest_mode", "")
        elif is_in_kb:
            item["ingested"] = True
            item["status"] = "ingested"
            item["ingested_at"] = ""
            item["pages_processed"] = 0
            item["ingest_mode"] = "pageindex"
        else:
            item["ingested"] = False
            item["status"] = "pending"
            item["ingested_at"] = ""
            item["pages_processed"] = 0
            item["ingest_mode"] = ""
    return documents


def resolve_screener_company(
    symbol_or_query: str,
    *,
    session: Optional[requests.Session] = None,
    timeout: int = 12,
) -> Tuple[str, str, str]:
    """Resolve a symbol or company query into ``(canonical_symbol, company_name, screener_page_url)``."""
    raw = (symbol_or_query or "").strip()
    if not raw:
        raise ValueError("Symbol or company query is required")

    sess = session or requests.Session()
    headers = {"User-Agent": _USER_AGENT, "Accept": "text/html,application/json"}

    # Try local EntityRegistry first if user passed a company name like "Hindustan Aeronautics"
    candidate_sym = raw.upper() if re.fullmatch(r"[A-Za-z0-9&\-]{2,20}", raw) else ""
    if not candidate_sym:
        try:
            from agent.entity_registry import resolve_entity

            resolved = resolve_entity(raw)
            if resolved:
                candidate_sym = resolved[0].upper()
        except Exception:
            pass

    if candidate_sym:
        for suffix in (f"/company/{candidate_sym}/consolidated/", f"/company/{candidate_sym}/"):
            url = f"{SCREENER_BASE}{suffix}"
            try:
                resp = sess.get(url, headers=headers, timeout=timeout)
                if resp.status_code == 200 and 'id="documents"' in resp.text:
                    return candidate_sym, candidate_sym, url
            except requests.RequestException:
                continue

    # Fallback: Screener's company search API
    search_resp = sess.get(
        f"{SCREENER_BASE}/api/company/search/",
        params={"q": raw},
        headers=headers,
        timeout=timeout,
    )
    search_resp.raise_for_status()
    results = search_resp.json() or []
    if not results:
        raise LookupError(f"No company found on Screener.in matching '{raw}'")

    first = results[0]
    rel_url = str(first.get("url") or "").strip()
    if not rel_url:
        raise LookupError(f"Screener.in returned empty URL for '{raw}'")

    m_sym = re.search(r"/company/([^/]+)/", rel_url)
    resolved_sym = (m_sym.group(1) if m_sym else (candidate_sym or raw)).upper()
    company_name = str(first.get("name") or resolved_sym).strip()
    full_url = f"{SCREENER_BASE}{rel_url}" if rel_url.startswith("/") else rel_url
    return resolved_sym, company_name, full_url


def scrape_screener_documents(
    symbol_or_query: str,
    *,
    include_ppts: bool = True,
    wiki_dir: Optional[str | Path] = None,
    session: Optional[requests.Session] = None,
    timeout: int = 15,
) -> Dict[str, Any]:
    """Fetch Screener.in documents for ``symbol_or_query`` and annotate ingestion status."""
    sess = session or requests.Session()
    headers = {"User-Agent": _USER_AGENT, "Accept": "text/html,application/xhtml+xml"}

    sym, company_name, page_url = resolve_screener_company(
        symbol_or_query, session=sess, timeout=timeout
    )
    resp = sess.get(page_url, headers=headers, timeout=timeout)
    resp.raise_for_status()

    parsed = parse_screener_documents_html(
        resp.text,
        symbol=sym,
        screener_url=page_url,
        include_ppts=include_ppts,
    )
    if company_name and parsed.get("company_name") == sym:
        parsed["company_name"] = company_name

    docs = _annotate_ingested_status(parsed["documents"], wiki_dir=wiki_dir)
    ingested_count = sum(1 for d in docs if d.get("ingested"))
    return {
        "symbol": parsed["symbol"],
        "company_name": parsed["company_name"],
        "screener_url": parsed["screener_url"],
        "source": "screener",
        "documents": docs,
        "total": len(docs),
        "ingested_count": ingested_count,
        "pending_count": len(docs) - ingested_count,
    }


def download_screener_pdf(
    url: str,
    *,
    session: Optional[requests.Session] = None,
    timeout: int = 45,
) -> bytes:
    """Download a PDF linked from Screener.in (BSE/NSE/corporate website) and verify PDF bytes."""
    if not url or not url.strip().lower().startswith(("http://", "https://")):
        raise ValueError(f"Invalid document URL: {url}")

    parsed = urlparse(url)
    host = (parsed.netloc or "").lower()
    referer = f"{SCREENER_BASE}/"
    if "bseindia.com" in host:
        referer = "https://www.bseindia.com/"
    elif "nseindia.com" in host:
        referer = "https://www.nseindia.com/"

    headers = {
        "User-Agent": _USER_AGENT,
        "Accept": "application/pdf,application/octet-stream,*/*;q=0.8",
        "Referer": referer,
    }
    sess = session or requests.Session()
    resp = sess.get(url, headers=headers, timeout=timeout, allow_redirects=True)
    resp.raise_for_status()

    data = resp.content
    if not data:
        raise ValueError(f"Downloaded 0 bytes from {url}")
    if not data[:8].lstrip().startswith(b"%PDF"):
        ctype = resp.headers.get("content-type", "")
        if "pdf" not in ctype.lower():
            raise ValueError(
                f"URL did not return a PDF file (content-type={ctype!r}, starts with {data[:32]!r})"
            )
    return data


def fetch_documents_with_fallback(
    symbol: str,
    *,
    primary_loader: Callable[[str], List[Dict[str, Any]]],
    include_ppts: bool = True,
    wiki_dir: Optional[str | Path] = None,
    session: Optional[requests.Session] = None,
) -> Dict[str, Any]:
    """
    Try ``primary_loader(symbol)`` (e.g. Lambda/MinIO catalog) first; if it fails or
    returns no documents for ``symbol``, automatically fall back to Screener.in scraping.
    """
    primary_error: Optional[str] = None
    try:
        primary_docs = primary_loader(symbol) or []
        if primary_docs:
            return {
                "symbol": symbol.upper(),
                "source": "lambda_minio",
                "fallback_triggered": False,
                "primary_error": None,
                "documents": primary_docs,
                "total": len(primary_docs),
            }
    except Exception as exc:
        primary_error = str(exc)
        log.warning(f"[screener] Primary document retrieval failed for {symbol}: {exc}; falling back to Screener.in")

    scraped = scrape_screener_documents(
        symbol,
        include_ppts=include_ppts,
        wiki_dir=wiki_dir,
        session=session,
    )
    scraped["fallback_triggered"] = True
    scraped["primary_error"] = primary_error
    return scraped
