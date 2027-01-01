"""Direct PageIndex ingestion pipeline (no OpenKB CLI or wiki compilation).

Replaces the legacy ``openkb add`` + ``compile_long_doc`` pipeline with direct
``pageindex.PageIndexClient`` execution:
- Uses PageIndex Cloud when ``PAGEINDEX_API_KEY`` is set, or PageIndex Local
  (with ``_throttle`` bypassed by default) when unset
- Stores the hierarchical tree and page contents directly in ``.openkb/pageindex.db``
  and ``wiki/sources/<doc_name>.json``
- Generates a deterministic Markdown tree outline in ``wiki/summaries/<doc_name>.md``
  at $0 LLM cost so Admin Dashboard, EntityRegistry, and document viewer work
  without running OpenKB concept/entity compilation
- Streams live progress stages for Admin Panel polling
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import threading
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, Optional

log = logging.getLogger(__name__)

_PAGEINDEX_RUN_LOCK = threading.Lock()
_SAFE_NAME_RE = re.compile(r"[^\w.\-]+")


@dataclass
class PageIndexIngestResult:
    doc_name: str
    symbol: str
    doc_type: str
    summary_path: str
    pages_processed: int
    total_pages: int
    chars_indexed: int
    mode: str  # "pageindex_cloud" | "pageindex_local" | "pageindex_cached"
    ingest_model: str = ""


def resolve_pageindex_python() -> str:
    """Locate a Python interpreter that has the ``pageindex`` package installed."""
    override = os.getenv("PAGEINDEX_PYTHON", "").strip()
    if override and Path(override).is_file():
        return str(Path(override))

    if importlib.util.find_spec("pageindex") is not None:
        return sys.executable

    candidates = [
        shutil.which("python") or "",
        shutil.which("python3") or "",
        r"C:\Program Files\Python310\python.exe",
        r"C:\Program Files\Python311\python.exe",
        r"C:\Program Files\Python312\python.exe",
    ]
    seen: set[str] = set()
    for cand in candidates:
        if not cand or not Path(cand).is_file():
            continue
        norm = str(Path(cand).resolve())
        if norm in seen:
            continue
        seen.add(norm)
        try:
            chk = subprocess.run(
                [
                    norm,
                    "-c",
                    "import importlib.util, sys; sys.exit(0 if importlib.util.find_spec('pageindex') else 1)",
                ],
                capture_output=True,
                timeout=10,
            )
            if chk.returncode == 0:
                return norm
        except Exception:
            continue

    raise FileNotFoundError(
        "No Python interpreter with 'pageindex' installed was found. "
        "Install pageindex or set PAGEINDEX_PYTHON."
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


def _load_pageindex_settings(wiki_dir: Path) -> Dict[str, Any]:
    """Read model / concurrency / timeout from ``.openkb/config.yaml`` if present."""
    cfg: Dict[str, Any] = {}
    cfg_path = wiki_dir / ".openkb" / "config.yaml"
    if cfg_path.exists():
        try:
            import yaml

            loaded = yaml.safe_load(cfg_path.read_text(encoding="utf-8", errors="ignore"))
            if isinstance(loaded, dict):
                cfg = loaded
        except Exception as exc:
            log.debug(f"[pageindex_pipeline] Failed reading {cfg_path}: {exc}")
    return cfg


def _build_subprocess_env(wiki_dir: Path, model: str) -> Dict[str, str]:
    try:
        from config.provider_settings import apply_provider_settings_to_env
        apply_provider_settings_to_env()
    except Exception:
        pass

    env = dict(os.environ)
    backend_dir = wiki_dir.parent.parent
    repo_root = backend_dir.parent
    merged_env: Dict[str, str] = {}
    merged_env.update(_load_env_map(repo_root / ".env"))
    merged_env.update(_load_env_map(backend_dir / ".env"))
    merged_env.update(_load_env_map(wiki_dir / ".env"))
    for k, v in merged_env.items():
        if v and not env.get(k):
            env[k] = v

    low_model = (model or "").lower()
    if low_model.startswith("openrouter/"):
        ok = env.get("OPENROUTER_API_KEY") or merged_env.get("OPENROUTER_API_KEY", "")
        if ok:
            env["OPENROUTER_API_KEY"] = ok
            env["LLM_API_KEY"] = ok
    elif low_model.startswith("nvidia_nim/"):
        nk = env.get("NVIDIA_API_KEY") or merged_env.get("NVIDIA_API_KEY", "")
        if nk:
            env["NVIDIA_NIM_API_KEY"] = nk
            env["NVIDIA_API_KEY"] = nk
            env["LLM_API_KEY"] = nk
    elif "deepseek" in low_model:
        dk = env.get("DEEPSEEK_API_KEY") or merged_env.get("DEEPSEEK_API_KEY", "")
        if dk:
            env["DEEPSEEK_API_KEY"] = dk
            env["LLM_API_KEY"] = dk
    elif "gemini" in low_model:
        gk = env.get("GEMINI_API_KEY") or merged_env.get("GEMINI_API_KEY", "")
        if gk:
            env["GEMINI_API_KEY"] = gk
            env["LLM_API_KEY"] = gk
    elif "groq" in low_model or low_model.startswith("groq/"):
        gk = env.get("GROQ_API_KEY") or merged_env.get("GROQ_API_KEY", "")
        if gk:
            env["GROQ_API_KEY"] = gk
            env["LLM_API_KEY"] = gk
    elif low_model.startswith("openai/") and env.get("CUSTOM_LLM_API_KEY"):
        env["OPENAI_API_KEY"] = env["CUSTOM_LLM_API_KEY"]
        if env.get("CUSTOM_LLM_BASE_URL"):
            env["OPENAI_API_BASE"] = env["CUSTOM_LLM_BASE_URL"]
        env["LLM_API_KEY"] = env["CUSTOM_LLM_API_KEY"]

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
    orig_ext = Path(filename).suffix.lower() or ".pdf"
    # PageIndex natively parses .pdf and .md/.markdown; normalize plain text to .md
    stage_ext = ".md" if orig_ext in (".txt", ".markdown") else orig_ext

    tmp_root = (
        Path(os.getenv("INGEST_TMP_DIR", ""))
        if os.getenv("INGEST_TMP_DIR")
        else Path(os.path.join(os.getenv("LOCALAPPDATA", "") or "/tmp", "finrag_ingest"))
    )
    try:
        from config.settings import INGEST_TMP_DIR

        tmp_root = Path(INGEST_TMP_DIR)
    except Exception:
        pass

    staging_dir = tmp_root / "pageindex_staging"
    staging_dir.mkdir(parents=True, exist_ok=True)
    staged_path = staging_dir / f"{doc_name}{stage_ext}"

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


def _render_tree_outline_md(
    *,
    doc_name: str,
    symbol: str,
    doc_type: str,
    doc_description: str,
    structure: list[dict[str, Any]],
    pages: list[dict[str, Any]],
    mode: str,
) -> str:
    """Render a deterministic Markdown summary + section outline (zero LLM calls)."""
    sym = symbol.upper()
    desc_clean = (doc_description or "").replace('"', "'").strip()
    if not desc_clean:
        desc_clean = f"{doc_name} ({doc_type.replace('_', ' ')}, {len(pages)} pages)"

    lines = [
        "---",
        'type: "Summary"',
        f'symbol: "{sym}"',
        f'doc_type: "{doc_type}"',
        f'index_mode: "{mode}"',
        f'pages: {len(pages)}',
        f'description: "{desc_clean}"',
        "---",
        "",
        f"# [SYMBOL: {sym}] {doc_name}",
        "",
        desc_clean,
        "",
        "## PageIndex Tree Outline",
        "",
    ]

    def _walk(nodes: list[dict[str, Any]], depth: int = 0) -> None:
        indent = "  " * depth
        for node in nodes:
            title = str(node.get("title") or "Untitled").strip()
            start_i = node.get("start_index")
            end_i = node.get("end_index")
            pg_range = (
                f" (pp. {start_i}-{end_i})"
                if start_i is not None and end_i is not None
                else (f" (p. {start_i})" if start_i is not None else "")
            )
            summary = re.sub(r"\s+", " ", str(node.get("summary") or "")).strip()
            bullet = f"{indent}- **{title}**{pg_range}"
            if summary:
                bullet += f": {summary[:240]}"
            lines.append(bullet)
            children = node.get("nodes") or []
            if children:
                _walk(children, depth + 1)

    if structure:
        _walk(structure)
    else:
        lines.append(f"- Full Document ({len(pages)} pages)")

    if pages:
        lines.extend(["", "## Opening Excerpt", ""])
        for p in pages[:2]:
            txt = str(p.get("content") or "").strip()
            if txt:
                lines.append(f"### Page {p.get('page', 1)}")
                lines.append(txt[:1500])
                lines.append("")

    return "\n".join(lines).rstrip() + "\n"


def _persist_pageindex_artifacts(
    *,
    wiki_root: Path,
    doc_name: str,
    symbol: str,
    doc_type: str,
    staged_path: Path,
    pages: list[dict[str, Any]],
    structure: list[dict[str, Any]],
    doc_description: str,
    doc_id: str,
    mode: str,
    auto_enrich: Optional[bool] = None,
) -> Path:
    """Normalize ``pageindex.db`` entry and write ``wiki/sources`` & ``wiki/summaries``.

    When ``PAGEINDEX_AUTO_ENRICH`` is enabled (default ``1``), automatically runs
    the full V7 enrichment stack once per uploaded document (fail-open so uploads
    never break if Gemini is unavailable or rate-limited):
      1. Quality-gated Vision repair on broken currency glyphs / chart slides.
      2. Fine leaf splitting (<=3 pp concalls/PPTs, <=4 pp ARs) + slide overlap trim.
      3. One-time batched Gemini Flash-Lite leaf titles & dense factual summaries.
      4. Offline ``all-MiniLM-L6-v2`` dense embeddings for large AR trees (>80 leaves).
    """
    sym = (symbol or "GENERAL").upper()
    summaries_dir = wiki_root / "wiki" / "summaries"
    summaries_dir.mkdir(parents=True, exist_ok=True)

    from rag.pageindex_tree import _flatten_tree_nodes, upsert_pageindex_document

    file_bytes = staged_path.read_bytes() if staged_path.exists() else json.dumps(pages).encode("utf-8")
    file_hash = hashlib.sha256(file_bytes).hexdigest()

    should_enrich = (
        auto_enrich
        if auto_enrich is not None
        else os.getenv("PAGEINDEX_AUTO_ENRICH", "1").strip().lower() not in ("0", "false", "no")
    )
    if should_enrich and pages:
        try:
            from rag.pageindex_enrich import (
                NodeEmbeddingIndex,
                detect_source_subtype,
                repair_flagged_pages_vision,
                split_oversized_nodes,
                summarize_leaves_with_gemini,
            )

            enrich_model = os.getenv("PAGEINDEX_ENRICH_MODEL", "gemini-3.1-flash-lite").strip() or "gemini-3.1-flash-lite"
            max_vis = int(os.getenv("PAGEINDEX_MAX_VISION_PAGES", "20"))
            subtype = detect_source_subtype(doc_name, doc_type, pages)
            api_key = os.getenv("GEMINI_API_KEY", "").strip()

            if api_key and staged_path.exists() and staged_path.suffix.lower() == ".pdf" and max_vis > 0:
                try:
                    repaired = repair_flagged_pages_vision(
                        doc_name,
                        pages,
                        pdf_path=staged_path,
                        api_key=api_key,
                        model=enrich_model,
                        file_hash=file_hash,
                        cache_dir=wiki_root / "wiki" / "page_repairs",
                        max_pages=max_vis,
                    )
                    if repaired:
                        log.info(f"[pageindex_pipeline] Auto vision-repaired {repaired} page(s) for {doc_name}")
                except Exception as vis_exc:
                    log.warning(f"[pageindex_pipeline] Auto vision repair skipped for {doc_name}: {vis_exc}")

            # Deterministic fallback for any page with broken Rupee 'J' glyphs not covered by Vision
            from rag.pageindex_enrich import repair_broken_rupee_glyphs

            glyph_fixed = 0
            for p_obj in pages:
                raw_c = str(p_obj.get("content", "") or "")
                if "[VERIFIED VISUAL TRANSCRIPTION]" in raw_c:
                    continue
                fixed_c = repair_broken_rupee_glyphs(raw_c)
                if fixed_c != raw_c:
                    p_obj["content"] = fixed_c
                    glyph_fixed += 1
            if glyph_fixed:
                log.info(f"[pageindex_pipeline] Repaired broken currency glyphs on {glyph_fixed} page(s) for {doc_name}")

            if structure:
                structure = split_oversized_nodes(structure, pages, doc_type=subtype)
            if api_key and structure:
                try:
                    summarized = summarize_leaves_with_gemini(
                        doc_name,
                        structure,
                        pages,
                        api_key=api_key,
                        model=enrich_model,
                        file_hash=file_hash,
                        cache_dir=wiki_root / "wiki" / "trees_enriched",
                    )
                    if summarized:
                        log.info(f"[pageindex_pipeline] Auto summarized {summarized} leaf node(s) for {doc_name}")
                except Exception as sum_exc:
                    log.warning(f"[pageindex_pipeline] Auto leaf summarization skipped for {doc_name}: {sum_exc}")

            # Refresh content hash if pages were enriched by Vision repair
            file_hash = hashlib.sha256(
                json.dumps({"base": file_hash, "n_struct": len(structure)}, sort_keys=True).encode("utf-8")
                + json.dumps(pages, ensure_ascii=False).encode("utf-8")
            ).hexdigest()

            if structure:
                try:
                    flat_all = _flatten_tree_nodes(structure, doc_name)
                    leaves = [n for n in flat_all if n.get("is_leaf", True)]
                    if len(leaves) > 80:
                        NodeEmbeddingIndex(wiki_root / ".openkb").ensure_doc(doc_name, file_hash, leaves)
                except Exception as emb_exc:
                    log.warning(f"[pageindex_pipeline] Auto dense embedding skipped for {doc_name}: {emb_exc}")
        except Exception as enr_exc:
            log.warning(f"[pageindex_pipeline] Auto enrichment skipped for {doc_name}: {enr_exc}")

    tagged_desc = doc_description.strip()
    if f"[SYMBOL: {sym}]" not in tagged_desc:
        tagged_desc = (
            f"[SYMBOL: {sym}] {tagged_desc}"
            if tagged_desc
            else f"[SYMBOL: {sym}] {doc_name} ({doc_type.replace('_', ' ')}, {len(pages)} pages)"
        )

    upsert_pageindex_document(
        wiki_root=wiki_root,
        doc_name=doc_name,
        doc_description=tagged_desc,
        structure=structure,
        pages=pages,
        file_hash=file_hash,
        doc_type=staged_path.suffix.lstrip(".") or "pdf",
        doc_id=doc_id,
        match_filenames=(staged_path.name, f"{doc_name}.pdf"),
        symbol=sym,
        filing_type=doc_type,
    )

    summary_md = summaries_dir / f"{doc_name}.md"
    summary_text = _render_tree_outline_md(
        doc_name=doc_name,
        symbol=sym,
        doc_type=doc_type,
        doc_description=tagged_desc,
        structure=structure,
        pages=pages,
        mode=mode,
    )
    summary_md.write_text(summary_text, encoding="utf-8")
    return summary_md


def _best_effort_mysql_sync(
    *, minio_key: Optional[str], symbol: str, doc_type: str, file_size: int, pages_count: int
) -> None:
    if not minio_key:
        return
    try:
        from db.database import init_db, mark_document_ingested, upsert_document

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
        log.debug(f"[pageindex_pipeline] Optional MySQL sync skipped: {exc}")


# Direct PageIndex runner executed in a Python environment that has ``pageindex`` installed.
# No ``openkb`` imports, no ``compile_long_doc``, no concepts/entities generation.
_DIRECT_PAGEINDEX_RUNNER = r"""
import json
import os
import sys
from pathlib import Path

