"""Production OpenKB + PageIndex ingestion pipeline (vectorless, DeepSeek-backed).

Unifies Admin Panel / MinIO / file-upload ingestion onto the real OpenKB +
PageIndex stack without any legacy hybrid/vector embeddings:
- Collision-resistant `{SYMBOL}_{stem}` naming
- Real-time stdout progress streaming for Admin Panel UI polling
- Bypasses PageIndex's hardcoded 15-RPM 4.0s sleep when OPENKB_FAST_PAGEINDEX=1
- PageIndex SQLite tree availability even for short (<threshold) docs
"""

from __future__ import annotations

import contextlib
import hashlib
import logging
import os
import re
import shutil
import sqlite3
import subprocess
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, Optional

log = logging.getLogger(__name__)

_DEFAULT_OPENKB_EXE = r"C:\Users\hp\AppData\Roaming\Python\Python310\Scripts\openkb.exe"
_OPENKB_RUN_LOCK = threading.Lock()
_SAFE_NAME_RE = re.compile(r"[^\w.\-]+")


@dataclass
class OpenKBIngestResult:
    doc_name: str
    symbol: str
    doc_type: str
    summary_path: str
    pages_processed: int
    total_pages: int
    chars_indexed: int
    mode: str  # "openkb_pageindex" | "openkb_short_with_tree" | "openkb_skipped"


def resolve_openkb_exe() -> str:
    """Locate the installed ``openkb`` CLI executable."""
    candidates = [
        os.getenv("OPENKB_EXE", ""),
        _DEFAULT_OPENKB_EXE,
        shutil.which("openkb") or "",
        shutil.which("openkb.exe") or "",
    ]
    for c in candidates:
        if c and Path(c).is_file():
            return str(Path(c))
    raise FileNotFoundError(
        "openkb executable not found. Set OPENKB_EXE or install openkb in Python Scripts."
    )


def _load_env_map(env_path: Path) -> Dict[str, str]:
    values: Dict[str, str] = {}
    if not env_path.exists():
        return values
    for raw_line in env_path.read_text(encoding="utf-8", errors="ignore").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].strip()
        if "=" not in line:
            continue
        k, v = line.split("=", 1)
        values[k.strip()] = v.strip().strip('"').strip("'")
    return values


def _build_subprocess_env(wiki_dir: Path, model: str) -> Dict[str, str]:
    env = dict(os.environ)
    backend_dir = wiki_dir.parent.parent
    merged_env: Dict[str, str] = {}
    merged_env.update(_load_env_map(backend_dir / ".env"))
    merged_env.update(_load_env_map(wiki_dir / ".env"))
    for k, v in merged_env.items():
        if v and not env.get(k):
            env[k] = v

    if "deepseek" in (model or "").lower():
        dk = env.get("DEEPSEEK_API_KEY") or merged_env.get("DEEPSEEK_API_KEY", "")
        if dk:
            env["DEEPSEEK_API_KEY"] = dk
            env["LLM_API_KEY"] = dk
    elif "groq" in (model or "").lower():
        gk = env.get("GROQ_API_KEY") or merged_env.get("GROQ_API_KEY", "")
        if gk:
            env["GROQ_API_KEY"] = gk
            env["LLM_API_KEY"] = gk

    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUTF8"] = "1"
    env["PYTHONUNBUFFERED"] = "1"
    env.setdefault("LITELLM_LOCAL_MODEL_COST_MAP", "True")
    return env


def build_doc_name(filename: str, symbol: str, *, force_symbol_prefix: bool = False) -> str:
    """Return a clean, collision-resistant document stem (no extension)."""
    stem = Path(filename).stem
    safe_stem = _SAFE_NAME_RE.sub("_", stem).strip("_") or "document"
    sym = re.sub(r"[^A-Za-z0-9_&-]", "", (symbol or "GENERAL").upper()) or "GENERAL"
    if force_symbol_prefix and not safe_stem.upper().startswith(f"{sym}_"):
        return f"{sym}_{safe_stem}"
    return safe_stem


