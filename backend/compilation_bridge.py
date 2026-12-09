#!/usr/bin/env python3
"""
ingest.py  —  Production ETL orchestration CLI v2

MinIO PDFs (annual reports / concalls)
  -> OpenKB compile (PageIndex + Groq/Llama3)
  -> MySQL (Ingestion Logs & metadata)

PDFs live in MinIO across two doc-type-specific buckets:

  annual-reports/{symbol_lower}/{filename}.pdf
  concall-transcripts/{symbol_lower}/{filename}.pdf

The stored `minio_key` in MySQL is the full "{bucket}/{key}" path.

Usage:
    python ingest.py --symbol HAL
    python ingest.py --symbol HAL --type annual
    python ingest.py --symbol HAL --type concall
    python ingest.py --all
    python ingest.py --all --year 2020
    python ingest.py --all --batch-size 10
    python ingest.py --all --dry-run
    python ingest.py --file annual-reports/bel/2025_Financial_Year_2025_from_bse.pdf
    python ingest.py --stats
    python ingest.py --list
    python ingest.py --report
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import os
os.environ['LITELLM_REQUEST_TIMEOUT'] = '60'
import time
import traceback
import tqdm

GLOBAL_PBAR = None
from concurrent.futures import ProcessPoolExecutor, as_completed
from dataclasses import dataclass, field, asdict
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

if "OPENROUTER_API_KEY" in os.environ:
    os.environ.pop("OPENROUTER_API_KEY")

from minio import Minio
from minio.error import S3Error

from config.settings import (
    MINIO_ENDPOINT, MINIO_ACCESS_KEY, MINIO_SECRET_KEY,
    MINIO_SECURE, INGEST_TMP_DIR, LOG_DIR,
)
from db.database import (
    init_db,
    upsert_document,
    mark_document_ingested,
    mark_document_failed,
    is_already_ingested,
    log_ingestion,
    get_stats,
)

from utils.logger import get_logger
from deepseek_cache_client import build_batch_requests_for_pdf, write_batch_jsonl

log = get_logger(__name__, LOG_DIR)

# Optional — only used for memory reporting; never a hard dependency.
try:
    import resource  # POSIX only
    _HAS_RESOURCE = True
except ImportError:
    _HAS_RESOURCE = False


# ─────────────────────────────────────────────
# Doc-type -> bucket mapping
# ─────────────────────────────────────────────
import os
MINIO_BUCKET = os.getenv("MINIO_BUCKET", "quantbucket-saurabhh")
DOC_TYPE_PREFIXES = {
    "annual_report": "annual_report",
    "concall":       "concall",
}

_YEAR_RE = re.compile(r"^(\d{4})")
_VALID_SYMBOL_RE = re.compile(r"^[A-Z0-9&\-]{2,20}$")

# Matches litellm/Groq's "Request too large" TPM error, e.g.:
#   "Request too large for model `openai/gpt-oss-20b` ... on tokens per
#    minute (TPM): Limit 8000, Requested 19874, please reduce your message
#    size and try again."
# This is a STRUCTURAL failure (the single request exceeds the provider's
# per-minute budget on its own) — unlike a plain "Rate limit reached"
# frequency error, sleeping and retrying the identical request will never
# succeed. It must be handled by shrinking the request, not waiting it out.
_REQUEST_TOO_LARGE_RE = re.compile(
    r"Request too large.*?Limit[:\s]+(\d+).*?Requested[:\s]+(\d+)", re.IGNORECASE
)

# Matches a plain (non-oversized) frequency rate limit, e.g.:
#   "Rate limit reached for model ... Used 6931, Requested 1347.
#    Please try again in 2.085s."
# Unlike _REQUEST_TOO_LARGE_RE, this is a genuinely TRANSIENT limit — the
# request itself fits fine, the rolling per-minute window is just nearly
# exhausted. The provider tells us exactly how long to wait; openkb's
# internal retry ignores that and sleeps a flat 60s regardless, which is
# correct but wasteful. We intercept it to honor the actual suggested wait.
_RATE_LIMIT_WAIT_RE = re.compile(
    r"Rate limit reached.*?Please try again in ([\d.]+)(ms|s)\b", re.IGNORECASE
)


class ChunkTooLargeError(Exception):
    """Raised when a single openkb/PageIndex LLM call for a chunk exceeded
    the provider's per-minute token budget in one shot. Signals the caller
    to split the chunk further and retry the pieces — retrying the same
    chunk unmodified will fail identically every time."""

    def __init__(self, limit: int, requested: int):
        self.limit = limit
        self.requested = requested
        super().__init__(
            f"Single LLM call requested {requested} tokens, but provider TPM "
            f"limit is {limit} tokens — request must be split, not retried as-is."
        )

# ─────────────────────────────────────────────
# Sidecar state
# ─────────────────────────────────────────────
_STATE_PATH = Path(LOG_DIR) / "ingest_state.json"
_REPORT_DIR = Path(LOG_DIR) / "ingest_reports"


def _load_state() -> Dict[str, Any]:
    if _STATE_PATH.exists():
        try:
            return json.loads(_STATE_PATH.read_text(encoding="utf-8"))
        except Exception as e:
            log.warning(f"Could not read ingest state file ({e}) — starting fresh")
    return {"etags": {}, "content_hash_to_key": {}}


def _save_state(state: Dict[str, Any]) -> None:
    try:
        _STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
        _STATE_PATH.write_text(json.dumps(state, indent=2), encoding="utf-8")
    except Exception as e:
        log.warning(f"Could not persist ingest state file: {e}")


# ─────────────────────────────────────────────
# MinIO client (module-level singleton)
# ─────────────────────────────────────────────
def _minio_client() -> Minio:
    return Minio(
        endpoint   = MINIO_ENDPOINT,
        access_key = MINIO_ACCESS_KEY,
        secret_key = MINIO_SECRET_KEY,
        secure     = MINIO_SECURE,
    )


# ─────────────────────────────────────────────
# Key parsing + validation helpers
# ─────────────────────────────────────────────
def _parse_minio_key(key: str, doc_type: str, bucket: str):
    if not key.lower().endswith(".pdf"): return None
    parts = key.split("/")
    if len(parts) < 3: return None
    symbol   = parts[1].upper()
    filename = parts[-1]

    m = _YEAR_RE.match(filename)
    year = int(m.group(1)) if m else None

    return {
        "minio_key": f"{bucket}/{key}",
        "bucket":    bucket,
        "key":       key,
        "symbol":    symbol,
        "doc_type":  doc_type,
        "year":      year,
        "title":     Path(filename).stem,
    }


@dataclass
class ValidationIssue:
    minio_key: str
    field:     str
    message:   str
    severity:  str = "error"


def _validate_pdf_metadata(pdf_info: dict) -> List[ValidationIssue]:
    issues: List[ValidationIssue] = []
    key = pdf_info.get("minio_key", "?")

    if not pdf_info.get("symbol") or not _VALID_SYMBOL_RE.match(pdf_info["symbol"]):
        issues.append(ValidationIssue(key, "symbol",
                      f"Could not resolve a valid company symbol from key "
                      f"(got {pdf_info.get('symbol')!r})"))
    if pdf_info.get("doc_type") not in DOC_TYPE_PREFIXES:
        issues.append(ValidationIssue(key, "doc_type",
                      f"Unrecognised doc_type {pdf_info.get('doc_type')!r}"))
    if not pdf_info.get("year"):
        issues.append(ValidationIssue(key, "year",
                      "No 4-digit year prefix found in filename",
                      severity="warning"))
    if pdf_info.get("size_bytes", 0) == 0:
        issues.append(ValidationIssue(key, "size", "Object reports 0 bytes",
                      severity="warning"))
    return issues


def _quick_pdf_sanity_check(local_path: Path) -> Optional[str]:
    try:
        with open(local_path, "rb") as f:
            header = f.read(5)
        if header != b"%PDF-":
            return f"File does not start with a PDF header (got {header!r})"
        if local_path.stat().st_size < 1024:
            return f"File is suspiciously small ({local_path.stat().st_size} bytes)"
    except Exception as e:
        return f"Could not read downloaded file: {e}"
    return None


def _resolve_single_object(path: str, client=None) -> dict:
    if client is None: client = _minio_client()
    path = path.strip().lstrip("/")
    parts = path.split("/", 1)
    if len(parts) < 2: raise ValueError("Invalid path")
    bucket, key = parts
    key_parts = key.split("/")
    if len(key_parts) < 2: raise ValueError("Invalid key")
    doc_type_prefix = key_parts[0]
    reverse_bucket_map = {v: k for k, v in DOC_TYPE_PREFIXES.items()}
    if doc_type_prefix not in reverse_bucket_map: raise ValueError("Unknown prefix")
    doc_type = reverse_bucket_map[doc_type_prefix]
    parsed = _parse_minio_key(key, doc_type, bucket)
    if parsed is None: raise ValueError("Could not parse key")
    try: client.stat_object(bucket, key)
    except Exception as e: raise ValueError(str(e))
    return parsed


# ─────────────────────────────────────────────
# PDF discovery from MinIO
# ─────────────────────────────────────────────
def list_minio_pdfs(
    symbol:          Optional[str] = None,
    doc_type_filter: Optional[str] = None,
    year:            Optional[int] = None,
    client:          Optional[Minio] = None,
) -> List[dict]:
    if client is None:
        client = _minio_client()

    doc_types = [doc_type_filter] if doc_type_filter else list(DOC_TYPE_PREFIXES.keys())
    prefix = f"{symbol.lower()}/" if symbol else ""

    pdfs = []
    for doc_type in doc_types:
        bucket = MINIO_BUCKET
        actual_prefix = f"{DOC_TYPE_PREFIXES[doc_type]}/{prefix}"
        try:
            objects = client.list_objects(bucket, prefix=actual_prefix, recursive=True)
        except S3Error as e:
            log.error(f"MinIO list failed for bucket '{bucket}': {e}")
            continue

        for obj in objects:
            parsed = _parse_minio_key(obj.object_name, doc_type, bucket)
            if parsed is None:
                continue
            if year is not None and parsed.get("year") != year:
                continue
            parsed["size_bytes"] = obj.size or 0
            parsed["etag"] = (obj.etag or "").strip('"')
            pdfs.append(parsed)

    return pdfs


def _download_pdf(bucket: str, key: str, client: Minio) -> Path:
    INGEST_TMP_DIR.mkdir(parents=True, exist_ok=True)
    local_path = INGEST_TMP_DIR / Path(key).name
    client.fget_object(bucket, key, str(local_path))
    return local_path


def _file_md5(path: Path) -> str:
    h = hashlib.md5()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _peak_rss_mb() -> Optional[float]:
    if not _HAS_RESOURCE:
        return None
    try:
        return round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024, 1)
    except Exception:
        return None


# ─────────────────────────────────────────────
# Progress bar (no new dependency)
# ─────────────────────────────────────────────
def _progress_bar(done: int, total: int, width: int = 30) -> str:
    if total <= 0:
        return ""
    frac = min(1.0, done / total)
    filled = int(width * frac)
    bar = "#" * filled + "-" * (width - filled)
    return f"[{bar}] {done}/{total} ({frac*100:.0f}%)"


# ─────────────────────────────────────────────
# Run report
# ─────────────────────────────────────────────
@dataclass
class RunReport:
    started_at:        str = field(default_factory=lambda: datetime.utcnow().isoformat())
    documents_found:    int = 0
    documents_processed: int = 0
    documents_skipped:  int = 0
    duplicates_skipped: int = 0
    validation_failed:  int = 0
    pages_compiled:     int = 0
    lint_warnings:      int = 0
    lint_mode:          str = "batch"
    batch_lint_sec:     Optional[float] = None
    failures:           List[Dict[str, str]] = field(default_factory=list)
    warnings:           List[str] = field(default_factory=list)
    per_doc_timing:     List[Dict[str, Any]] = field(default_factory=list)
    finished_at:        Optional[str] = None
    total_duration_sec: Optional[float] = None

    def finish(self, elapsed: float) -> None:
        self.finished_at = datetime.utcnow().isoformat()
        self.total_duration_sec = round(elapsed, 2)

    def print_summary(self) -> None:
        print("\n" + "=" * 60)
        print("INGESTION VALIDATION REPORT")
        print("=" * 60)
        print(f"  Documents found       : {self.documents_found}")
        print(f"  Documents processed   : {self.documents_processed}")
        print(f"  Documents skipped     : {self.documents_skipped}")
        print(f"    of which duplicates : {self.duplicates_skipped}")
        print(f"    of which invalid    : {self.validation_failed}")
        print(f"  Pages compiled        : {self.pages_compiled}")
        print(f"  Lint mode             : {self.lint_mode}")
        if self.batch_lint_sec is not None:
            print(f"  Batch lint time       : {self.batch_lint_sec:.2f}s")
        print(f"  Lint warnings         : {self.lint_warnings}")
        print(f"  Failures              : {len(self.failures)}")
        print(f"  Warnings              : {len(self.warnings)}")
        if self.total_duration_sec is not None:
            print(f"  Total run time        : {self.total_duration_sec:.1f}s")

        if self.failures:
            print("\n  -- Failures --")
            for f in self.failures:
                print(f"    X {f['minio_key']}")
                print(f"      {f['error']}")
            if len(self.failures) > 20:
                print(f"    ... and {len(self.failures) - 20} more (see saved report)")

        if self.warnings:
            print("\n  -- Warnings --")
            for w in self.warnings[:20]:
                print(f"    ! {w}")
            if len(self.warnings) > 20:
                print(f"    ... and {len(self.warnings) - 20} more (see saved report)")
        print("=" * 60 + "\n")

    def save(self) -> Path:
        _REPORT_DIR.mkdir(parents=True, exist_ok=True)
        ts = datetime.utcnow().strftime("%Y%m%dT%H%M%SZ")
        path = _REPORT_DIR / f"{ts}.json"
        path.write_text(json.dumps(asdict(self), indent=2, default=str), encoding="utf-8")
        (_REPORT_DIR / "latest.json").write_text(
            json.dumps(asdict(self), indent=2, default=str), encoding="utf-8"
        )
        return path


def _print_last_report() -> None:
    latest = _REPORT_DIR / "latest.json"
    if not latest.exists():
        print("No ingestion report found yet — run an ingestion first.")
        return
    data = json.loads(latest.read_text(encoding="utf-8"))
    report = RunReport(**{k: v for k, v in data.items() if k in RunReport.__dataclass_fields__})
    report.print_summary()



_WIKI_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "openkb_wiki")


# ─────────────────────────────────────────────
# Core ingestion function (one PDF) — v2 enhanced
# ─────────────────────────────────────────────
def ingest_pdf(
    pdf_info: dict,
    force:    bool = False,
    client:   Optional[Minio] = None,
    state:    Optional[Dict[str, Any]] = None,
    report:   Optional[RunReport] = None,
    dry_run:  bool = False,
    llm_model: Optional[str] = None,
    retry_buffer_sec: float = 3.0,
    chunk_cooldown_sec: float = 8.0,
    lint_per_doc: bool = False,
) -> str:
    """
    Ingest one PDF end-to-end. Returns one of:
      "ingested" | "skipped_already_ingested" | "skipped_duplicate"
      | "skipped_invalid" | "failed"
    Never raises — all failures are caught, logged, and recorded in `report`.
    """
    bucket:    str = pdf_info["bucket"]
    key:       str = pdf_info["key"]
    minio_key: str = pdf_info["minio_key"]
    doc_type:  str = pdf_info["doc_type"]
    symbol:    str = pdf_info["symbol"]
    year:      Optional[int] = pdf_info.get("year")
    title:     str = pdf_info["title"]
    etag:      str = pdf_info.get("etag", "")
    state      = state if state is not None else {"etags": {}, "content_hash_to_key": {}}

    log.info(f"\n{'='*60}")
    log.info(f"Ingesting: {minio_key}")
    log.info(f"  type={doc_type} | symbol={symbol} | year={year}")

    # ── Step 0: pre-flight validation ──────────────────────────────────────
    issues = _validate_pdf_metadata(pdf_info)
    hard_issues = [i for i in issues if i.severity == "error"]
    for i in issues:
        msg = f"{minio_key} [{i.field}]: {i.message}"
        if i.severity == "error":
            log.error(f"  X Validation failed: {msg}")
        else:
            log.warning(f"  ! Validation warning: {msg}")
            if report is not None:
                report.warnings.append(msg)
    if hard_issues:
        if report is not None:
            report.validation_failed += 1
            report.documents_skipped += 1
            report.failures.append({"minio_key": minio_key,
                                     "error": "; ".join(i.message for i in hard_issues)})
        return "skipped_invalid"

    # ── Step 0.5: duplicate content detection ──────────────────────────────
    content_hash_map = state.setdefault("content_hash_to_key", {})
    if not force and etag and etag in content_hash_map and content_hash_map[etag] != minio_key:
        original_key = content_hash_map[etag]
        log.info(f"  >> Duplicate content of '{original_key}' (same ETag) — skipping")
        if report is not None:
            report.duplicates_skipped += 1
            report.documents_skipped += 1
        return "skipped_duplicate"

    # ── Step 0.6: incremental check ────────────────────────────────────────
    prior_etag = state.setdefault("etags", {}).get(minio_key)
    already_in_db = is_already_ingested(minio_key)
    if not force and already_in_db and prior_etag and etag and prior_etag == etag:
        log.info("  >> Already ingested and content unchanged (ETag match), skipping")
        if report is not None:
            report.documents_skipped += 1
        return "skipped_already_ingested"
    if already_in_db and prior_etag and etag and prior_etag != etag:
        log.info(f"  R Content changed since last ingestion (ETag {prior_etag[:8]}->{etag[:8]}) "
                  f"— re-ingesting")
    elif not force and already_in_db and not prior_etag:
        log.info("  >> Already ingested (per DB), skipping (use --force to re-ingest)")
        if report is not None:
            report.documents_skipped += 1
        return "skipped_already_ingested"

    if dry_run:
        log.info("  [dry-run] Would ingest — skipping actual extraction/embedding")
        return "ingested"

    file_size_kb = pdf_info.get("size_bytes", 0) // 1024

    doc_id = upsert_document(
        symbol       = symbol,
        doc_type     = doc_type,
        year         = year,
        title        = title,
        minio_key    = minio_key,
        file_size_kb = file_size_kb,
    )

    if client is None:
        client = _minio_client()

    local_path = None
    t0 = time.time()
    timing: Dict[str, Any] = {}

    try:
        # Step 1: Download from MinIO
        log.info("[1/5] Downloading from MinIO...")
        t_step = time.time()
        local_path = _download_pdf(bucket, key, client)
        timing["download_sec"] = round(time.time() - t_step, 2)
        log.info(f"  -> {local_path} ({file_size_kb} KB) in {timing['download_sec']}s")

        # Step 1.5: fail fast on 0-byte / corrupt PDFs before invoking OpenKB
        if local_path.stat().st_size == 0:
            raise ValueError("Downloaded PDF is 0 bytes — skipping OpenKB compilation")
        sanity_err = _quick_pdf_sanity_check(local_path)
        if sanity_err:
            raise ValueError(f"PDF sanity check failed: {sanity_err}")
        if not etag or "-" in etag:
            etag = _file_md5(local_path)
            pdf_info["etag"] = etag

        compile_path = local_path

        # Step 2: Direct PageIndex Ingestion (no OpenKB CLI / wiki compilation)
        log.info("[2/3] Indexing PDF directly via PageIndex...")
        t_step = time.time()
        try:
            from rag.openkb_pipeline import ingest_via_pageindex

            res = ingest_via_pageindex(
                filename=compile_path.name,
                symbol=symbol,
                doc_type=doc_type,
                wiki_dir=_WIKI_DIR,
                content_bytes=compile_path.read_bytes(),
                minio_key=minio_key,
                model=llm_model,
            )
            timing["pageindex_sec"] = round(time.time() - t_step, 2)
            timing["pages_processed"] = res.pages_processed
            timing["mode"] = res.mode
            lint_warnings = 0
            log.info(
                f"  -> PageIndex completed in {timing['pageindex_sec']}s "
                f"| mode={res.mode} | pages={res.pages_processed}"
            )
        except Exception as e:
            raise ValueError(f"PageIndex ingestion failed: {e}")
            
        
        duration = time.time() - t0
        pages_compiled = 1 # Assuming 1 document compiled
        
        mark_document_ingested(doc_id, pages_compiled, pages_compiled)
        log_ingestion(
            symbol         = symbol,
            doc_type       = doc_type,
            minio_key      = minio_key,
            status         = "success",
            chunks_created = pages_compiled,
            duration_sec   = duration,
        )
        log.info(f"  OK Done in {duration:.1f}s | compiled successfully | "
                  f"peak RSS {_peak_rss_mb() or 'n/a'} MB")

        # Update sidecar state
        state["etags"][minio_key] = etag
        if etag:
            state["content_hash_to_key"][etag] = minio_key
        _save_state(state)

        if report is not None:
            report.documents_processed += 1
            report.pages_compiled += pages_compiled
            report.lint_warnings += lint_warnings
            report.per_doc_timing.append({
                "minio_key": minio_key, "duration_sec": round(duration, 2),
                **timing, "peak_rss_mb": _peak_rss_mb(),
                "fiscal_year": year, "company_name": None,
            })
        return "ingested"

    except Exception as e:
        duration = time.time() - t0
        log.exception(f"  X Failed: {e}")
        try:
            mark_document_failed(doc_id)
        except Exception:
            pass
        log_ingestion(
            symbol       = symbol,
            doc_type     = doc_type,
            minio_key    = minio_key,
            status       = "failed",
            message      = str(e)[:250],
            duration_sec = duration,
        )
        if report is not None:
            report.failures.append({
                "minio_key": minio_key,
                "error": f"{type(e).__name__}: {e}",
                "traceback": traceback.format_exc()[-2000:],
            })
        return "failed"

    finally:
        if local_path and local_path.exists():
            try:
                local_path.unlink()
            except Exception:
                pass


# ─────────────────────────────────────────────
# Parallel batch worker
# ─────────────────────────────────────────────
def _ingest_worker(
    pdf_info: dict,
    force: bool,
    dry_run: bool,
    llm_model: Optional[str] = None,
    retry_buffer_sec: float = 3.0,
    chunk_cooldown_sec: float = 8.0,
    lint_per_doc: bool = False,
) -> Dict[str, Any]:
    """Runs in a separate process. Returns a plain dict (must be picklable)."""
    worker_client = _minio_client()
    worker_state: Dict[str, Any] = {"etags": {}, "content_hash_to_key": {}}
    worker_report = RunReport()

    t0 = time.time()
    status = ingest_pdf(
        pdf_info, force=force, client=worker_client,
        state=worker_state, report=worker_report, dry_run=dry_run,
        llm_model=llm_model, retry_buffer_sec=retry_buffer_sec,
        chunk_cooldown_sec=chunk_cooldown_sec,
        lint_per_doc=lint_per_doc,
    )
    return {
        "minio_key":        pdf_info["minio_key"],
        "status":           status,
        "elapsed_sec":      round(time.time() - t0, 2),
        "pages_compiled":   worker_report.pages_compiled,
        "lint_warnings":    worker_report.lint_warnings,
        "warnings":         worker_report.warnings,
        "failures":         worker_report.failures,
    }


def _run_batch_parallel(
    pdfs: List[dict], force: bool, dry_run: bool,
    workers: int, report: RunReport, total: int,
    llm_model: Optional[str] = None,
    retry_buffer_sec: float = 3.0,
    chunk_cooldown_sec: float = 8.0,
    lint_per_doc: bool = False,
) -> None:
    done = 0
    with ProcessPoolExecutor(max_workers=workers) as pool:
        futures = {
            pool.submit(
                _ingest_worker, p, force, dry_run,
                llm_model, retry_buffer_sec, chunk_cooldown_sec,
                lint_per_doc,
            ): p
            for p in pdfs
        }
        for fut in as_completed(futures):
            pdf_info = futures[fut]
            try:
                result = fut.result()
            except Exception as e:
                result = {
                    "minio_key": pdf_info["minio_key"], "status": "failed",
                    "elapsed_sec": 0.0, "pages_compiled": 0, "lint_warnings": 0,
                    "warnings": [], "failures": [{"minio_key": pdf_info["minio_key"],
                                                    "error": f"{type(e).__name__}: {e}"}],
                }

            done += 1
            if result["status"] == "ingested":
                report.documents_processed += 1
            elif result["status"] == "failed":
                pass
            else:
                report.documents_skipped += 1
                if result["status"] == "skipped_duplicate":
                    report.duplicates_skipped += 1
                elif result["status"] == "skipped_invalid":
                    report.validation_failed += 1

            report.pages_compiled += result["pages_compiled"]
            report.lint_warnings  += result["lint_warnings"]
            report.warnings.extend(result["warnings"])
            report.failures.extend(result["failures"])
            report.per_doc_timing.append({
                "minio_key": result["minio_key"], "duration_sec": result["elapsed_sec"],
            })

            bar = _progress_bar(done, total)
            print(f"  {bar}  {result['status']:<26} {result['minio_key']}  "
                  f"({result['elapsed_sec']:.1f}s)")


# ─────────────────────────────────────────────
# CLI
# ─────────────────────────────────────────────
def main() -> None:
    ap = argparse.ArgumentParser(description="Financial RAG — Ingestion Pipeline (MinIO -> Qdrant) v2")
    ap.add_argument("--symbol", "-s",  help="Company symbol (e.g. HAL)")
    ap.add_argument("--type", "-t", choices=["annual", "concall"], help="Filter by document type")
    ap.add_argument("--year", "-y", type=int, help="Filter by year (e.g. 2020)")
    ap.add_argument("--all",   action="store_true", help="Ingest all objects across both buckets")
    ap.add_argument(
        "--file", "-f", action="append", default=None, metavar="BUCKET/KEY",
        help="Ingest one exact object by full path, e.g. "
             "'annual-reports/bel/2025_Financial_Year_2025_from_bse.pdf'. "
             "Repeatable: --file a/x.pdf --file b/y.pdf",
    )
    ap.add_argument("--force", action="store_true", help="Re-ingest already ingested docs")
    ap.add_argument("--stats", action="store_true", help="Show database stats and exit")
    ap.add_argument("--list",  action="store_true", help="List available MinIO objects and exit")
    ap.add_argument("--report", action="store_true", help="Show the last run's validation report and exit")
    ap.add_argument("--dry-run", action="store_true",
                     help="Validate + detect duplicates/incremental work, ingest nothing")
    ap.add_argument("--batch-size", type=int, default=25,
                     help="Number of documents processed per batch (default: 25)")
    ap.add_argument("--workers", type=int, default=1,
                     help="Parallel worker processes for multi-document runs "
                          "(--all/--symbol only; --file always runs single-process). "
                          "2 is a sane ceiling on a 16GB laptop. Default: 1 (sequential).")
    ap.add_argument("--llm-model", type=str, default=None,
                     help="Override the LLM model used by OpenKB (e.g. nvidia_nim/nvidia/nemotron-4-340b-instruct)")
    ap.add_argument("--retry-buffer-sec", type=float, default=3.0,
                     help="Extra buffer (seconds) added on top of the provider's own "
                          "suggested wait when a transient TPM rate limit is hit, scaled "
                          "up on repeated collisions within the same chunk. Default: 3.0")
    ap.add_argument("--chunk-cooldown-sec", type=float, default=8.0,
                     help="Pause (seconds) before starting each new chunk's compile, "
                          "when the previous chunk made real LLM calls — gives the "
                          "provider's rolling TPM window headroom instead of firing the "
                          "next chunk's first call immediately. Set to 0 to disable. "
                          "Default: 8.0")
    ap.add_argument("--lint-mode", choices=["batch", "per-doc", "none"], default="batch",
                     help="When to run 'openkb lint': 'batch' runs once at end of run "
                          "(default, cuts ~35-45%% redundant calls), 'per-doc' runs after "
                          "every PDF, 'none' skips linting.")
    ap.add_argument("--export-batch-jsonl", type=str, default=None, metavar="PATH",
                     help="Export DeepSeek-cache-ordered Batch API JSONL "
                          "requests to PATH instead of running synchronous OpenKB compilation.")
    args = ap.parse_args()

    if args.report:
        _print_last_report()
        return

    init_db()

    if args.stats:
        stats = get_stats()
        print("\n── Financial RAG DB Stats (MySQL) ──────────────────")
        print(f"  Companies  : {stats['companies']}")
        print(f"  Documents  : {stats['documents_ingested']}")
        print(f"  Chunks     : {stats['total_chunks']}")
        for dtype, n in stats.get("by_type", {}).items():
            print(f"  {dtype:<22}: {n} docs")
        print("----------------------------------------------------\n")
        return

    client = _minio_client()

    if args.list:
        doc_type_filter = "annual_report" if args.type == "annual" else args.type
        pdfs = list_minio_pdfs(symbol=args.symbol, doc_type_filter=doc_type_filter, year=args.year, client=client)
        print(f"\n-- MinIO objects - buckets {list(DOC_TYPE_PREFIXES.values())} - {len(pdfs)} PDF(s) --")
        for p in pdfs:
            ingested = "OK" if is_already_ingested(p["minio_key"]) else "·"
            print(f"  [{ingested}] {p['minio_key']}")
        print()
        return

    doc_type_filter = {"annual": "annual_report", "concall": "concall"}.get(args.type)

    if args.file:
        pdfs = []
        resolution_errors: List[str] = []
        for raw_path in args.file:
            try:
                pdfs.append(_resolve_single_object(raw_path, client=client))
            except ValueError as e:
                log.error(f"  X {e}")
                resolution_errors.append(str(e))
        if not pdfs:
            log.error("None of the requested --file path(s) could be resolved. Aborting.")
            sys.exit(1)
        if resolution_errors:
            log.warning(
                f"{len(resolution_errors)} of {len(args.file)} requested file(s) could not "
                f"be resolved and will be skipped; proceeding with the remaining "
                f"{len(pdfs)}."
            )
    elif args.all:
        pdfs = list_minio_pdfs(doc_type_filter=doc_type_filter, year=args.year, client=client)
        log.info(f"Found {len(pdfs)} PDF(s) across bucket(s)")
    elif args.symbol:
        pdfs = list_minio_pdfs(
            symbol=args.symbol.upper(), doc_type_filter=doc_type_filter,
            year=args.year, client=client,
        )
        if not pdfs:
            buckets = ([DOC_TYPE_PREFIXES[doc_type_filter]] if doc_type_filter
                       else list(DOC_TYPE_PREFIXES.values()))
            year_msg = f" with year {args.year}" if args.year else ""
            log.error(f"No PDFs found for {args.symbol.upper()} in bucket(s) {buckets} "
                      f"(prefix: {args.symbol.lower()}/){year_msg}")
            sys.exit(1)
    else:
        ap.print_help()
        sys.exit(1)

    if args.export_batch_jsonl:
        out_jsonl = Path(args.export_batch_jsonl)
        all_requests: List[Dict[str, Any]] = []
        batch_model = args.llm_model or "deepseek/deepseek-v4-flash"
        for p in pdfs:
            dl_path = None
            try:
                dl_path = _download_pdf(p["bucket"], p["key"], client)
                if dl_path.stat().st_size == 0:
                    log.warning(f"  ! Skipping 0-byte PDF for batch export: {p['minio_key']}")
                    continue
                reqs = build_batch_requests_for_pdf(
                    dl_path,
                    symbol=p["symbol"],
                    doc_type=p["doc_type"],
                    year=p.get("year"),
                    model=batch_model,
                )
                all_requests.extend(reqs)
            finally:
                if dl_path and dl_path.exists():
                    try:
                        dl_path.unlink()
                    except Exception:
                        pass
        written = write_batch_jsonl(all_requests, out_jsonl)
        print(f"\nExported {written} Batch API request(s) across {len(pdfs)} PDF(s) to {out_jsonl}\n")
        return

    state  = _load_state()
    lint_per_doc = args.lint_mode == "per-doc"
    report = RunReport(documents_found=len(pdfs), lint_mode=args.lint_mode)
    run_t0 = time.time()

    batch_size = max(1, args.batch_size)
    total = len(pdfs)
    workers = max(1, args.workers)
    use_parallel = workers > 1 and total > 1
    print(f"\n> Processing {total} document(s) in batches of {batch_size}"
          f"{f' with {workers} parallel workers' if use_parallel else ''}"
          f" | lint={args.lint_mode}"
          f"{' [DRY RUN]' if args.dry_run else ''}\n")

    global GLOBAL_PBAR
    GLOBAL_PBAR = tqdm.tqdm(total=total, desc="Ingesting", unit="doc", dynamic_ncols=True)
    if use_parallel:
        _run_batch_parallel(
            pdfs, args.force, args.dry_run, workers, report, total,
            llm_model=args.llm_model,
            retry_buffer_sec=args.retry_buffer_sec,
            chunk_cooldown_sec=args.chunk_cooldown_sec,
            lint_per_doc=lint_per_doc,
        )
    else:
        for batch_start in range(0, total, batch_size):
            batch = pdfs[batch_start:batch_start + batch_size]
            for idx_in_batch, pdf_info in enumerate(batch):
                global_idx = batch_start + idx_in_batch + 1
                doc_t0 = time.time()
                status = ingest_pdf(
                    pdf_info, force=args.force, client=client,
                    state=state, report=report, dry_run=args.dry_run, llm_model=args.llm_model,
                    retry_buffer_sec=args.retry_buffer_sec, chunk_cooldown_sec=args.chunk_cooldown_sec,
                    lint_per_doc=lint_per_doc,
                )
                doc_elapsed = time.time() - doc_t0
                GLOBAL_PBAR.update(1)
                tqdm.tqdm.write(f"  [DONE] {status:<26} {pdf_info['minio_key']}  ({doc_elapsed:.1f}s)")

            _save_state(state)
            log.info(f"Batch {batch_start // batch_size + 1} complete "
                     f"({min(batch_start + batch_size, total)}/{total} documents)")

    if GLOBAL_PBAR: GLOBAL_PBAR.close()

    report.finish(time.time() - run_t0)
    report.print_summary()
    saved_path = report.save()
    log.info(f"Full report saved to {saved_path}")


if __name__ == "__main__":
    main()