staged_path = Path(sys.argv[1])
storage_dir = Path(sys.argv[2])
out_json_path = Path(sys.argv[3])
model = sys.argv[4]
total_pages = int(sys.argv[5])
max_concurrency = int(sys.argv[6])
add_summary = sys.argv[7] == "1"
add_desc = sys.argv[8] == "1"
fast_mode = sys.argv[9] == "1"
use_cloud = (sys.argv[10] == "1") if len(sys.argv) > 10 else bool((os.getenv("PAGEINDEX_API_KEY") or "").strip())

if not use_cloud:
    # Set explicitly before importing pageindex so pageindex.__init__._load_dotenv()
    # cannot re-populate PAGEINDEX_API_KEY from cwd/.env when DeepSeek local mode is chosen.
    os.environ["PAGEINDEX_API_KEY"] = ""

if fast_mode:
    import pageindex.index.utils as _pi_u
    _pi_u._throttle = lambda: None

from pageindex import IndexConfig, PageIndexClient

api_key = ((os.getenv("PAGEINDEX_API_KEY") or "").strip() or None) if use_cloud else None
mode = "pageindex_cloud" if api_key else "pageindex_local"

print(f"[pageindex] mode={mode} model={model} pages={total_pages}", flush=True)

extra_llm_params = None
if os.getenv("PAGEINDEX_DISABLE_THINKING", "0").strip() == "1":
    extra_llm_params = {"extra_body": {"chat_template_kwargs": {"enable_thinking": False}}}

