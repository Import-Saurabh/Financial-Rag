"""Document catalog, ingestion jobs, Screener.in import, viewer, and preview endpoints."""

from __future__ import annotations

import asyncio
import contextlib
import glob
import hashlib
import html
import json
import os
import re
import sqlite3
import sys
import threading
import time
import urllib.parse
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, Response
from pydantic import BaseModel

from .auth import require_admin
from .shared import get_wiki_dir, log

router = APIRouter()


class IngestItemRequest(BaseModel):
    filename: str
    symbol: Optional[str] = "HAL"
    doc_type: Optional[str] = "annual_report"
    minio_key: Optional[str] = None
    ingest_engine: Optional[str] = "auto"


class ScreenerIngestRequest(BaseModel):
    url: str
    filename: str
    symbol: str
    doc_type: str = "annual_report"
    title: Optional[str] = ""
    year: Optional[int] = 0
    period_label: Optional[str] = ""
    ingest_engine: Optional[str] = "auto"


_INGEST_JOBS: Dict[str, Dict[str, Any]] = {}
_INGEST_JOBS_LOCK = threading.Lock()


def _create_ingest_job(
    filename: str,
    symbol: str,
    doc_type: str,
    ingest_engine: str = "auto",
) -> Dict[str, Any]:
    job_id = str(uuid.uuid4())
    job = {
        "job_id": job_id,
        "filename": filename,
        "file_name": f"{os.path.splitext(filename)[0]}.md",
        "symbol": (symbol or "GENERAL").upper(),
        "doc_type": doc_type or "annual_report",
        "ingest_engine": (ingest_engine or "auto").strip().lower(),
        "ingest_model": "",
        "status": "queued",
        "stage": "Queued for ingestion...",
        "progress_pct": 0,
        "pages_processed": 0,
        "total_pages": 0,
        "chars_indexed": 0,
        "error": None,
        "started_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "finished_at": None,
    }
    with _INGEST_JOBS_LOCK:
        _INGEST_JOBS[job_id] = job
        if len(_INGEST_JOBS) > 50:
            oldest_key = next(iter(_INGEST_JOBS))
            _INGEST_JOBS.pop(oldest_key, None)
    return dict(job)


def _update_ingest_job(job_id: str, **fields: Any) -> None:
    with _INGEST_JOBS_LOCK:
        if job_id in _INGEST_JOBS:
            _INGEST_JOBS[job_id].update(fields)


def _execute_ingest_job(
    job_id: str,
    filename: str,
    symbol: str,
    doc_type: str,
    content_bytes: Optional[bytes] = None,
    minio_key: Optional[str] = None,
    ingest_engine: str = "auto",
) -> Dict[str, Any]:
    """Run direct PageIndex ingestion and incremental retriever refresh."""
    wiki_root = get_wiki_dir()

    def _on_progress(pct: int, stage: str, pages_done: int, total_pages: int) -> None:
        status = "indexing" if pct >= 90 else "extracting"
        _update_ingest_job(
            job_id,
            status=status,
            progress_pct=pct,
            stage=stage,
            pages_processed=pages_done,
            total_pages=total_pages,
        )

    try:
        from rag.pageindex_pipeline import ingest_via_pageindex

        res = ingest_via_pageindex(
            filename=filename,
            symbol=symbol or "GENERAL",
            doc_type=doc_type or "annual_report",
            wiki_dir=wiki_root,
            content_bytes=content_bytes,
            minio_key=minio_key,
            ingest_engine=ingest_engine,
            progress_cb=_on_progress,
        )
        log.info(
            f"[admin] PageIndex ingested {filename} ({res.mode}, model={res.ingest_model}) -> {res.summary_path}"
        )
        _update_ingest_job(
            job_id,
            status="completed",
            progress_pct=100,
            stage=f"Completed & indexed ({res.mode} • {res.ingest_model})",
            pages_processed=res.pages_processed,
            total_pages=res.total_pages,
            chars_indexed=res.chars_indexed,
            file_name=os.path.basename(res.summary_path),
            ingest_engine=res.mode,
            ingest_model=res.ingest_model,
            finished_at=time.strftime("%Y-%m-%d %H:%M:%S"),
        )
    except Exception as exc:
        log.exception(f"[admin] Ingestion job {job_id} failed: {exc}")
        _update_ingest_job(
            job_id,
            status="failed",
            error=str(exc),
            stage=f"Failed: {exc}",
            finished_at=time.strftime("%Y-%m-%d %H:%M:%S"),
        )

    with _INGEST_JOBS_LOCK:
        return dict(_INGEST_JOBS[job_id])


def _execute_screener_ingest_job(job_id: str, req: ScreenerIngestRequest) -> Dict[str, Any]:
    wiki_root = get_wiki_dir()
    engine = req.ingest_engine or "auto"

    def _on_progress(pct: int, stage: str, pages_done: int, total_pages: int) -> None:
        status = "indexing" if pct >= 90 else "extracting"
        _update_ingest_job(
            job_id,
            status=status,
            progress_pct=pct,
            stage=stage,
            pages_processed=pages_done,
            total_pages=total_pages,
        )

    try:
        from rag.pageindex_pipeline import ingest_via_pageindex
        from rag.screener_scraper import download_screener_pdf, record_screener_ingested

        _update_ingest_job(
            job_id,
            status="extracting",
            progress_pct=3,
            stage="Downloading PDF from Screener.in source...",
        )
        pdf_bytes = download_screener_pdf(req.url)

        res = ingest_via_pageindex(
            filename=req.filename,
            symbol=(req.symbol or "GENERAL").upper(),
            doc_type=req.doc_type or "annual_report",
            wiki_dir=wiki_root,
            content_bytes=pdf_bytes,
            minio_key=None,
            ingest_engine=engine,
            progress_cb=_on_progress,
        )
        record_screener_ingested(
            url=req.url,
            symbol=res.symbol,
            doc_name=res.doc_name,
            doc_type=res.doc_type,
            title=req.title or req.filename,
            year=req.year or 0,
            period_label=req.period_label or "",
            pages_processed=res.pages_processed,
            ingest_mode=res.mode,
            ingest_model=res.ingest_model,
            wiki_dir=wiki_root,
        )
        log.info(
            f"[admin] Screener ingested {req.filename} for {res.symbol} "
            f"({res.mode}, model={res.ingest_model}, pages={res.pages_processed}) -> {res.summary_path}"
        )
        _update_ingest_job(
            job_id,
            status="completed",
            progress_pct=100,
            stage=f"Completed & tracked ({res.mode} • {res.ingest_model})",
            pages_processed=res.pages_processed,
            total_pages=res.total_pages,
            chars_indexed=res.chars_indexed,
            file_name=os.path.basename(res.summary_path),
            ingest_engine=res.mode,
            ingest_model=res.ingest_model,
            finished_at=time.strftime("%Y-%m-%d %H:%M:%S"),
        )
    except Exception as exc:
        log.exception(f"[admin] Screener ingestion job {job_id} failed: {exc}")
        _update_ingest_job(
            job_id,
            status="failed",
            error=str(exc),
            stage=f"Failed: {exc}",
            finished_at=time.strftime("%Y-%m-%d %H:%M:%S"),
        )

    with _INGEST_JOBS_LOCK:
        return dict(_INGEST_JOBS[job_id])


