"""
Reusable PageIndex enrichment CLI (works for any Nifty Annual Report, PPT, or Concall).

Runs once per document (permanently cached by ``file_hash``):
  1. Generic page-quality gate -> Gemini Vision transcription for flagged chart/table/glyph pages.
  2. Fine leaf splitting (<=3 pp concalls/PPTs, <=4 pp annual reports) + slide-overlap trimming.
  3. One-time batched Gemini Flash-Lite leaf topic titles & dense factual summaries.
  4. Syncs updated pages, structure, and FTS5 index in ``pageindex.db`` (+ ``wiki/sources/*.json``).
  5. Precomputes local ``all-MiniLM-L6-v2`` embeddings for large AR trees (>80 leaf nodes).

Usage:
    .\.venv\Scripts\python.exe scripts/enrich_pageindex.py --dry-run
    .\.venv\Scripts\python.exe scripts/enrich_pageindex.py --symbols M&M SOLARINDS PARAS NETWEB APOLLO
"""

from __future__ import annotations

import argparse
import contextlib
import json
import logging
import os
import re
import sqlite3
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

ROOT_DIR = Path(__file__).resolve().parent.parent
BACKEND_DIR = ROOT_DIR / "backend"
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from dotenv import load_dotenv  # noqa: E402

load_dotenv(ROOT_DIR / ".env")

from rag.pageindex_enrich import (  # noqa: E402
    NodeEmbeddingIndex,
    detect_source_subtype,
    iter_leaf_nodes,
    page_needs_visual_repair,
    repair_flagged_pages_vision,
    split_oversized_nodes,
    stable_content_hash,
    summarize_leaves_with_gemini,
)
from rag.pageindex_tree import (  # noqa: E402
    _flatten_tree_nodes,
    _resolve_wiki_dir,
    _sync_doc_fts_nodes,
)

logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
log = logging.getLogger("enrich_pageindex")