def _stage_source_file(
    *,
    filename: str,
    doc_name: str,
    wiki_dir: Path,
    content_bytes: Optional[bytes],
    minio_key: Optional[str],
    progress_cb: Optional[Callable[[int, str, int, int], None]] = None,
) -> Path:
    ext = Path(filename).suffix.lower() or ".pdf"
    tmp_root = Path(os.getenv("INGEST_TMP_DIR", "")) if os.getenv("INGEST_TMP_DIR") else (
        Path(os.path.join(os.getenv("LOCALAPPDATA", "") or "/tmp", "finrag_ingest"))
    )
    try:
        from config.settings import INGEST_TMP_DIR
        tmp_root = Path(INGEST_TMP_DIR)
    except Exception:
        pass

    staging_dir = tmp_root / "openkb_staging"
    staging_dir.mkdir(parents=True, exist_ok=True)
    staged_path = staging_dir / f"{doc_name}{ext}"

    if content_bytes is not None:
        staged_path.write_bytes(content_bytes)
        return staged_path

    raw_candidate = wiki_dir / "raw" / Path(filename).name
    if raw_candidate.exists():
        shutil.copy2(raw_candidate, staged_path)
        return staged_path

    if minio_key:
        if progress_cb:
            progress_cb(3, f"Downloading from MinIO ({minio_key})...", 0, 0)
        from compilation_bridge import _minio_client

        bucket, key = minio_key.split("/", 1)
        m_client = _minio_client()
        stat = m_client.stat_object(bucket, key)
        etag = (stat.etag or "").strip('"')
        cache_dir = tmp_root / "minio_cache"
        cache_dir.mkdir(parents=True, exist_ok=True)
        cache_key = hashlib.sha256(f"{minio_key}:{etag}".encode("utf-8")).hexdigest()[:16]
        cached_file = cache_dir / f"{cache_key}_{Path(key).name}"

        if cached_file.exists() and cached_file.stat().st_size == stat.size and stat.size > 0:
            shutil.copy2(cached_file, staged_path)
            return staged_path

        resp = m_client.get_object(bucket, key)
        try:
            data = resp.read()
        finally:
            resp.close()
            resp.release_conn()
        if not data:
            raise ValueError(f"MinIO object '{minio_key}' is 0 bytes")
        cached_file.write_bytes(data)
        shutil.copy2(cached_file, staged_path)
        return staged_path

    raise FileNotFoundError(f"Source file not found: {filename}")


def _inspect_pdf_pages(pdf_path: Path) -> list[dict[str, Any]]:
    import pymupdf

    pages: list[dict[str, Any]] = []
    with pymupdf.open(str(pdf_path)) as doc:
        if doc.page_count == 0:
            raise ValueError(f"PDF has 0 pages: {pdf_path.name}")
        for idx in range(doc.page_count):
            text = (doc[idx].get_text("text") or "").strip()
            pages.append({"page": idx + 1, "content": text, "images": []})
    return pages


def _inject_symbol_frontmatter(summary_md: Path, symbol: str, doc_name: str) -> str:
    text = summary_md.read_text(encoding="utf-8", errors="ignore")
    sym = symbol.upper()
    if text.startswith("---"):
        parts = text.split("---", 2)
        if len(parts) == 3:
            fm, body = parts[1], parts[2]
            if not re.search(r"(?mi)^symbol\s*:", fm):
                fm = fm.rstrip() + f'\nsymbol: "{sym}"\n'
                updated = f"---{fm}---{body}"
                summary_md.write_text(updated, encoding="utf-8")
                return updated
            return text
    if f"[SYMBOL: {sym}]" not in text[:500]:
        updated = f"# [SYMBOL: {sym}] {doc_name}\n\n{text}"
        summary_md.write_text(updated, encoding="utf-8")
        return updated
    return text


def _sync_pageindex_db_doc_name(
    wiki_dir: Path, doc_name: str, pdf_path: Path, symbol: str, doc_type: str, pages: list[dict[str, Any]]
) -> bool:
    """Ensure ``pageindex.db`` has an entry matching ``doc_name``.

    Returns True when an existing OpenKB/PageIndex row was found (and normalized
    if needed), False when a tree had to be built via ``build_and_store_pageindex``.
    """
    db_path = wiki_dir / ".openkb" / "pageindex.db"
    if db_path.exists():
        with contextlib.closing(sqlite3.connect(str(db_path))) as conn:
            row = conn.execute(
                "SELECT doc_id, doc_name FROM documents WHERE doc_name IN (?, ?, ?)",
                (doc_name, pdf_path.name, f"{doc_name}.pdf"),
            ).fetchone()
            if row:
                if row[1] != doc_name:
                    conn.execute(
                        "UPDATE documents SET doc_name = ? WHERE doc_id = ?",
                        (doc_name, row[0]),
                    )
                    conn.commit()
                return True

    if pages:
        from rag.pageindex_tree import build_and_store_pageindex

        pdf_bytes = pdf_path.read_bytes() if pdf_path.suffix.lower() == ".pdf" and pdf_path.exists() else None
        build_and_store_pageindex(
            doc_name=doc_name,
            symbol=symbol,
            doc_type=doc_type or "annual_report",
            pages=pages,
            pdf_bytes=pdf_bytes,
            wiki_dir=str(wiki_dir),
        )
    return False