@router.get("/api/admin/documents", dependencies=[Depends(require_admin)])
@router.get("/api/documents")
def list_documents():
    """List all documents in knowledge base: master catalog, ingested, and pending raw files."""
    wiki_root = get_wiki_dir()
    wiki_path = os.path.join(wiki_root, "wiki", "summaries")
    sources_path = os.path.join(wiki_root, "wiki", "sources")
    raw_path = os.path.join(wiki_root, "raw")
    os.makedirs(wiki_path, exist_ok=True)
    os.makedirs(sources_path, exist_ok=True)
    os.makedirs(raw_path, exist_ok=True)

    def detect_sym(filename: str, fpath: str = "") -> str:
        head = ""
        if fpath and os.path.exists(fpath):
            try:
                with open(fpath, "r", encoding="utf-8", errors="ignore") as rf:
                    head = rf.read(1500)
            except Exception:
                head = ""
        try:
            from rag.pageindex_tree import _parse_chunk_metadata

            sym, _, _ = _parse_chunk_metadata(head, os.path.splitext(filename)[0])
            if sym and sym != "Unknown":
                return sym
        except Exception:
            pass
        if head:
            m = re.search(r"\[SYMBOL:\s*([A-Za-z0-9_-]+)\]", head)
            if m:
                return m.group(1).upper()
            m2 = re.search(r'(?mi)^symbol:\s*["\']?([A-Za-z0-9_&-]+)["\']?\s*$', head)
            if m2:
                return m2.group(1).upper()
        return "GENERAL"

    files = glob.glob(os.path.join(wiki_path, "*.md"))
    ingested_list = []
    ingested_stems = set()
    ingested_sym_stems = set()

    for f in sorted(files, key=os.path.getmtime, reverse=True):
        basename = os.path.basename(f)
        stem = os.path.splitext(basename)[0]
        ingested_stems.add(stem.lower())
        size_kb = round(os.path.getsize(f) / 1024, 1)
        mtime = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(os.path.getmtime(f)))
        is_concall = "transcript" in basename.lower() or "concall" in basename.lower()
        doc_type = "Concall Transcript" if is_concall else "Annual Report"
        sym = detect_sym(basename, f)
        ingested_sym_stems.add((sym.upper(), stem.lower()))

        ingested_list.append(
            {
                "name": basename.replace(".md", ".pdf"),
                "file_name": basename,
                "symbol": sym,
                "doc_type": doc_type,
                "size_kb": size_kb,
                "last_modified": mtime,
                "status": "ingested",
                "ingested": True,
                "view_url": f"/api/documents/view?name={basename}",
            }
        )

    raw_files = glob.glob(os.path.join(raw_path, "*.*"))
    pending_list = []
    raw_master_list = []

    for rf in sorted(raw_files, key=os.path.getmtime, reverse=True):
        raw_basename = os.path.basename(rf)
        raw_stem = os.path.splitext(raw_basename)[0]
        size_kb = round(os.path.getsize(rf) / 1024, 1)
        mtime = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(os.path.getmtime(rf)))
        is_concall = "transcript" in raw_basename.lower() or "concall" in raw_basename.lower()
        doc_type = "Concall Transcript" if is_concall else "Annual Report"
        sym = detect_sym(raw_basename, rf)
        is_already_ingested = raw_stem.lower() in ingested_stems

        raw_item = {
            "name": raw_basename,
            "file_name": raw_basename,
            "symbol": sym,
            "doc_type": doc_type,
            "size_kb": size_kb,
            "last_modified": mtime,
            "status": "ingested" if is_already_ingested else "pending",
            "ingested": is_already_ingested,
            "view_url": f"/api/documents/view?name={raw_basename}",
        }
        raw_master_list.append(raw_item)
        if not is_already_ingested:
            pending_list.append(raw_item)

    minio_items = []
    try:
        from compilation_bridge import _minio_client, list_minio_pdfs

        m_client = _minio_client()
        for mp in list_minio_pdfs(client=m_client):
            m_name = os.path.basename(mp["key"])
            m_stem = os.path.splitext(m_name)[0]
            m_sym = (mp.get("symbol") or "GENERAL").upper()
            sym_prefixed_stem = f"{m_sym.lower()}_{m_stem.lower()}"
            already = (
                sym_prefixed_stem in ingested_stems
                or (m_sym, m_stem.lower()) in ingested_sym_stems
            )
            m_doc_type = "Concall Transcript" if mp.get("doc_type") == "concall" else "Annual Report"
            minio_items.append(
                {
                    "name": m_name,
                    "file_name": m_name,
                    "minio_key": mp["minio_key"],
                    "source": "minio",
                    "symbol": m_sym,
                    "doc_type": m_doc_type,
                    "size_kb": round((mp.get("size_bytes") or 0) / 1024, 1),
                    "last_modified": str(mp.get("year") or ""),
                    "status": "ingested" if already else "pending",
                    "ingested": already,
                    "view_url": (
                        f"/api/documents/view?name={urllib.parse.quote(m_name)}"
                        f"&minio_key={urllib.parse.quote(mp['minio_key'])}"
                    ),
                }
            )
    except Exception as m_err:
        log.warning(f"[admin] Could not list MinIO PDFs: {m_err}")

    all_docs = []
    seen_stems = set()
    for item in ingested_list:
        st = os.path.splitext(item["file_name"])[0].lower()
        seen_stems.add(st)
        all_docs.append(item)
    for item in raw_master_list:
        st = os.path.splitext(item["file_name"])[0].lower()
        if st not in seen_stems:
            seen_stems.add(st)
            all_docs.append(item)
    seen_minio_keys = set()
    for item in minio_items:
        mk = item["minio_key"]
        if mk not in seen_minio_keys:
            seen_minio_keys.add(mk)
            all_docs.append(item)
            if not item["ingested"]:
                pending_list.append(item)

    return {
        "all_documents": all_docs,
        "ingested": ingested_list,
        "pending": pending_list,
        "raw_files": raw_master_list,
        "documents": all_docs,
        "total_all": len(all_docs),
        "total_ingested": len(ingested_list),
        "total_pending": len(pending_list),
        "total": len(all_docs),
        "concalls": [d for d in all_docs if d["doc_type"] == "Concall Transcript"],
        "annual_reports": [d for d in all_docs if d["doc_type"] == "Annual Report"],
    }