toc_pages_env = int(os.getenv("PAGEINDEX_TOC_CHECK_PAGES", "20") or "20")

index_cfg = IndexConfig(
    model=model,
    toc_check_page_num=toc_pages_env,
    if_add_node_id=True,
    if_add_node_text=False,
    if_add_node_summary=add_summary,
    if_add_doc_description=add_desc,
    max_concurrency=max_concurrency,
    llm_params=extra_llm_params,
)

client = PageIndexClient(
    api_key=api_key,
    model=model,
    storage_path=str(storage_dir),
    index_config=index_cfg,
)
col = client.collection("default")

doc_id = col.add(str(staged_path))
print(f"[pageindex] doc_id={doc_id}", flush=True)

doc = col.get_document(doc_id, include_text=False)
structure = doc.get("structure") or []
doc_description = doc.get("doc_description") or ""


def _normalize_structure_indices(nodes):
    max_idx = 0
    for node in nodes:
        if node.get("start_index") is None and node.get("line_num") is not None:
            node["start_index"] = int(node["line_num"])
            node["end_index"] = int(node["line_num"])
        for k in ("start_index", "end_index"):
            v = node.get(k)
            if isinstance(v, int) and v > max_idx:
                max_idx = v
        children = node.get("nodes") or []
        if children:
            c_max = _normalize_structure_indices(children)
            if c_max > max_idx:
                max_idx = c_max
    return max_idx