def _norm_prefix(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", (text or "").lower())[:60]


def _resolve_pdf_source(
    doc_name: str,
    file_path: str,
    pages: Sequence[Dict[str, Any]],
    wiki_dir: Path,
) -> Tuple[Optional[Path], Optional[List[Tuple[int, int, Path]]]]:
    """Locate the raw PDF file (or split ``*_partN.pdf`` series) for ``doc_name``.

    Returns ``(single_pdf_path, part_ranges)`` where ``part_ranges`` is
    ``[(start_page_1idx, end_page_1idx, path), ...]`` for split AR PDFs.
    """
    fp = Path(file_path) if file_path else None
    if fp and fp.suffix.lower() == ".pdf" and fp.exists():
        return fp, None

    total_pages = len(pages)
    if total_pages == 0:
        return None, None

    import pymupdf

    p1_norm = _norm_prefix(str(pages[0].get("content", "")))
    p2_norm = _norm_prefix(str(pages[1].get("content", ""))) if total_pages > 1 else ""

    # 1. Exact page-count + text-prefix match in .openkb/files/default/*.pdf
    uploads_dir = wiki_dir / ".openkb" / "files" / "default"
    if uploads_dir.exists():
        candidates: List[Path] = []
        for cand in sorted(uploads_dir.glob("*.pdf")):
            try:
                with pymupdf.open(str(cand)) as d:
                    if len(d) == total_pages:
                        candidates.append(cand)
            except Exception:
                continue
        if len(candidates) == 1:
            return candidates[0], None
        for cand in candidates:
            try:
                with pymupdf.open(str(cand)) as d:
                    c1 = _norm_prefix(d[0].get_text())
                    c2 = _norm_prefix(d[1].get_text()) if len(d) > 1 else ""
                    if (p1_norm and c1[:24] == p1_norm[:24]) or (p2_norm and c2[:24] == p2_norm[:24]):
                        return cand, None
            except Exception:
                continue

    # 2. Split *_partN.pdf files in raw/ whose page counts sum to total_pages
    raw_dir = wiki_dir / "raw"
    if raw_dir.exists():
        groups: Dict[str, List[Tuple[int, Path]]] = {}
        for p in raw_dir.glob("*.pdf"):
            m = re.match(r"^(.*)_part(\d+)\.pdf$", p.name, re.I)
            if m:
                groups.setdefault(m.group(1), []).append((int(m.group(2)), p))
        for prefix, parts in groups.items():
            parts.sort(key=lambda x: x[0])
            ranges: List[Tuple[int, int, Path]] = []
            cursor = 1
            for _, p in parts:
                try:
                    with pymupdf.open(str(p)) as d:
                        n = len(d)
                except Exception:
                    ranges = []
                    break
                ranges.append((cursor, cursor + n - 1, p))
                cursor += n
            if ranges and (cursor - 1) == total_pages:
                # Verify match via doc_name prefix or page-1 text prefix
                if prefix.lower() in doc_name.lower() or doc_name.lower().endswith(prefix.lower()):
                    return None, ranges
                try:
                    with pymupdf.open(str(ranges[0][2])) as d:
                        if p1_norm and _norm_prefix(d[0].get_text())[:20] == p1_norm[:20]:
                            return None, ranges
                except Exception:
                    continue

    return None, None


def _repair_split_parts_vision(
    doc_name: str,
    pages: List[Dict[str, Any]],
    part_ranges: List[Tuple[int, int, Path]],
    *,
    api_key: str,
    model: str,
    file_hash: str,
    cache_dir: Path,
    max_pages: int,
    dpi: int,
) -> int:
    """Apply Gemini Vision repair across split ``*_partN.pdf`` AR files cleanly."""
    import base64
    import time
    import pymupdf
    from rag.pageindex_enrich import (
        VISION_PROMPT_VERSION,
        _NUM_TOKEN_RE,
        _gemini_generate_content,
        strip_image_markdown,
    )

    cache_dir.mkdir(parents=True, exist_ok=True)
    cache_path = cache_dir / f"{doc_name}.json"
    cached_pages: Dict[str, str] = {}
    if cache_path.exists():
        try:
            blob = json.loads(cache_path.read_text(encoding="utf-8"))
            if blob.get("prompt_version") == VISION_PROMPT_VERSION and blob.get("file_hash") == file_hash:
                cached_pages = dict(blob.get("pages") or {})
        except Exception:
            cached_pages = {}

    flagged: List[Tuple[int, Dict[str, Any], List[str]]] = []
    applied = 0
    for i, p_obj in enumerate(pages):
        pno = int(p_obj.get("page", i + 1))
        raw = str(p_obj.get("content", "") or "")
        if "[VERIFIED VISUAL TRANSCRIPTION]" in raw:
            continue
        ck = str(pno)
        if ck in cached_pages and cached_pages[ck]:
            p_obj["content"] = f"{strip_image_markdown(raw).strip()}\n\n[VERIFIED VISUAL TRANSCRIPTION]\n{cached_pages[ck]}"
            applied += 1
            continue
        reasons = page_needs_visual_repair(raw, has_images=("![image]" in raw))
        if reasons:
            flagged.append((pno, p_obj, reasons))

    if not flagged or not api_key:
        return applied

    # Prefer earlier core pages (financial overview, business model, KPIs) + multi-defect pages
    flagged.sort(
        key=lambda item: (
            1 if item[0] <= 75 else 0,
            len(item[2]),
            len(_NUM_TOKEN_RE.findall(str(item[1].get("content", "")))),
        ),
        reverse=True,
    )
    to_repair = flagged[:max_pages]

    def _find_part(pno: int) -> Optional[Tuple[Path, int]]:
        for s_p, e_p, pth in part_ranges:
            if s_p <= pno <= e_p:
                return pth, pno - s_p
        return None

    updated = False
    for pno, p_obj, reasons in to_repair:
        loc = _find_part(pno)
        if not loc:
            continue
        pth, idx0 = loc
        try:
            with pymupdf.open(str(pth)) as d:
                pix = d[idx0].get_pixmap(dpi=dpi)
            png_b64 = base64.b64encode(pix.tobytes("png")).decode("ascii")
            prompt = (
                "Transcribe all financial figures, tables, charts, and labels visible on this page "
                "accurately into clean Markdown.\n"
                "Rules:\n"
                "1. For TABLES: preserve exact row labels AND exact column headers/periods.\n"
                "2. For BAR/LINE CHARTS: write explicit bullet pairs mapping each label/period to its value.\n"
                "3. Restore true currency symbols (₹, $, %, Cr, Mn) exactly as visually printed.\n"
                "4. Copy numbers verbatim — do NOT compute, round, or invent values.\n"
                "5. Be concise; skip decorative logos/footers."
            )
            md = _gemini_generate_content(
                [{"text": prompt}, {"inlineData": {"mimeType": "image/png", "data": png_b64}}],
                api_key=api_key,
                model=model,
                max_output_tokens=1800,
                timeout=60.0,
            )
            if md and len(md) >= 30:
                clean_raw = strip_image_markdown(str(p_obj.get("content", "") or "")).strip()
                p_obj["content"] = f"{clean_raw}\n\n[VERIFIED VISUAL TRANSCRIPTION]\n{md}"
                cached_pages[str(pno)] = md
                updated = True
                applied += 1
                log.info(f"[enrich] Vision repaired {doc_name} p.{pno} ({reasons}) -> {len(md)} chars")
        except Exception as exc:
            log.warning(f"[enrich] Vision repair failed for {doc_name} p.{pno}: {exc}")
        time.sleep(0.4)

    if updated:
        cache_path.write_text(
            json.dumps(
                {
                    "doc_name": doc_name,
                    "file_hash": file_hash,
                    "prompt_version": VISION_PROMPT_VERSION,
                    "model": model,
                    "pages": cached_pages,
                },
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )
    return applied


def main() -> None:
    parser = argparse.ArgumentParser(description="Enrich pageindex.db with fine leaf splits, summaries, vision repair, and dense embeddings.")
    parser.add_argument("--symbols", nargs="*", default=None, help="Filter by symbols (e.g. M&M SOLARINDS PARAS NETWEB APOLLO).")
    parser.add_argument("--docs", nargs="*", default=None, help="Filter by exact doc_name(s).")
    parser.add_argument("--model", type=str, default="gemini-3.1-flash-lite", help="Gemini model for one-time summaries & vision.")
    parser.add_argument("--max-vision-pages", type=int, default=14, help="Max flagged pages to VLM-transcribe per doc.")
    parser.add_argument("--skip-vision", action="store_true", help="Skip Gemini Vision repair step.")
    parser.add_argument("--skip-summaries", action="store_true", help="Skip Gemini leaf summary step.")
    parser.add_argument("--skip-embeddings", action="store_true", help="Skip local MiniLM embedding step.")
    parser.add_argument("--dry-run", action="store_true", help="Inspect splits & flagged pages without API calls or DB writes.")
    args = parser.parse_args()

    wiki_dir = _resolve_wiki_dir("backend/data/openkb_wiki")
    db_path = wiki_dir / ".openkb" / "pageindex.db"
    summary_cache_dir = wiki_dir / "wiki" / "trees_enriched"
    vision_cache_dir = wiki_dir / "wiki" / "page_repairs"
    api_key = os.getenv("GEMINI_API_KEY", "").strip()

    with contextlib.closing(sqlite3.connect(str(db_path))) as conn:
        rows = conn.execute(
            "SELECT doc_id, doc_name, symbol, filing_type, fiscal_year, quarter, file_path, file_hash, structure, pages "
            "FROM documents ORDER BY symbol, doc_name"
        ).fetchall()

    sym_filter = {s.upper() for s in args.symbols} if args.symbols else None
    doc_filter = set(args.docs) if args.docs else None
    embed_index = NodeEmbeddingIndex(wiki_dir / ".openkb") if not args.skip_embeddings else None

    for doc_id, doc_name, symbol, filing_type, fiscal_year, quarter, file_path, orig_hash, struct_raw, pages_raw in rows:
        if sym_filter and (symbol or "").upper() not in sym_filter:
            continue
        if doc_filter and doc_name not in doc_filter:
            continue

        structure = json.loads(struct_raw or "[]")
        pages = json.loads(pages_raw or "[]")
        src_json = wiki_dir / "wiki" / "sources" / f"{doc_name}.json"
        if not pages and src_json.exists():
            pages = json.loads(src_json.read_text(encoding="utf-8"))

        subtype = detect_source_subtype(doc_name, filing_type or "annual_report", pages)
        old_leaves = len(iter_leaf_nodes(structure))
        new_structure = split_oversized_nodes(structure, pages, doc_type=subtype)
        new_leaves = len(iter_leaf_nodes(new_structure))

        flagged_pages = [
            (int(p.get("page", i + 1)), page_needs_visual_repair(str(p.get("content", "")), has_images=("![image]" in str(p.get("content", "")))))
            for i, p in enumerate(pages)
        ]
        flagged_pages = [(pno, rs) for pno, rs in flagged_pages if rs]

        single_pdf, part_ranges = _resolve_pdf_source(doc_name, file_path or "", pages, wiki_dir)
        pdf_desc = str(single_pdf.name) if single_pdf else (f"{len(part_ranges)} parts" if part_ranges else "NONE")

        log.info(
            f"=== {doc_name} ({symbol}, {subtype}, {len(pages)} pp) | leaves: {old_leaves} -> {new_leaves} "
            f"| flagged visual/glyph pages: {len(flagged_pages)} {[p for p,_ in flagged_pages[:10]]} | pdf={pdf_desc} ==="
        )
        if args.dry_run:
            continue

        # Base hash from original unmodified content so caches remain stable across reruns
        base_hash = orig_hash or stable_content_hash(pages, extra=doc_name)
        repaired_cnt = 0
        if not args.skip_vision and flagged_pages and api_key:
            if single_pdf is not None:
                repaired_cnt = repair_flagged_pages_vision(
                    doc_name,
                    pages,
                    pdf_path=single_pdf,
                    api_key=api_key,
                    model=args.model,
                    file_hash=base_hash,
                    cache_dir=vision_cache_dir,
                    max_pages=args.max_vision_pages,
                )
            elif part_ranges is not None:
                repaired_cnt = _repair_split_parts_vision(
                    doc_name,
                    pages,
                    part_ranges,
                    api_key=api_key,
                    model=args.model,
                    file_hash=base_hash,
                    cache_dir=vision_cache_dir,
                    max_pages=args.max_vision_pages,
                )

        # Now generate one-time batched leaf titles + factual summaries using repaired text!
        sum_cnt = 0
        if not args.skip_summaries and api_key:
            sum_cnt = summarize_leaves_with_gemini(
                doc_name,
                new_structure,
                pages,
                api_key=api_key,
                model=args.model,
                file_hash=base_hash,
                cache_dir=summary_cache_dir,
                batch_size=16,
            )

        new_hash = stable_content_hash(pages, extra=f"{doc_name}:{len(iter_leaf_nodes(new_structure))}:{sum_cnt}")
        struct_json = json.dumps(new_structure, ensure_ascii=False)
        pages_json = json.dumps(pages, ensure_ascii=False)

        if src_json.exists():
            src_json.write_text(pages_json, encoding="utf-8")

        with contextlib.closing(sqlite3.connect(str(db_path))) as conn:
            conn.execute(
                "UPDATE documents SET structure = ?, pages = ?, file_hash = ? WHERE doc_id = ?",
                (struct_json, pages_json, new_hash, doc_id),
            )
            _sync_doc_fts_nodes(
                conn,
                doc_name=doc_name,
                symbol=symbol or "",
                filing_type=filing_type or "annual_report",
                fiscal_year=int(fiscal_year or 0),
                quarter=quarter or "",
                structure=new_structure,
                pages=pages,
            )
            conn.commit()

        emb_ok = False
        if embed_index is not None:
            flat_all = _flatten_tree_nodes(new_structure, doc_name)
            leaves = [n for n in flat_all if n.get("is_leaf", True)]
            if len(leaves) > 80:
                emb_ok = embed_index.ensure_doc(doc_name, new_hash, leaves)

        log.info(
            f"    SAVED {doc_name}: leaves={new_leaves}, vision_repaired={repaired_cnt}, "
            f"summarized={sum_cnt}, embeddings={emb_ok}"
        )


if __name__ == "__main__":
    main()