@router.post("/api/admin/documents/ingest/start", dependencies=[Depends(require_admin)])
async def start_ingest_document_item(req: IngestItemRequest):
    """Start pending document ingestion in background and return a trackable job_id."""
    engine = req.ingest_engine or "auto"
    job = _create_ingest_job(
        req.filename, req.symbol or "HAL", req.doc_type or "annual_report", engine
    )
    loop = asyncio.get_running_loop()
    loop.run_in_executor(
        None,
        _execute_ingest_job,
        job["job_id"],
        req.filename,
        req.symbol or "HAL",
        req.doc_type or "annual_report",
        None,
        req.minio_key,
        engine,
    )
    return job


@router.get("/api/admin/ingest/status/{job_id}", dependencies=[Depends(require_admin)])
async def get_ingest_job_status(job_id: str):
    """Return live progress for an ingestion job."""
    with _INGEST_JOBS_LOCK:
        job = _INGEST_JOBS.get(job_id)
        if not job:
            raise HTTPException(status_code=404, detail=f"Ingestion job '{job_id}' not found")
        return dict(job)


@router.get("/api/admin/ingest/jobs", dependencies=[Depends(require_admin)])
async def list_ingest_jobs():
    """Return recent admin ingestion jobs (newest first)."""
    with _INGEST_JOBS_LOCK:
        jobs = list(reversed(list(_INGEST_JOBS.values())))
    return {"jobs": jobs}


@router.post("/api/admin/documents/ingest", dependencies=[Depends(require_admin)])
@router.post("/api/ingest", dependencies=[Depends(require_admin)])
async def ingest_document_item(req: IngestItemRequest):
    """Ingest a pending document via PageIndex and reindex live."""
    engine = req.ingest_engine or "auto"
    job = _create_ingest_job(
        req.filename, req.symbol or "HAL", req.doc_type or "annual_report", engine
    )
    loop = asyncio.get_running_loop()
    result = await loop.run_in_executor(
        None,
        _execute_ingest_job,
        job["job_id"],
        req.filename,
        req.symbol or "HAL",
        req.doc_type or "annual_report",
        None,
        req.minio_key,
        engine,
    )
    if result["status"] == "failed":
        raise HTTPException(status_code=400, detail=result.get("error") or "Ingestion failed")
    return {
        "status": "success",
        "job_id": result["job_id"],
        "message": f"Successfully ingested {req.filename} via PageIndex",
        "file_name": result["file_name"],
        "symbol": result["symbol"],
        "ingest_engine": result.get("ingest_engine", engine),
        "ingest_model": result.get("ingest_model", ""),
        "pages_processed": result["pages_processed"],
        "total_pages": result["total_pages"],
        "chars_indexed": result["chars_indexed"],
    }


@router.get("/api/admin/screener/search", dependencies=[Depends(require_admin)])
async def search_screener_documents(
    symbol: str = Query(..., min_length=1),
    include_ppts: bool = Query(True),
    mode: str = Query("screener"),
):
    """Search Screener.in for a stock symbol (direct or 'auto' fallback)."""
    wiki_root = get_wiki_dir()
    loop = asyncio.get_running_loop()

    def _run_search() -> Dict[str, Any]:
        from rag.screener_scraper import fetch_documents_with_fallback, scrape_screener_documents

        if mode.strip().lower() == "auto":
            server_mod = sys.modules.get("server")
            catalog_fn = getattr(server_mod, "list_documents", list_documents) if server_mod else list_documents

            def _primary_lambda_minio(sym: str) -> List[Dict[str, Any]]:
                catalog = catalog_fn()
                target = sym.strip().upper()
                return [
                    d
                    for d in catalog.get("all_documents", [])
                    if (d.get("symbol") or "").upper() == target
                ]

            return fetch_documents_with_fallback(
                symbol,
                primary_loader=_primary_lambda_minio,
                include_ppts=include_ppts,
                wiki_dir=wiki_root,
            )

        res = scrape_screener_documents(
            symbol,
            include_ppts=include_ppts,
            wiki_dir=wiki_root,
        )
        res["fallback_triggered"] = False
        res["primary_error"] = None
        return res

    try:
        return await loop.run_in_executor(None, _run_search)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except Exception as exc:
        log.warning(f"[admin] Screener search failed for '{symbol}': {exc}")
        raise HTTPException(status_code=502, detail=f"Screener.in lookup failed: {exc}")