struct_max_page = _normalize_structure_indices(structure)
fetch_max_page = max(total_pages, struct_max_page, 1)

pages = []
if fetch_max_page > 0:
    try:
        for start in range(1, fetch_max_page + 1, 1000):
            end = min(fetch_max_page, start + 999)
            batch = col.get_page_content(doc_id, f"{start}-{end}") or []
            pages.extend(batch)
    except Exception as exc:
        print(f"[pageindex] get_page_content fallback: {exc}", flush=True)

out_json_path.write_text(
    json.dumps(
        {
            "doc_id": doc_id,
            "mode": mode,
            "doc_description": doc_description,
            "structure": structure,
            "pages": pages,
        },
        ensure_ascii=False,
    ),
    encoding="utf-8",
)
print(f"[pageindex] complete nodes={len(structure)}", flush=True)
"""


def _build_pageindex_command(
    python_exe: str,
    staged_path: Path,
    storage_dir: Path,
    out_json_path: Path,
    *,
    model: str,
    total_pages: int,
    max_concurrency: int,
    add_summary: bool,
    add_desc: bool,
    fast_mode: bool,
    use_cloud: bool = False,
) -> list[str]:
    return [
        python_exe,
        "-u",
        "-c",
        _DIRECT_PAGEINDEX_RUNNER,
        str(staged_path),
        str(storage_dir),
        str(out_json_path),
        model,
        str(max(1, total_pages)),
        str(max(1, max_concurrency)),
        "1" if add_summary else "0",
        "1" if add_desc else "0",
        "1" if fast_mode else "0",
        "1" if use_cloud else "0",
    ]


def ingest_via_pageindex(
    *,
    filename: str,
    symbol: str,
    doc_type: str = "annual_report",
    wiki_dir: str = "backend/data/openkb_wiki",
    content_bytes: Optional[bytes] = None,
    minio_key: Optional[str] = None,
    model: Optional[str] = None,
    ingest_engine: Optional[str] = None,
    progress_cb: Optional[Callable[[int, str, int, int], None]] = None,
    timeout_sec: int = 1800,
) -> PageIndexIngestResult:
    """Ingest a document directly through ``pageindex.PageIndexClient`` (no OpenKB)."""
    wiki_root = Path(wiki_dir).resolve()
    openkb_dir = wiki_root / ".openkb"
    openkb_dir.mkdir(parents=True, exist_ok=True)
    sym = (symbol or "GENERAL").upper()
    doc_name = build_doc_name(filename, sym, force_symbol_prefix=bool(minio_key or sym != "GENERAL"))

    def _emit(pct: int, stage: str, proc_pages: int = 0, tot_pages: int = 0) -> None:
        if progress_cb:
            progress_cb(pct, stage, proc_pages, tot_pages)

    try:
        from config.provider_settings import apply_provider_settings_to_env
        apply_provider_settings_to_env()
    except Exception:
        pass

    engine = (ingest_engine or "auto").strip().lower()
    supported_engines = (
        "auto", "pageindex_api", "cloud", "pageindex",
        "deepseek_api", "deepseek", "local",
        "groq", "openrouter", "nvidia", "gemini", "custom",
    )
    if engine not in supported_engines:
        raise ValueError(
            f"Unsupported ingest_engine '{ingest_engine}'. "
            "Use 'deepseek_api', 'pageindex_api', 'groq', 'openrouter', 'nvidia', 'gemini', 'custom', or 'auto'."
        )

    cfg = _load_pageindex_settings(wiki_root)
    if engine in ("deepseek_api", "deepseek") and not model:
        ds_cfg_model = os.getenv("DEEPSEEK_INGEST_MODEL", "").strip()
        if ds_cfg_model and "/" not in ds_cfg_model:
            ds_cfg_model = f"deepseek/{ds_cfg_model}"
        eff_model = ds_cfg_model or "deepseek/deepseek-flash"
    elif engine == "groq" and not model:
        gm = os.getenv("GROQ_MODEL", "").strip() or "openai/gpt-oss-120b"
        eff_model = gm if gm.startswith("groq/") else f"groq/{gm}"
    elif engine == "openrouter" and not model:
        om = os.getenv("OPENROUTER_MODEL", "").strip() or "deepseek/deepseek-chat"
        eff_model = om if om.startswith("openrouter/") else f"openrouter/{om}"
    elif engine == "nvidia" and not model:
        nm = os.getenv("NVIDIA_MODEL", "").strip() or "nvidia/nemotron-3.5-lightning-30b-a3b"
        eff_model = nm if nm.startswith("nvidia_nim/") else f"nvidia_nim/{nm}"
    elif engine == "gemini" and not model:
        gem = os.getenv("GEMINI_MODEL", "").strip() or "gemini-2.5-flash"
        eff_model = gem if gem.startswith("gemini/") else f"gemini/{gem}"
    elif engine == "custom" and not model:
        cm = os.getenv("CUSTOM_LLM_MODEL", "").strip()
        if not cm:
            raise ValueError("CUSTOM_LLM_MODEL is not configured for Custom PageIndex ingestion.")
        eff_model = cm if "/" in cm else f"openai/{cm}"
    else:
        eff_model = (
            model
            or os.getenv("PAGEINDEX_MODEL", "").strip()
            or str(cfg.get("model") or "deepseek/deepseek-flash")
        )
    eff_concurrency = int(
        os.getenv("PAGEINDEX_MAX_CONCURRENCY", "").strip()
        or cfg.get("concurrency")
        or 12
    )
    add_summary = os.getenv("PAGEINDEX_NODE_SUMMARIES", "0").strip().lower() in ("1", "true", "yes", "on")
    add_desc = os.getenv("PAGEINDEX_DOC_DESCRIPTION", "0").strip().lower() in ("1", "true", "yes", "on")
    fast_mode = os.getenv("OPENKB_FAST_PAGEINDEX", "1").strip().lower() not in ("0", "false", "no", "off")
    if os.getenv("PAGEINDEX_FAST", "").strip().lower() in ("0", "false", "no", "off"):
        fast_mode = False

    _emit(2, "Preparing document for PageIndex...")
    staged_path = _stage_source_file(
        filename=filename,
        doc_name=doc_name,
        wiki_dir=wiki_root,
        content_bytes=content_bytes,
        minio_key=minio_key,
        progress_cb=progress_cb,
    )

    is_pdf = staged_path.suffix.lower() == ".pdf"
    if is_pdf:
        _emit(6, "Inspecting PDF pages...")
        local_pages = _inspect_pdf_pages(staged_path)
        total_pages = len(local_pages)
    else:
        raw_txt = staged_path.read_text(encoding="utf-8", errors="replace")
        if not raw_txt.strip():
            raise ValueError(f"Document '{filename}' is empty")
        local_pages = [{"page": 1, "content": raw_txt, "images": []}]
        total_pages = 1

    py_exe = resolve_pageindex_python()
    sub_env = _build_subprocess_env(wiki_root, eff_model)
    if engine in ("pageindex_api", "cloud", "pageindex"):
        if not sub_env.get("PAGEINDEX_API_KEY", "").strip():
            raise ValueError("PAGEINDEX_API_KEY is not configured for PageIndex Cloud ingestion.")
        using_cloud = True
    elif engine in ("deepseek_api", "deepseek", "local"):
        sub_env["PAGEINDEX_API_KEY"] = ""
        if "deepseek" in eff_model.lower() and not sub_env.get("DEEPSEEK_API_KEY", "").strip():
            raise ValueError("DEEPSEEK_API_KEY is not configured for DeepSeek ingestion.")
        using_cloud = False
    elif engine == "groq":
        sub_env["PAGEINDEX_API_KEY"] = ""
        if not sub_env.get("GROQ_API_KEY", "").strip():
            raise ValueError("GROQ_API_KEY is not configured for Groq ingestion.")
        using_cloud = False
    elif engine == "openrouter":
        sub_env["PAGEINDEX_API_KEY"] = ""
        if not sub_env.get("OPENROUTER_API_KEY", "").strip():
            raise ValueError("OPENROUTER_API_KEY is not configured for OpenRouter ingestion.")
        using_cloud = False
    elif engine == "nvidia":
        sub_env["PAGEINDEX_API_KEY"] = ""
        if not sub_env.get("NVIDIA_API_KEY", "").strip():
            raise ValueError("NVIDIA_API_KEY is not configured for NVIDIA NIM ingestion.")
        using_cloud = False
    elif engine == "gemini":
        sub_env["PAGEINDEX_API_KEY"] = ""
        if not sub_env.get("GEMINI_API_KEY", "").strip():
            raise ValueError("GEMINI_API_KEY is not configured for Gemini ingestion.")
        using_cloud = False
    elif engine == "custom":
        sub_env["PAGEINDEX_API_KEY"] = ""
        if not sub_env.get("CUSTOM_LLM_API_KEY", "").strip():
            raise ValueError("CUSTOM_LLM_API_KEY is not configured for Custom ingestion.")
        using_cloud = False
    else:
        using_cloud = bool(sub_env.get("PAGEINDEX_API_KEY", "").strip())

    if not using_cloud:
        sub_env.setdefault("PAGEINDEX_LLM_TIMEOUT", "45")
    elif "litellm" in cfg and isinstance(cfg["litellm"], dict) and cfg["litellm"].get("timeout"):
        sub_env.setdefault("PAGEINDEX_LLM_TIMEOUT", str(cfg["litellm"]["timeout"]))

    if eff_model.lower().startswith("nvidia_nim/") or "nemotron" in eff_model.lower():
        sub_env.setdefault("PAGEINDEX_DISABLE_THINKING", "1")
    if (doc_type or "").lower() == "concall":
        sub_env.setdefault("PAGEINDEX_TOC_CHECK_PAGES", "3")
    if engine in ("nvidia", "groq", "openrouter", "gemini"):
        eff_concurrency = min(eff_concurrency, 4)

    out_json_path = staged_path.with_suffix(".pageindex_out.json")
    cmd = _build_pageindex_command(
        py_exe,
        staged_path,
        openkb_dir,
        out_json_path,
        model=eff_model,
        total_pages=total_pages,
        max_concurrency=eff_concurrency,
        add_summary=add_summary,
        add_desc=add_desc,
        fast_mode=fast_mode,
        use_cloud=using_cloud,
    )

    mode_label = "PageIndex Cloud" if using_cloud else f"PageIndex ({eff_model})"
    log.info(
        f"[pageindex_pipeline] Starting {doc_name} | engine={engine} | "
        f"mode={'pageindex_cloud' if using_cloud else 'pageindex_local'} | model={eff_model} | pages={total_pages}"
    )
    _emit(10, f"Starting {mode_label} on {total_pages} page(s)...", 0, total_pages)

    output_lines: list[str] = []
    if not _PAGEINDEX_RUN_LOCK.acquire(timeout=10):
        raise RuntimeError(
            "Another PageIndex ingestion is already running; please wait for it to finish or retry."
        )
    try:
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
        timed_out = False

        def _kill_on_timeout() -> None:
            nonlocal timed_out
            timed_out = True
            try:
                proc.kill()
            except Exception:
                pass

        watchdog = threading.Timer(timeout_sec, _kill_on_timeout)
        watchdog.daemon = True
        watchdog.start()
        try:
            assert proc.stdout is not None
            for raw_line in proc.stdout:
                line = raw_line.rstrip("\r\n")
                if not line.strip():
                    continue
                output_lines.append(line)
                low = line.lower()

                if "parsing pdf" in low:
                    _emit(18, "PageIndex parsing PDF pages...", total_pages // 6, total_pages)
                elif "find_toc_pages" in low:
                    _emit(26, "PageIndex scanning document TOC pages...", total_pages // 3, total_pages)
                elif "generate_toc_init" in low or "generate_toc_continue" in low:
                    _emit(38, "PageIndex building hierarchical section tree...", total_pages // 2, total_pages)
                elif "verify_toc" in low:
                    _emit(56, "PageIndex verifying section page boundaries...", int(total_pages * 0.65), total_pages)
                elif "fix_incorrect_toc" in low:
                    _emit(68, "PageIndex refining section page boundaries...", int(total_pages * 0.75), total_pages)
                elif "large node:" in low:
                    _emit(74, "PageIndex expanding large document sections...", int(total_pages * 0.8), total_pages)
                elif "[pageindex] doc_id=" in low:
                    _emit(84, "PageIndex tree built; syncing local store...", total_pages, total_pages)
                elif "[pageindex] complete" in low:
                    _emit(88, "PageIndex indexing complete", total_pages, total_pages)

            rc = proc.wait(timeout=30)
        finally:
            watchdog.cancel()

        if timed_out:
            raise TimeoutError(f"PageIndex exceeded {timeout_sec}s for {doc_name}")
    finally:
        _PAGEINDEX_RUN_LOCK.release()

    if rc != 0:
        tail = "\n".join(output_lines[-15:])
        raise RuntimeError(f"PageIndex failed (exit {rc}):\n{tail}")

    if not out_json_path.exists():
        tail = "\n".join(output_lines[-15:])
        raise RuntimeError(f"PageIndex finished without output payload. Output:\n{tail}")

    payload = json.loads(out_json_path.read_text(encoding="utf-8"))
    doc_id = str(payload.get("doc_id") or uuid.uuid4())
    mode = str(payload.get("mode") or ("pageindex_cloud" if using_cloud else "pageindex_local"))
    structure = payload.get("structure") or []
    doc_description = str(payload.get("doc_description") or "")
    pages = payload.get("pages") or local_pages
    if not pages:
        pages = local_pages
    total_pages = max(total_pages, len(pages))

    _emit(92, "Persisting PageIndex tree in pageindex.db...", total_pages, total_pages)
    summary_md = _persist_pageindex_artifacts(
        wiki_root=wiki_root,
        doc_name=doc_name,
        symbol=sym,
        doc_type=doc_type,
        staged_path=staged_path,
        pages=pages,
        structure=structure,
        doc_description=doc_description,
        doc_id=doc_id,
        mode=mode,
    )

    try:
        from agent.entity_registry import register_entity

        register_entity(sym, sym)
    except Exception:
        pass

    _emit(96, "Syncing PageIndex tree metadata...", total_pages, total_pages)

    _best_effort_mysql_sync(
        minio_key=minio_key,
        symbol=sym,
        doc_type=doc_type,
        file_size=staged_path.stat().st_size if staged_path.exists() else 0,
        pages_count=total_pages,
    )

    for tmp_f in (staged_path, out_json_path):
        try:
            tmp_f.unlink(missing_ok=True)
        except Exception:
            pass

    chars_indexed = sum(len(str(p.get("content") or "")) for p in pages)
    resolved_model = "pageindex_cloud" if mode == "pageindex_cloud" else eff_model
    log.info(
        f"[pageindex_pipeline] Completed {doc_name} | mode={mode} | model={resolved_model} | "
        f"pages={total_pages} | chars={chars_indexed}"
    )
    _emit(100, f"Completed & indexed via PageIndex ({mode} • {resolved_model})", total_pages, total_pages)
    return PageIndexIngestResult(
        doc_name=doc_name,
        symbol=sym,
        doc_type=doc_type,
        summary_path=str(summary_md),
        pages_processed=total_pages,
        total_pages=total_pages,
        chars_indexed=chars_indexed,
        mode=mode,
        ingest_model=resolved_model,
    )