def _best_effort_mysql_sync(
    *, minio_key: Optional[str], symbol: str, doc_type: str, file_size: int, pages_count: int
) -> None:
    if not minio_key:
        return
    try:
        from db.database import init_db, upsert_document, mark_document_ingested

        init_db()
        parts = minio_key.split("/")
        fname = parts[-1]
        yr = None
        m = re.match(r"^(\d{4})", fname)
        if m:
            yr = int(m.group(1))
        doc_id = upsert_document(
            symbol=symbol.upper(),
            doc_type=doc_type or "annual_report",
            fiscal_year=yr,
            minio_key=minio_key,
            file_name=fname,
            file_size_kb=max(1, file_size // 1024),
        )
        mark_document_ingested(doc_id, pages_count, pages_count)
    except Exception as exc:
        log.debug(f"[openkb_pipeline] Optional MySQL sync skipped: {exc}")


_FAST_OPENKB_BOOTSTRAP = (
    "import sys; "
    "import pageindex.index.utils as _pi_u; "
    "_pi_u._throttle = lambda: None; "
    "from openkb.cli import cli; "
    "sys.argv = sys.argv[1:]; "
    "cli(prog_name='openkb')"
)


def _build_openkb_command(openkb_exe: str, wiki_root: Path, staged_path: Path) -> list[str]:
    base_args = [openkb_exe, "-v", "--kb-dir", str(wiki_root), "add", str(staged_path)]
    if os.getenv("OPENKB_FAST_PAGEINDEX", "1").strip().lower() in ("0", "false", "no", "off"):
        return base_args

    # Prefer the system interpreter that owns openkb.exe (only when not mocked in tests)
    exe_path = Path(openkb_exe)
    if exe_path.is_file():
        for py in (
            shutil.which("python") or "",
            r"C:\Program Files\Python310\python.exe",
        ):
            if py and Path(py).is_file():
                return [py, "-u", "-c", _FAST_OPENKB_BOOTSTRAP, *base_args]
    return base_args


def ingest_via_openkb_pageindex(
    *,
    filename: str,
    symbol: str,
    doc_type: str = "annual_report",
    wiki_dir: str = "backend/data/openkb_wiki",
    content_bytes: Optional[bytes] = None,
    minio_key: Optional[str] = None,
    model: str = "deepseek/deepseek-flash",
    progress_cb: Optional[Callable[[int, str, int, int], None]] = None,
    timeout_sec: int = 1800,
) -> OpenKBIngestResult:
    """Ingest a document through real OpenKB + PageIndex using the configured LLM."""
    wiki_root = Path(wiki_dir).resolve()
    sym = (symbol or "GENERAL").upper()
    doc_name = build_doc_name(filename, sym, force_symbol_prefix=bool(minio_key or sym != "GENERAL"))

    def _emit(pct: int, stage: str, proc_pages: int = 0, tot_pages: int = 0) -> None:
        if progress_cb:
            progress_cb(pct, stage, proc_pages, tot_pages)

    _emit(2, "Preparing document for OpenKB + PageIndex...")
    staged_path = _stage_source_file(
        filename=filename,
        doc_name=doc_name,
        wiki_dir=wiki_root,
        content_bytes=content_bytes,
        minio_key=minio_key,
        progress_cb=progress_cb,
    )

    is_pdf = staged_path.suffix.lower() == ".pdf"
    pages: list[dict[str, Any]] = []
    if is_pdf:
        _emit(6, "Inspecting PDF pages...")
        pages = _inspect_pdf_pages(staged_path)
        total_pages = len(pages)
    else:
        raw_txt = staged_path.read_text(encoding="utf-8", errors="replace")
        if not raw_txt.strip():
            raise ValueError(f"Document '{filename}' is empty")
        pages = [{"page": 1, "content": raw_txt, "images": []}]
        total_pages = 1

    openkb_exe = resolve_openkb_exe()
    sub_env = _build_subprocess_env(wiki_root, model)

    _emit(10, f"Starting OpenKB + PageIndex ({model}) on {total_pages} page(s)...", 0, total_pages)
    cmd = _build_openkb_command(openkb_exe, wiki_root, staged_path)

    output_lines: list[str] = []
    skipped = False
    openkb_long_doc = False

    with _OPENKB_RUN_LOCK:
        proc = subprocess.Popen(
            cmd,
            cwd=str(wiki_root),
            env=sub_env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
        )
        t_start = time.time()
        assert proc.stdout is not None
        for raw_line in proc.stdout:
            line = raw_line.rstrip("\r\n")
            if not line.strip():
                continue
            output_lines.append(line)
            low = line.lower()

            if "already in knowledge base" in low or "[skip]" in low:
                skipped = True
                _emit(75, "OpenKB hash matched existing entry...", total_pages, total_pages)
            elif "long document detected" in low:
                openkb_long_doc = True
                _emit(20, "PageIndex indexing long document tree...", total_pages // 4, total_pages)
            elif "find_toc_pages" in low:
                _emit(24, "PageIndex scanning document TOC pages...", total_pages // 3, total_pages)
            elif "generate_toc_init" in low:
                _emit(30, "PageIndex generating hierarchical section tree...", total_pages // 2, total_pages)
            elif "verify_toc" in low:
                _emit(38, "PageIndex verifying section page boundaries...", total_pages // 2, total_pages)
            elif "compiling long doc" in low:
                openkb_long_doc = True
                _emit(45, "OpenKB DeepSeek compiling long-doc summary & concepts...", total_pages // 2, total_pages)
            elif "compiling short doc" in low:
                _emit(35, "OpenKB DeepSeek compiling short-doc summary & concepts...", total_pages // 2, total_pages)
            elif "concepts-plan" in low:
                _emit(58, "OpenKB planning entities & concept pages...", total_pages // 2, total_pages)
            elif "generating " in low and ("concept" in low or "entity" in low):
                _emit(68, line.strip()[:100], int(total_pages * 0.7), total_pages)
            elif "summary-rewrite" in low:
                _emit(82, "OpenKB finalizing wikilinked summary...", total_pages, total_pages)
            elif "[ok]" in low:
                _emit(88, "OpenKB + PageIndex compilation complete", total_pages, total_pages)

            if time.time() - t_start > timeout_sec:
                proc.kill()
                raise TimeoutError(f"openkb add exceeded {timeout_sec}s for {doc_name}")

        rc = proc.wait(timeout=30)

    if rc != 0:
        tail = "\n".join(output_lines[-15:])
        raise RuntimeError(f"openkb add failed (exit {rc}):\n{tail}")

    summary_md = wiki_root / "wiki" / "summaries" / f"{doc_name}.md"
    if not summary_md.exists():
        tail = "\n".join(output_lines[-15:])
        raise RuntimeError(
            f"OpenKB finished without producing {summary_md.name} (skipped={skipped}). Output:\n{tail}"
        )

    summary_text = _inject_symbol_frontmatter(summary_md, sym, doc_name)

    _emit(91, "Verifying PageIndex tree in pageindex.db...", total_pages, total_pages)
    had_pageindex_row = _sync_pageindex_db_doc_name(
        wiki_root, doc_name, staged_path, sym, doc_type, pages
    )

    try:
        from agent.entity_registry import register_entity
        register_entity(sym, sym)
    except Exception:
        pass

    _emit(96, "Finalizing vectorless PageIndex index...", total_pages, total_pages)
    from rag.retriever_openkb import invalidate_openkb_cache
    invalidate_openkb_cache(str(wiki_root))

    _best_effort_mysql_sync(
        minio_key=minio_key,
        symbol=sym,
        doc_type=doc_type,
        file_size=staged_path.stat().st_size if staged_path.exists() else 0,
        pages_count=total_pages,
    )

    try:
        staged_path.unlink(missing_ok=True)
    except Exception:
        pass

    mode = (
        "openkb_skipped"
        if skipped
        else ("openkb_pageindex" if (openkb_long_doc or had_pageindex_row) else "openkb_short_with_tree")
    )
    _emit(100, "Completed & indexed via OpenKB + PageIndex", total_pages, total_pages)
    return OpenKBIngestResult(
        doc_name=doc_name,
        symbol=sym,
        doc_type=doc_type,
        summary_path=str(summary_md),
        pages_processed=total_pages,
        total_pages=total_pages,
        chars_indexed=len(summary_text),
        mode=mode,
    )