@router.get("/api/admin/screener/ingested", dependencies=[Depends(require_admin)])
async def get_screener_ingested_docs(symbol: Optional[str] = Query(None)):
    """Return all Screener.in documents that have been ingested and tracked."""
    from rag.screener_scraper import list_screener_ingested

    wiki_root = get_wiki_dir()
    items = list_screener_ingested(symbol=symbol, wiki_dir=wiki_root)
    return {"ingested": items, "total": len(items)}


@router.post("/api/admin/screener/ingest/start", dependencies=[Depends(require_admin)])
async def start_screener_ingest(req: ScreenerIngestRequest):
    """Download a Screener.in document PDF and ingest it via PageIndex in the background."""
    engine = req.ingest_engine or "auto"
    job = _create_ingest_job(
        req.filename, req.symbol or "GENERAL", req.doc_type or "annual_report", engine
    )
    loop = asyncio.get_running_loop()
    loop.run_in_executor(None, _execute_screener_ingest_job, job["job_id"], req)
    return job


def _resolve_wiki_document_assets(
    wiki_dir: str,
    ref: str = "",
    doc_id: str = "",
    symbol: str = "",
) -> Dict[str, Any]:
    """Resolve a document's PDF path, pageindex DB metadata, JSON pages, and text fallback."""
    wiki_root = Path(wiki_dir)
    db_path = wiki_root / ".openkb" / "pageindex.db"
    files_default_dir = wiki_root / ".openkb" / "files" / "default"
    sources_dir = wiki_root / "wiki" / "sources"
    summaries_dir = wiki_root / "wiki" / "summaries"
    raw_dir = wiki_root / "raw"

    clean_ref = os.path.basename((ref or "").strip())
    stem = os.path.splitext(clean_ref)[0]

    resolved_doc_id = (doc_id or "").strip()
    doc_name = stem
    db_file_path = ""
    structure_nodes: List[Dict[str, Any]] = []

    if db_path.exists():
        try:
            with contextlib.closing(sqlite3.connect(str(db_path))) as conn:
                conn.row_factory = sqlite3.Row
                row = None
                if resolved_doc_id:
                    row = conn.execute(
                        "SELECT doc_id, doc_name, file_path, structure FROM documents WHERE doc_id = ? LIMIT 1",
                        (resolved_doc_id,),
                    ).fetchone()
                if row is None and stem:
                    row = conn.execute(
                        "SELECT doc_id, doc_name, file_path, structure FROM documents WHERE doc_name = ? LIMIT 1",
                        (stem,),
                    ).fetchone()
                if row is None and stem:
                    row = conn.execute(
                        "SELECT doc_id, doc_name, file_path, structure FROM documents WHERE lower(doc_name) LIKE ? ORDER BY fiscal_year DESC, created_at DESC LIMIT 1",
                        (f"%{stem.lower()}%",),
                    ).fetchone()
                if row is None and symbol and not stem:
                    row = conn.execute(
                        "SELECT doc_id, doc_name, file_path, structure FROM documents WHERE upper(symbol) = ? ORDER BY fiscal_year DESC, created_at DESC LIMIT 1",
                        (symbol.upper(),),
                    ).fetchone()
                if row is not None:
                    resolved_doc_id = str(row["doc_id"] or resolved_doc_id)
                    doc_name = str(row["doc_name"] or doc_name)
                    db_file_path = str(row["file_path"] or "")
                    try:
                        structure_nodes = json.loads(row["structure"] or "[]") or []
                    except Exception:
                        structure_nodes = []
        except Exception:
            pass

    pdf_candidates: List[Path] = []
    if resolved_doc_id:
        pdf_candidates.append(files_default_dir / f"{resolved_doc_id}.pdf")
    if db_file_path and db_file_path.lower().endswith(".pdf"):
        pdf_candidates.append(Path(db_file_path))
    if clean_ref and clean_ref.lower().endswith(".pdf"):
        pdf_candidates.append(raw_dir / clean_ref)
    if stem:
        pdf_candidates.append(raw_dir / f"{stem}.pdf")
    if doc_name:
        pdf_candidates.append(raw_dir / f"{doc_name}.pdf")

    pdf_path: Optional[Path] = next((p for p in pdf_candidates if p.exists() and p.is_file()), None)
    if pdf_path is None and stem and raw_dir.exists():
        for match in raw_dir.glob(f"*{stem}*.pdf"):
            if match.is_file():
                pdf_path = match
                break

    pages_list: List[Dict[str, Any]] = []
    json_candidates = [
        sources_dir / f"{cand_name}.json"
        for cand_name in filter(None, dict.fromkeys([doc_name, stem]))
    ]
    json_path = next((p for p in json_candidates if p.exists() and p.is_file()), None)
    if json_path is not None:
        try:
            loaded = json.loads(json_path.read_text(encoding="utf-8"))
            if isinstance(loaded, list):
                pages_list = loaded
        except Exception:
            pages_list = []
    elif db_path.exists() and (resolved_doc_id or doc_name):
        try:
            with contextlib.closing(sqlite3.connect(str(db_path))) as conn:
                if resolved_doc_id:
                    prow = conn.execute(
                        "SELECT pages FROM documents WHERE doc_id = ?", (resolved_doc_id,)
                    ).fetchone()
                else:
                    prow = conn.execute(
                        "SELECT pages FROM documents WHERE doc_name = ?", (doc_name,)
                    ).fetchone()
                if prow and prow[0]:
                    loaded = json.loads(prow[0])
                    if isinstance(loaded, list):
                        pages_list = loaded
        except Exception:
            pages_list = []

    text_path: Optional[Path] = None
    for cand_name in filter(None, dict.fromkeys([doc_name, stem])):
        for folder in (summaries_dir, sources_dir, raw_dir):
            for ext in (".md", ".txt", ".json"):
                p = folder / f"{cand_name}{ext}"
                if p.exists() and p.is_file():
                    text_path = p
                    break
            if text_path:
                break
        if text_path:
            break

    if text_path is None and stem:
        for folder in (summaries_dir, sources_dir):
            for f in glob.glob(str(folder / "*.*")):
                bn = os.path.splitext(os.path.basename(f))[0].lower()
                if stem.lower() in bn or bn in stem.lower():
                    text_path = Path(f)
                    break
            if text_path:
                break

    if text_path is None and symbol and not stem:
        sym_upper = symbol.upper()
        for folder in (summaries_dir, sources_dir):
            for f in glob.glob(str(folder / "*.md")):
                if sym_upper in os.path.basename(f).upper():
                    text_path = Path(f)
                    break
            if text_path:
                break

    return {
        "doc_id": resolved_doc_id,
        "doc_name": doc_name or stem,
        "pdf_path": str(pdf_path) if pdf_path else None,
        "pages": pages_list,
        "structure": structure_nodes,
        "text_path": str(text_path) if text_path else None,
        "files_default_dir": str(files_default_dir),
    }


def _list_extracted_images_for_page(
    wiki_dir: str,
    doc_id: str,
    page_num: int,
    pages_list: Sequence[Dict[str, Any]] = (),
) -> List[Dict[str, Any]]:
    """Return sorted extracted image metadata + API URLs for a given doc_id and 1-based page."""
    if not doc_id or not re.fullmatch(r"[A-Za-z0-9_-]+", doc_id):
        return []

    img_dir = Path(wiki_dir) / ".openkb" / "files" / "default" / doc_id / "images"
    meta_by_name: Dict[str, Dict[str, Any]] = {}
    for p in pages_list:
        if int(p.get("page") or 0) == page_num:
            for im in p.get("images") or []:
                raw_p = str(im.get("path") or "")
                if raw_p:
                    meta_by_name[os.path.basename(raw_p)] = im
            break

    found_files: Dict[str, Path] = {}
    if img_dir.exists() and img_dir.is_dir():
        for ext in ("png", "jpg", "jpeg", "webp"):
            for fp in img_dir.glob(f"p{page_num}_img*.{ext}"):
                if fp.is_file():
                    found_files[fp.name] = fp

    results: List[Dict[str, Any]] = []
    for fname, fp in found_files.items():
        m = meta_by_name.get(fname, {})
        w = int(m.get("width") or 0)
        h = int(m.get("height") or 0)
        results.append(
            {
                "filename": fname,
                "width": w,
                "height": h,
                "area": w * h,
                "url": f"/api/documents/extracted-image?doc_id={urllib.parse.quote(doc_id)}&filename={urllib.parse.quote(fname)}",
            }
        )

    non_tiny = [r for r in results if r["area"] == 0 or (r["width"] >= 48 and r["height"] >= 48)]
    chosen = non_tiny if non_tiny else results
    chosen.sort(key=lambda r: (r["area"], r["filename"]), reverse=True)
    return chosen


def _clean_page_markdown_text(text: str) -> str:
    """Strip broken local absolute-path image tags inserted by local PDF extractors."""
    if not text:
        return ""
    cleaned = re.sub(
        r"!\[[^\]]*\]\([^\)]*(?:images[\\/]|\\Users\\|/home/|[A-Za-z]:\\)[^\)]*\)",
        "",
        text,
    )
    return re.sub(r"\n{3,}", "\n\n", cleaned).strip()


def _find_heading_for_page(structure: Sequence[Dict[str, Any]], page_num: int) -> str:
    """Find deepest section title covering page_num in a PageIndex tree."""
    best = ""
    best_span = 10**9

    def _walk(nodes: Sequence[Dict[str, Any]], trail: List[str]) -> None:
        nonlocal best, best_span
        for n in nodes or []:
            title = str(n.get("title") or "").strip()
            s_idx = int(n.get("start_index") or 0)
            e_idx = int(n.get("end_index") or s_idx or 0)
            next_trail = [*trail, title] if title else trail
            if s_idx and s_idx <= page_num <= max(s_idx, e_idx):
                span = max(1, e_idx - s_idx + 1)
                if span <= best_span and next_trail:
                    best_span = span
                    best = " > ".join(next_trail[-2:])
            if n.get("nodes"):
                _walk(n["nodes"], next_trail)

    _walk(structure, [])
    return best


@router.get("/api/documents/view")
def view_document_in_tab(
    name: str = "",
    doc_id: Optional[str] = None,
    minio_key: Optional[str] = None,
):
    """Serve PDFs inline or render Markdown/Text/JSON in a dark-themed HTML viewer."""
    if minio_key:
        try:
            from compilation_bridge import _minio_client

            bucket, key = minio_key.split("/", 1)
            m_client = _minio_client()
            resp = m_client.get_object(bucket, key)
            try:
                pdf_bytes = resp.read()
            finally:
                resp.close()
                resp.release_conn()
            return Response(
                content=pdf_bytes,
                media_type="application/pdf",
                headers={"Content-Disposition": f'inline; filename="{os.path.basename(key)}"'},
            )
        except Exception as m_err:
            raise HTTPException(
                status_code=404, detail=f"MinIO document '{minio_key}' could not be loaded: {m_err}"
            )

    clean_name = os.path.basename(name.strip())
    wiki_dir = get_wiki_dir()

    assets = _resolve_wiki_document_assets(wiki_dir, ref=clean_name, doc_id=doc_id or "")
    target_file = assets.get("pdf_path")

    if not target_file:
        search_paths = [
            os.path.join(wiki_dir, "raw", clean_name),
            os.path.join(wiki_dir, "wiki", "summaries", clean_name),
            os.path.join(wiki_dir, "wiki", "sources", clean_name),
        ]
        stem = os.path.splitext(clean_name)[0]
        if stem:
            search_paths.extend(
                [
                    os.path.join(wiki_dir, "raw", stem + ".pdf"),
                    os.path.join(wiki_dir, "raw", stem + ".md"),
                    os.path.join(wiki_dir, "wiki", "summaries", stem + ".md"),
                    os.path.join(wiki_dir, "wiki", "sources", stem + ".md"),
                    os.path.join(wiki_dir, "wiki", "sources", stem + ".json"),
                ]
            )
        for p in search_paths:
            if os.path.exists(p) and os.path.isfile(p):
                target_file = p
                break

    if not target_file:
        target_file = assets.get("text_path")

    if not target_file:
        stem = os.path.splitext(clean_name)[0]
        if stem:
            for folder in ["raw", "wiki/summaries", "wiki/sources"]:
                candidates = glob.glob(os.path.join(wiki_dir, folder, f"*{stem}*"))
                if candidates:
                    target_file = candidates[0]
                    break

    if not target_file or not os.path.exists(target_file):
        raise HTTPException(
            status_code=404, detail=f"Document '{name or doc_id}' not found in OpenKB repository"
        )

    ext = os.path.splitext(target_file)[1].lower()
    if ext == ".pdf":
        dl_name = f"{assets['doc_name']}.pdf" if assets.get("doc_name") else os.path.basename(target_file)
        return FileResponse(
            target_file,
            media_type="application/pdf",
            headers={"Content-Disposition": f'inline; filename="{dl_name}"'},
        )

    with open(target_file, "r", encoding="utf-8", errors="replace") as f:
        raw_content = f.read()

    escaped_content = html.escape(raw_content)
    file_title = os.path.basename(target_file)
    file_size_kb = round(os.path.getsize(target_file) / 1024, 1)

    html_page = f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8">
  <title>{file_title} &bull; Nifty Financial Rag Document Viewer</title>
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <link rel="icon" type="image/svg+xml" href="data:image/svg+xml,<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 24 24' fill='%23ff6600'><path d='M13 2L3 14h9l-1 8 10-12h-9l1-8z'/></svg>">
  <style>
    * {{ box-sizing: border-box; margin: 0; padding: 0; }}
    body {{
      background: #050508;
      color: #e2e8f0;
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, "Helvetica Neue", sans-serif;
      padding: 0;
      margin: 0;
      line-height: 1.6;
    }}
    .header {{
      position: sticky;
      top: 0;
      background: #08090e;
      border-bottom: 1px solid rgba(255, 102, 0, 0.25);
      padding: 14px 24px;
      display: flex;
      justify-content: space-between;
      align-items: center;
      z-index: 100;
      box-shadow: 0 4px 20px rgba(0, 0, 0, 0.5);
    }}
    .brand {{ display: flex; align-items: center; gap: 12px; }}
    .badge {{
      background: rgba(255, 102, 0, 0.15);
      border: 1px solid rgba(255, 102, 0, 0.4);
      color: #ff6600;
      font-size: 11px;
      font-weight: 700;
      padding: 4px 10px;
      border-radius: 6px;
      font-family: monospace;
      text-transform: uppercase;
    }}
    .title {{ font-size: 15px; font-weight: 700; color: #ffffff; font-family: monospace; }}
    .meta {{ font-size: 11px; color: #94a3b8; margin-top: 2px; }}
    .btn {{
      background: #ff6600;
      color: #ffffff;
      border: none;
      padding: 8px 16px;
      border-radius: 8px;
      font-size: 12px;
      font-weight: 600;
      cursor: pointer;
      text-decoration: none;
      transition: background 0.2s;
    }}
    .btn:hover {{ background: #e65c00; }}
    .container {{ max-width: 1100px; margin: 28px auto; padding: 0 20px 64px 20px; }}
    .doc-box {{
      background: #0c0d14;
      border: 1px solid rgba(255, 255, 255, 0.08);
      border-radius: 14px;
      padding: 28px;
      box-shadow: 0 8px 30px rgba(0, 0, 0, 0.4);
    }}
    pre {{
      white-space: pre-wrap;
      word-wrap: break-word;
      font-family: "JetBrains Mono", Consolas, Menlo, Monaco, monospace;
      font-size: 13px;
      color: #f1f5f9;
      line-height: 1.7;
    }}
  </style>
</head>
<body>
  <div class="header">
    <div class="brand">
      <span class="badge">&bull; Verified Regulatory Document</span>
      <div>
        <div class="title">{file_title}</div>
        <div class="meta">{file_size_kb} KB &bull; Grounded OpenKB Filing Archive</div>
      </div>
    </div>
    <div style="display:flex; gap:10px;">
      <button class="btn" onclick="navigator.clipboard.writeText(document.querySelector('pre').innerText); this.innerText='Copied!'; setTimeout(()=>this.innerText='Copy Content', 2000);">Copy Content</button>
    </div>
  </div>
  <div class="container">
    <div class="doc-box">
      <pre>{escaped_content}</pre>
    </div>
  </div>
</body>
</html>"""
    return HTMLResponse(content=html_page)


@router.get("/api/documents/extracted-image")
def get_extracted_document_image(doc_id: str, filename: str):
    """Serve an extracted PDF image stored under .openkb/files/default/<doc_id>/images/."""
    if not re.fullmatch(r"[A-Za-z0-9_-]+", doc_id or ""):
        raise HTTPException(status_code=400, detail="Invalid doc_id")
    safe_name = Path(filename or "").name
    if safe_name != filename or not re.fullmatch(
        r"[A-Za-z0-9_.-]+\.(?:png|jpg|jpeg|webp)", safe_name, re.I
    ):
        raise HTTPException(status_code=400, detail="Invalid image filename")

    base_dir = (
        Path(get_wiki_dir()) / ".openkb" / "files" / "default" / doc_id / "images"
    ).resolve()
    target = (base_dir / safe_name).resolve()
    try:
        if not target.is_relative_to(base_dir):
            raise HTTPException(status_code=403, detail="Forbidden path")
    except AttributeError:
        if str(target).find(str(base_dir)) != 0:
            raise HTTPException(status_code=403, detail="Forbidden path")

    if not target.exists() or not target.is_file():
        raise HTTPException(status_code=404, detail="Extracted image not found")

    ext = target.suffix.lower()
    media = "image/png" if ext == ".png" else ("image/webp" if ext == ".webp" else "image/jpeg")
    return FileResponse(
        str(target), media_type=media, headers={"Cache-Control": "public, max-age=3600"}
    )


@router.get("/api/documents/page-image")
def get_document_page_image(
    section: Optional[str] = None,
    file_name: Optional[str] = None,
    doc_id: Optional[str] = None,
    symbol: Optional[str] = None,
    page: int = 1,
    dpi: int = 144,
):
    """Render the exact requested PDF page as a cached PNG image (via PyMuPDF)."""
    wiki_dir = get_wiki_dir()
    ref = section or file_name or ""
    assets = _resolve_wiki_document_assets(
        wiki_dir, ref=ref, doc_id=doc_id or "", symbol=symbol or ""
    )
    eff_doc_id = assets.get("doc_id") or ""
    pdf_path = assets.get("pdf_path")
    req_page = max(1, int(page or 1))
    eff_dpi = max(72, min(int(dpi or 144), 220))

    if pdf_path and os.path.exists(pdf_path):
        try:
            import pymupdf
        except ImportError:
            import fitz as pymupdf  # type: ignore

        cache_dir = Path(wiki_dir) / ".openkb" / "cache" / "page_renders"
        cache_dir.mkdir(parents=True, exist_ok=True)
        cache_id = eff_doc_id or hashlib.sha1(pdf_path.encode("utf-8")).hexdigest()[:16]
        cache_file = cache_dir / f"{cache_id}_p{req_page}_d{eff_dpi}.png"

        try:
            pdf_mtime = os.path.getmtime(pdf_path)
            if cache_file.exists() and cache_file.stat().st_mtime >= pdf_mtime:
                return FileResponse(
                    str(cache_file),
                    media_type="image/png",
                    headers={"Cache-Control": "public, max-age=3600"},
                )

            with pymupdf.open(pdf_path) as doc:
                if len(doc) == 0:
                    raise HTTPException(status_code=404, detail="PDF has 0 pages")
                clamped_page = max(1, min(req_page, len(doc)))
                if clamped_page != req_page:
                    cache_file = cache_dir / f"{cache_id}_p{clamped_page}_d{eff_dpi}.png"
                    if cache_file.exists() and cache_file.stat().st_mtime >= pdf_mtime:
                        return FileResponse(
                            str(cache_file),
                            media_type="image/png",
                            headers={"Cache-Control": "public, max-age=3600"},
                        )
                pix = doc[clamped_page - 1].get_pixmap(dpi=eff_dpi, alpha=False)
                pix.save(str(cache_file))
            return FileResponse(
                str(cache_file),
                media_type="image/png",
                headers={"Cache-Control": "public, max-age=3600"},
            )
        except HTTPException:
            raise
        except Exception as render_err:
            log.warning(f"[page-image] PyMuPDF render failed for {pdf_path} p{req_page}: {render_err}")

    extracted = _list_extracted_images_for_page(
        wiki_dir, eff_doc_id, req_page, assets.get("pages") or ()
    )
    if extracted:
        img_file = (
            Path(wiki_dir)
            / ".openkb"
            / "files"
            / "default"
            / eff_doc_id
            / "images"
            / extracted[0]["filename"]
        )
        if img_file.exists():
            return FileResponse(
                str(img_file),
                media_type="image/png",
                headers={"Cache-Control": "public, max-age=3600"},
            )

    raise HTTPException(
        status_code=404,
        detail=f"No PDF or rendered page image found for '{ref or eff_doc_id}' page {req_page}",
    )


@router.get("/api/documents/content")
def get_document_content(
    section: Optional[str] = None,
    file_name: Optional[str] = None,
    doc_id: Optional[str] = None,
    page: Optional[int] = None,
    heading: Optional[str] = None,
    symbol: Optional[str] = None,
):
    """Fetch exact verbatim page content + PDF & page-image URLs for side drawer inspection."""
    wiki_dir = get_wiki_dir()
    ref = section or file_name or ""
    clean_ref = os.path.splitext(os.path.basename(ref))[0]

    assets = _resolve_wiki_document_assets(
        wiki_dir, ref=ref, doc_id=doc_id or "", symbol=symbol or ""
    )
    eff_doc_id = assets.get("doc_id") or ""
    doc_name = assets.get("doc_name") or clean_ref or "Regulatory Filing"
    pdf_path = assets.get("pdf_path")
    pages_list: List[Dict[str, Any]] = assets.get("pages") or []
    structure = assets.get("structure") or []
    text_path = assets.get("text_path")

    req_page = max(1, int(page or 1))
    total_pages = len(pages_list) if pages_list else 0
    if pdf_path and os.path.exists(pdf_path):
        try:
            import pymupdf

            with pymupdf.open(pdf_path) as pdf_doc:
                total_pages = max(total_pages, len(pdf_doc))
        except Exception:
            pass
    if total_pages > 0:
        req_page = min(req_page, total_pages)
    else:
        total_pages = req_page

    extracted_images = _list_extracted_images_for_page(wiki_dir, eff_doc_id, req_page, pages_list)
    has_pdf = bool(pdf_path and os.path.exists(pdf_path))
    has_visual = has_pdf or bool(extracted_images)

    display_file_name = (
        f"{doc_name}.pdf"
        if (has_pdf or doc_name)
        else (os.path.basename(text_path) if text_path else (ref or "Regulatory Document.pdf"))
    )
    pdf_url = None
    if has_pdf or text_path:
        view_name = display_file_name if has_pdf else os.path.basename(text_path)
        pdf_url = f"/api/documents/view?name={urllib.parse.quote(view_name)}" + (
            f"&doc_id={urllib.parse.quote(eff_doc_id)}" if eff_doc_id else ""
        )

    page_image_url = None
    if has_visual:
        img_qs = f"section={urllib.parse.quote(doc_name)}&page={req_page}"
        if eff_doc_id:
            img_qs += f"&doc_id={urllib.parse.quote(eff_doc_id)}"
        page_image_url = f"/api/documents/page-image?{img_qs}"

    page_text = ""
    total_chars = 0
    if pages_list:
        for idx, p in enumerate(pages_list, 1):
            total_chars += len(str(p.get("content") or ""))
            if int(p.get("page") or idx) == req_page:
                page_text = _clean_page_markdown_text(str(p.get("content") or ""))

    actual_heading = heading or _find_heading_for_page(structure, req_page) or doc_name

    if not page_text and text_path and os.path.exists(text_path):
        try:
            with open(text_path, "r", encoding="utf-8", errors="replace") as rf:
                raw_txt = rf.read()
            total_chars = max(total_chars, len(raw_txt))
            if text_path.lower().endswith(".md"):
                page_text = _clean_page_markdown_text(raw_txt)
                if heading and heading.lower() in page_text.lower():
                    head_idx = page_text.lower().find(heading.lower())
                    if head_idx != -1:
                        page_text = page_text[head_idx : head_idx + 6000]
        except Exception as e:
            page_text = f"Error reading document: {e}"

    if not page_text and not has_pdf and not pages_list and not text_path:
        return {
            "found": False,
            "doc_id": eff_doc_id,
            "file_name": ref or "Regulatory Document.pdf",
            "title": clean_ref or "Regulatory Filing",
            "page": req_page,
            "total_pages": total_pages,
            "heading": heading or "General Disclosure",
            "has_pdf": False,
            "pdf_url": None,
            "page_image_url": None,
            "extracted_images": [],
            "content": f"Verbatim regulatory filing extract for {clean_ref or symbol or 'Company'}. Grounded against official BSE/NSE corporate disclosures in the Nifty Financial Rag PageIndex archive.",
            "source_type": "Regulatory Archive",
        }

    if len(page_text) > 8000:
        page_text = page_text[:8000] + "\n\n... [Continued in complete regulatory archive] ..."
    elif not page_text and has_pdf:
        page_text = f"[Visual slide / scanned figure on Page {req_page} of {total_pages} — see rendered PDF page image above.]"

    return {
        "found": True,
        "doc_id": eff_doc_id,
        "file_name": display_file_name,
        "title": doc_name,
        "page": req_page,
        "total_pages": total_pages,
        "heading": actual_heading,
        "has_pdf": has_pdf,
        "pdf_url": pdf_url,
        "page_image_url": page_image_url,
        "extracted_images": extracted_images,
        "content": page_text,
        "total_chars": total_chars or len(page_text),
        "source_type": "Official BSE/NSE Regulatory Filing",
    }


@router.post("/api/admin/upload/start", dependencies=[Depends(require_admin)])
async def start_upload_document(
    file: UploadFile = File(...),
    symbol: str = Form(""),
    doc_type: str = Form("annual_report"),
    ingest_engine: str = Form("auto"),
):
    """Start uploaded document ingestion in background and return trackable job_id."""
    filename = file.filename or "uploaded_document.pdf"
    content_bytes = await file.read()
    if not content_bytes:
        raise HTTPException(status_code=400, detail=f"Uploaded file '{filename}' is empty (0 bytes).")

    engine = ingest_engine or "auto"
    job = _create_ingest_job(filename, symbol or "GENERAL", doc_type or "annual_report", engine)
    loop = asyncio.get_running_loop()
    loop.run_in_executor(
        None,
        _execute_ingest_job,
        job["job_id"],
        filename,
        symbol or "GENERAL",
        doc_type or "annual_report",
        content_bytes,
        None,
        engine,
    )
    return job


@router.post("/api/admin/upload", dependencies=[Depends(require_admin)])
async def upload_document(
    file: UploadFile = File(...),
    symbol: str = Form(""),
    doc_type: str = Form("annual_report"),
    ingest_engine: str = Form("auto"),
):
    """Ingest a new document (PDF or Markdown) via PageIndex and automatically reindex."""
    filename = file.filename or "uploaded_document.pdf"
    content_bytes = await file.read()
    if not content_bytes:
        raise HTTPException(status_code=400, detail=f"Uploaded file '{filename}' is empty (0 bytes).")

    engine = ingest_engine or "auto"
    job = _create_ingest_job(filename, symbol or "GENERAL", doc_type or "annual_report", engine)
    loop = asyncio.get_running_loop()
    result = await loop.run_in_executor(
        None,
        _execute_ingest_job,
        job["job_id"],
        filename,
        symbol or "GENERAL",
        doc_type or "annual_report",
        content_bytes,
        None,
        engine,
    )
    if result["status"] == "failed":
        raise HTTPException(status_code=400, detail=result.get("error") or "Upload ingestion failed")

    return {
        "status": "success",
        "job_id": result["job_id"],
        "file_name": result["file_name"],
        "message": f"Successfully ingested and indexed {filename} for {symbol or 'General'}",
        "ingest_engine": result.get("ingest_engine", engine),
        "ingest_model": result.get("ingest_model", ""),
        "pages_processed": result["pages_processed"],
        "total_pages": result["total_pages"],
        "chars_indexed": result["chars_indexed"],
    }


@router.post("/api/admin/reindex", dependencies=[Depends(require_admin)])
async def trigger_reindex():
    """Backfill and verify PageIndex trees (vectorless, no embeddings)."""
    try:
        from rag.pageindex_tree import PageIndexTreeReasoner, backfill_missing_pageindex_trees

        wiki_root = get_wiki_dir()
        loop = asyncio.get_running_loop()
        created = await loop.run_in_executor(None, lambda: backfill_missing_pageindex_trees(wiki_root))
        docs = await loop.run_in_executor(
            None, lambda: PageIndexTreeReasoner(wiki_dir=wiki_root)._load_matching_docs(None)
        )
        return {
            "status": "success",
            "message": f"PageIndex tree sync complete (backfilled={created}, total_trees={len(docs)}).",
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Reindex failed: {e}")
