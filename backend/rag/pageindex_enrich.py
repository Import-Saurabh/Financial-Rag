"""
Production-grade PageIndex tree enrichment utilities (zero hardcoded topic/synonym dicts):

1. ``split_oversized_nodes``: enforces a fine page-span invariant on leaf nodes
   (<=3 pp for concalls/PPTs, <=4 pp for 500-700 pp annual reports) and trims
   overlapping slide-deck boundaries.
2. ``summarize_leaves_with_gemini``: one-time batched LLM topic title & dense
   factual summary generation per leaf node, cached permanently by ``file_hash``.
3. ``page_needs_visual_repair`` + ``repair_flagged_pages_vision``: generic
   page-quality gate (broken currency glyphs, scrambled chart/table slides,
   unreadable text) with one-time Gemini Vision transcription cached by ``file_hash``.
4. ``NodeEmbeddingIndex``: local offline ``all-MiniLM-L6-v2`` dense index for
   hybrid BM25 + dense RRF retrieval on large AR trees (>75 leaf nodes).
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import re
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

log = logging.getLogger(__name__)

SUMMARY_PROMPT_VERSION = "v1"
VISION_PROMPT_VERSION = "v1"
EMBED_MODEL_NAME = "sentence-transformers/all-MiniLM-L6-v2"

_IMAGE_MD_RE = re.compile(r"!\[[^\]]*\]\([^\)]*\)")
_BROKEN_RUPEE_J_RE = re.compile(
    r"(?<![A-Za-z])J\s*(?:\d{1,3}(?:,\d{2,3})+(?:\.\d+)?|\d{3,}(?:\.\d+)?)"
    r"|\(\s*J\s+in\s+(?:crore|crores|cr|lakh|lakhs|million|mn)\b",
    re.I,
)
_NUM_TOKEN_RE = re.compile(
    r"\b\d+(?:[.,]\d+)?\s*(?:%|k|K|x|X|cr|Cr|CR|mn|Mn|MN|bn|Bn|bps)(?![A-Za-z0-9])"
    r"|\b\d{1,3}(?:,\d{2,3})+\b"
)
_WHITESPACE_RE = re.compile(r"\s+")
_BOILERPLATE_SUBSTRS = (
    "agm",
    "annual general meeting",
    "e-voting",
    "evoting",
    "proxy form",
    "attendance slip",
    "book closure",
    "safe harbor",
    "disclaimer",
    "regulatory filing notice",
)


def strip_image_markdown(text: str) -> str:
    return _IMAGE_MD_RE.sub("", text or "")


def _is_trivial_boilerplate(title: str) -> bool:
    t = (title or "").lower()
    return any(tok in t for tok in _BOILERPLATE_SUBSTRS)


def detect_source_subtype(
    doc_name: str,
    filing_type: str,
    pages: Sequence[Dict[str, Any]],
) -> str:
    """Classify a filing into annual_report / investor_ppt / transcript without altering filing_type."""
    if filing_type != "concall":
        return "annual_report"
    name_low = (doc_name or "").lower()
    if any(k in name_low for k in ("_ppt", "presentation", "investor_deck", "deck")):
        return "investor_ppt"
    if "transcript" in name_low:
        return "transcript"
    # Geometry fallback: short avg char count per page usually indicates slides
    sample = pages[: min(12, len(pages))]
    if sample:
        avg_chars = sum(len(strip_image_markdown(str(p.get("content", "")))) for p in sample) / len(sample)
        if avg_chars < 1100:
            return "investor_ppt"
    return "transcript"


def _pages_map(pages: Sequence[Dict[str, Any]]) -> Dict[int, str]:
    return {
        int(p.get("page", idx)): str(p.get("content", "") or "")
        for idx, p in enumerate(pages, 1)
    }


def _extractive_preview(pages_by_num: Dict[int, str], start_p: int, end_p: int, limit: int = 240) -> str:
    parts: List[str] = []
    for pno in range(start_p, end_p + 1):
        cleaned = _WHITESPACE_RE.sub(" ", strip_image_markdown(pages_by_num.get(pno, ""))).strip()
        if cleaned:
            parts.append(cleaned)
        if sum(len(x) for x in parts) >= limit * 2:
            break
    joined = " ".join(parts).strip()
    return joined[:limit]


def trim_slide_sibling_overlaps(nodes: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Trim inclusive end_index=next_start page overlaps on slide-deck sibling lists."""
    if len(nodes) < 4:
        return [dict(n) for n in nodes]
    adj_pairs = 0
    slide_overlaps = 0
    for i in range(len(nodes) - 1):
        s1 = int(nodes[i].get("start_index") or 1)
        e1 = int(nodes[i].get("end_index") or s1)
        s2 = int(nodes[i + 1].get("start_index") or 1)
        adj_pairs += 1
        if e1 == s2 and s2 > s1 and (e1 - s1) == 1:
            slide_overlaps += 1
    should_trim = adj_pairs > 0 and (slide_overlaps / adj_pairs) >= 0.6

    out: List[Dict[str, Any]] = []
    for i, raw in enumerate(nodes):
        node = dict(raw)
        s1 = int(node.get("start_index") or 1)
        e1 = max(s1, int(node.get("end_index") or s1))
        if should_trim and i + 1 < len(nodes):
            nxt_s = int(nodes[i + 1].get("start_index") or 1)
            if e1 == nxt_s and nxt_s > s1:
                e1 = nxt_s - 1
        node["start_index"] = s1
        node["end_index"] = max(s1, e1)
        out.append(node)
    return out


def split_oversized_nodes(
    structure: Sequence[Dict[str, Any]],
    pages: Sequence[Dict[str, Any]],
    *,
    doc_type: str = "annual_report",
    max_leaf_pages: Optional[int] = None,
    target_window: Optional[int] = None,
) -> List[Dict[str, Any]]:
    """Recursively split oversized leaf nodes into fine contiguous child windows.

    Ensures speaker blocks (e.g. ``Q&A session [9-18]``) and broad annual report
    buckets (e.g. ``Financial Overview [56-75]``) become fine, directly routable
    leaf nodes while keeping the parent hierarchy intact.
    """
    if not structure:
        return []
    is_compact = doc_type in ("concall", "investor_ppt", "transcript")
    cap = max_leaf_pages if max_leaf_pages is not None else (3 if is_compact else 4)
    win = target_window if target_window is not None else (2 if is_compact else 3)
    win = max(1, win)
    pages_by_num = _pages_map(pages)

    def _recurse(siblings: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
        trimmed = trim_slide_sibling_overlaps(siblings)
        result: List[Dict[str, Any]] = []
        for node in trimmed:
            node = dict(node)
            children = node.get("nodes") or []
            s_idx = int(node.get("start_index") or 1)
            e_idx = max(s_idx, int(node.get("end_index") or s_idx))
            node["start_index"] = s_idx
            node["end_index"] = e_idx
            span = e_idx - s_idx + 1
            nid = str(node.get("node_id") or f"{len(result):04d}")
            title = str(node.get("title") or "").strip()

            if children:
                node["nodes"] = _recurse(children)
            elif span > cap and not _is_trivial_boilerplate(title):
                new_children: List[Dict[str, Any]] = []
                # Prefer clean non-overlapping windows inside this oversized leaf
                sub_idx = 0
                cur = s_idx
                while cur <= e_idx:
                    sub_e = min(e_idx, cur + win - 1)
                    # Avoid trailing 1-page orphan unless total span makes sense
                    if (e_idx - sub_e) == 1 and (sub_e - cur + 1) < cap:
                        sub_e = e_idx
                    new_children.append({
                        "node_id": f"{nid}.p{sub_idx:02d}",
                        "title": f"{title} (pp. {cur}-{sub_e})",
                        "start_index": cur,
                        "end_index": sub_e,
                        "summary": _extractive_preview(pages_by_num, cur, sub_e),
                        "nodes": [],
                    })
                    sub_idx += 1
                    cur = sub_e + 1
                node["nodes"] = new_children
            else:
                node["nodes"] = []
            result.append(node)
        return result

    return _recurse(structure)


def iter_leaf_nodes(
    structure: Sequence[Dict[str, Any]],
    parent_path: str = "",
) -> List[Tuple[Dict[str, Any], str]]:
    """Return ``(node_dict_ref, breadcrumb)`` for every leaf node in ``structure``."""
    out: List[Tuple[Dict[str, Any], str]] = []
    for node in structure:
        title = str(node.get("title") or "").strip()
        crumb = f"{parent_path} > {title}" if parent_path else title
        children = node.get("nodes") or []
        if children:
            out.extend(iter_leaf_nodes(children, crumb))
        else:
            out.append((node, crumb))
    return out


def _gemini_generate_content(
    parts: List[Dict[str, Any]],
    *,
    api_key: str,
    model: str = "gemini-3.1-flash-lite",
    system_instruction: Optional[str] = None,
    json_mode: bool = False,
    max_output_tokens: int = 2048,
    timeout: float = 45.0,
) -> str:
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={api_key}"
    gen_cfg: Dict[str, Any] = {
        "temperature": 0.0,
        "maxOutputTokens": max_output_tokens,
    }
    if json_mode:
        gen_cfg["responseMimeType"] = "application/json"
    body: Dict[str, Any] = {
        "contents": [{"role": "user", "parts": parts}],
        "generationConfig": gen_cfg,
    }
    if system_instruction:
        body["systemInstruction"] = {"parts": [{"text": system_instruction}]}

    req = urllib.request.Request(
        url,
        data=json.dumps(body).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    for attempt in range(4):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            cands = data.get("candidates") or []
            if not cands:
                return ""
            cparts = (cands[0].get("content") or {}).get("parts") or []
            return "".join(str(p.get("text", "")) for p in cparts).strip()
        except urllib.error.HTTPError as exc:
            err_body = ""
            try:
                err_body = exc.read().decode("utf-8", errors="ignore")[:300]
            except Exception:
                pass
            if exc.code in (429, 500, 502, 503, 504) and attempt < 3:
                wait = 3.0 * (attempt + 1)
                log.warning(f"[enrich] Gemini HTTP {exc.code} on {model}; retrying in {wait:.1f}s ({err_body[:80]})")
                time.sleep(wait)
                continue
            raise RuntimeError(f"Gemini HTTP {exc.code}: {err_body}") from exc
    return ""


def _extract_json_payload(raw: str) -> Any:
    cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", (raw or "").strip(), flags=re.I | re.S).strip()
    try:
        return json.loads(cleaned)
    except json.JSONDecodeError:
        dec = json.JSONDecoder()
        for m in re.finditer(r"[\{\[]", cleaned):
            try:
                obj, _ = dec.raw_decode(cleaned[m.start():])
                return obj
            except json.JSONDecodeError:
                continue
        raise


def summarize_leaves_with_gemini(
    doc_name: str,
    structure: List[Dict[str, Any]],
    pages: Sequence[Dict[str, Any]],
    *,
    api_key: Optional[str] = None,
    model: str = "gemini-3.1-flash-lite",
    file_hash: str = "",
    cache_dir: Optional[Path] = None,
    batch_size: int = 16,
    max_leaf_chars: int = 1800,
) -> int:
    """Populate concise topic titles & factual metric-rich summaries on leaf nodes.

    Results are cached on disk keyed by ``(doc_name, file_hash, SUMMARY_PROMPT_VERSION)``
    so re-indexing is free and query time costs $0. Returns count of leaves enriched.
    """
    key = api_key or os.getenv("GEMINI_API_KEY", "").strip()
    leaves = iter_leaf_nodes(structure)
    if not leaves:
        return 0

    cache_path: Optional[Path] = None
    cached_map: Dict[str, Dict[str, str]] = {}
    if cache_dir is not None:
        cache_dir.mkdir(parents=True, exist_ok=True)
        cache_path = cache_dir / f"{doc_name}.json"
        if cache_path.exists():
            try:
                blob = json.loads(cache_path.read_text(encoding="utf-8"))
                if (
                    blob.get("prompt_version") == SUMMARY_PROMPT_VERSION
                    and blob.get("file_hash") == file_hash
                    and isinstance(blob.get("items"), dict)
                ):
                    cached_map = blob["items"]
            except Exception:
                cached_map = {}

    pages_by_num = _pages_map(pages)
    pending: List[Tuple[Dict[str, Any], str, str]] = []
    applied = 0

    for node, crumb in leaves:
        nid = str(node.get("node_id") or "")
        if nid in cached_map and cached_map[nid].get("summary"):
            entry = cached_map[nid]
            if entry.get("title"):
                node["title"] = entry["title"]
            node["summary"] = entry["summary"]
            applied += 1
            continue
        if _is_trivial_boilerplate(crumb):
            continue
        s_idx = int(node.get("start_index") or 1)
        e_idx = max(s_idx, int(node.get("end_index") or s_idx))
        texts: List[str] = []
        per_p = max(250, max_leaf_chars // max(1, e_idx - s_idx + 1))
        for pno in range(s_idx, e_idx + 1):
            clean = _WHITESPACE_RE.sub(" ", strip_image_markdown(pages_by_num.get(pno, ""))).strip()
            if clean:
                texts.append(f"[p{pno}] {clean[:per_p]}")
        excerpt = " ".join(texts)[:max_leaf_chars]
        if len(excerpt) < 40:
            continue
        pending.append((node, crumb, excerpt))

    if pending and key:
        sys_inst = (
            "You index financial filings (Annual Reports, Investor PPTs, Earnings Transcripts) "
            "into a searchable Table of Contents tree. Return strict JSON only."
        )
        for start in range(0, len(pending), batch_size):
            batch = pending[start : start + batch_size]
            blocks: List[str] = []
            for node, crumb, excerpt in batch:
                nid = str(node.get("node_id") or "")
                blocks.append(
                    f"NODE_ID: {nid} | PAGES: {node.get('start_index')}-{node.get('end_index')} "
                    f"| CURRENT: {crumb}\nTEXT: {excerpt}"
                )
            prompt = (
                "For each leaf node below, write:\n"
                "- title: concise 3-8 word topic label reflecting what is ACTUALLY discussed "
                "(e.g., 'Auto & EV Capacity Ramp, Exports' rather than a speaker name or 'pp. 56-75')\n"
                "- summary: dense 1-2 sentence factual summary (max 240 chars) naming the key "
                "metrics, exact figures, segments, products, programs, risks, guidance, or entities on those pages.\n\n"
                + "\n\n".join(blocks)
                + '\n\nReturn strict JSON: {"items": [{"node_id": "...", "title": "...", "summary": "..."}]}'
            )
            try:
                raw = _gemini_generate_content(
                    [{"text": prompt}],
                    api_key=key,
                    model=model,
                    system_instruction=sys_inst,
                    json_mode=True,
                    max_output_tokens=min(4096, 260 * len(batch)),
                    timeout=60.0,
                )
                parsed = _extract_json_payload(raw)
                items = parsed.get("items") if isinstance(parsed, dict) else parsed
                by_id = {
                    str(it.get("node_id")): it
                    for it in (items or [])
                    if isinstance(it, dict) and it.get("node_id")
                }
                for node, _, _ in batch:
                    nid = str(node.get("node_id") or "")
                    it = by_id.get(nid)
                    if not it:
                        continue
                    new_title = _WHITESPACE_RE.sub(" ", str(it.get("title") or "")).strip()[:90]
                    new_sum = _WHITESPACE_RE.sub(" ", str(it.get("summary") or "")).strip()[:320]
                    if new_title:
                        node["title"] = new_title
                    if new_sum:
                        node["summary"] = new_sum
                        cached_map[nid] = {"title": new_title, "summary": new_sum}
                        applied += 1
            except Exception as exc:
                log.warning(f"[enrich] Leaf summary batch failed for {doc_name}[{start}:{start+len(batch)}]: {exc}")
            if start + batch_size < len(pending):
                time.sleep(0.5)

        if cache_path is not None:
            cache_path.write_text(
                json.dumps(
                    {
                        "doc_name": doc_name,
                        "file_hash": file_hash,
                        "prompt_version": SUMMARY_PROMPT_VERSION,
                        "model": model,
                        "items": cached_map,
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )
    return applied


def page_needs_visual_repair(
    raw_text: str,
    *,
    has_images: bool = False,
) -> List[str]:
    """Generic quality gate flagging pages whose text likely lost layout, charts, or glyphs."""
    reasons: List[str] = []
    text = strip_image_markdown(raw_text or "")
    stripped = text.strip()
    if not stripped:
        return ["empty_text"] if has_images else []

    # Gate A: broken Rupee/currency glyph ('J 6,277 Cr.', '(J in Crore)')
    j_hits = _BROKEN_RUPEE_J_RE.findall(text)
    if len(j_hits) >= 2 or any("in " in h.lower() for h in j_hits):
        reasons.append("broken_currency_glyph")

    # Gate A2: unreadable/replacement chars or private-use font glyphs
    pua_chars = sum(1 for ch in stripped if 0xE000 <= ord(ch) <= 0xF8FF)
    bad_chars = stripped.count("\ufffd") + sum(1 for ch in stripped if ord(ch) < 9)
    if bad_chars >= 2 or (bad_chars / max(1, len(stripped))) > 0.015 or pua_chars >= 2:
        reasons.append("bad_char_ratio")

    # Gate B: chart/visual slide or scrambled numeric layout
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    num_hits = len(_NUM_TOKEN_RE.findall(text))
    if lines and num_hits >= 4:
        short_lines = sum(1 for ln in lines if len(ln) <= 28)
        avg_len = sum(len(ln) for ln in lines) / len(lines)
        has_img_marker = has_images or ("![image]" in (raw_text or ""))
        if has_img_marker and (short_lines / len(lines) >= 0.55 or avg_len <= 32 or len(stripped) <= 950):
            reasons.append("visual_chart_or_table")
        elif short_lines / len(lines) >= 0.72 and avg_len <= 24 and num_hits >= 6:
            reasons.append("scrambled_chart_layout")

    return reasons


def repair_broken_rupee_glyphs(text: str) -> str:
    """Repair PDF font-encoding corruption where the Indian Rupee glyph decodes as 'J'.

    Applied ONLY on pages that pass ``broken_currency_glyph`` in
    ``page_needs_visual_repair()`` so clean text is never altered.
    """
    if not text or "broken_currency_glyph" not in page_needs_visual_repair(text):
        return text
    fixed = re.sub(
        r"\(\s*J\s+(in\s+(?:crore|crores|cr|lakh|lakhs|million|mn)\b)",
        r"(₹ \1",
        text,
        flags=re.I,
    )
    fixed = re.sub(
        r"(?<![A-Za-z])J\s*(\d{1,3}(?:,\d{2,3})+(?:\.\d+)?|\d{3,}(?:\.\d+)?)",
        r"₹ \1",
        fixed,
    )
    return fixed


def repair_flagged_pages_vision(
    doc_name: str,
    pages: List[Dict[str, Any]],
    *,
    pdf_path: Optional[Path] = None,
    api_key: Optional[str] = None,
    model: str = "gemini-3.1-flash-lite",
    file_hash: str = "",
    cache_dir: Optional[Path] = None,
    max_pages: int = 12,
    dpi: int = 150,
    priority_pages: Optional[Sequence[int]] = None,
) -> int:
    """Run one-time Gemini Vision transcription on flagged pages to restore tables/charts/glyphs.

    Cached permanently by ``(doc_name, file_hash, VISION_PROMPT_VERSION)`` so query time is $0.
    Appends a structured ``[VERIFIED VISUAL TRANSCRIPTION]`` block (or replaces garbled
    broken-glyph text) while preserving original content metadata.
    """
    key = api_key or os.getenv("GEMINI_API_KEY", "").strip()
    cache_path: Optional[Path] = None
    cached_pages: Dict[str, str] = {}
    if cache_dir is not None:
        cache_dir.mkdir(parents=True, exist_ok=True)
        cache_path = cache_dir / f"{doc_name}.json"
        if cache_path.exists():
            try:
                blob = json.loads(cache_path.read_text(encoding="utf-8"))
                if (
                    blob.get("prompt_version") == VISION_PROMPT_VERSION
                    and blob.get("file_hash") == file_hash
                    and isinstance(blob.get("pages"), dict)
                ):
                    cached_pages = blob["pages"]
            except Exception:
                cached_pages = {}

    # First apply any cached repairs immediately
    applied = 0
    flagged: List[Tuple[int, Dict[str, Any], List[str]]] = []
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

    if not flagged or not key or pdf_path is None or not Path(pdf_path).exists():
        return applied

    # Prioritize pages with multiple defects (glyph + chart) or higher numeric density
    prio_set: Set[int] = set(priority_pages or ())
    def _rank_flagged(item: Tuple[int, Dict[str, Any], List[str]]) -> Tuple[int, int, int]:
        pno, p_obj, reasons = item
        raw = str(p_obj.get("content", "") or "")
        is_prio = 1 if pno in prio_set else 0
        return (is_prio, len(reasons), len(_NUM_TOKEN_RE.findall(raw)))

    flagged.sort(key=_rank_flagged, reverse=True)
    to_repair = flagged[:max_pages]

    import pymupdf

    updated_cache = False
    with pymupdf.open(str(pdf_path)) as pdf_doc:
        for pno, p_obj, reasons in to_repair:
            idx0 = pno - 1
            if idx0 < 0 or idx0 >= len(pdf_doc):
                continue
            try:
                pix = pdf_doc[idx0].get_pixmap(dpi=dpi)
                png_b64 = base64.b64encode(pix.tobytes("png")).decode("ascii")
                prompt = (
                    "Transcribe all financial figures, tables, charts, and labels visible on this page "
                    "accurately into clean Markdown.\n"
                    "Rules:\n"
                    "1. For TABLES: preserve exact row labels AND exact column headers/periods "
                    "(e.g. explicitly label 'Q2 F27' vs 'Q2 F26' — never mix columns).\n"
                    "2. For BAR/LINE CHARTS: write explicit bullet pairs mapping each axis label/period "
                    "to its exact value (e.g. '- F26 exit: 64.5k', '- F27 exit: 82k').\n"
                    "3. Restore true currency symbols (₹, $, %, Cr, Mn) exactly as visually printed.\n"
                    "4. Copy numbers verbatim — do NOT compute, round, or invent values.\n"
                    "5. Be concise; skip decorative logos/footers."
                )
                md = _gemini_generate_content(
                    [
                        {"text": prompt},
                        {"inlineData": {"mimeType": "image/png", "data": png_b64}},
                    ],
                    api_key=key,
                    model=model,
                    max_output_tokens=1800,
                    timeout=60.0,
                )
                if md and len(md) >= 30:
                    clean_raw = strip_image_markdown(str(p_obj.get("content", "") or "")).strip()
                    p_obj["content"] = f"{clean_raw}\n\n[VERIFIED VISUAL TRANSCRIPTION]\n{md}"
                    cached_pages[str(pno)] = md
                    updated_cache = True
                    applied += 1
                    log.info(f"[enrich] Vision repaired {doc_name} p.{pno} ({reasons}) -> {len(md)} chars")
            except Exception as exc:
                log.warning(f"[enrich] Vision repair failed for {doc_name} p.{pno}: {exc}")
            time.sleep(0.4)

    if updated_cache and cache_path is not None:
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


class NodeEmbeddingIndex:
    """Offline local dense index (``all-MiniLM-L6-v2``) for hybrid RRF on large AR trees."""

    _model_lock = threading.Lock()
    _shared_model: Any = None
    _load_failed: bool = False

    def __init__(self, index_dir: Path) -> None:
        self.index_dir = Path(index_dir)
        self.npz_path = self.index_dir / "node_embeddings.npz"
        self.meta_path = self.index_dir / "node_embeddings_meta.json"
        self._lock = threading.Lock()
        self._loaded = False
        self._vecs: Dict[str, Any] = {}  # doc_name -> (node_ids, np.ndarray[N, D])
        self._hashes: Dict[str, str] = {}

    @classmethod
    def _get_model(cls) -> Any:
        if cls._load_failed:
            return None
        with cls._model_lock:
            if cls._shared_model is not None:
                return cls._shared_model
            try:
                from sentence_transformers import SentenceTransformer

                cls._shared_model = SentenceTransformer(EMBED_MODEL_NAME, local_files_only=True)
                return cls._shared_model
            except Exception as exc:
                log.warning(f"[enrich] Local embedding model unavailable ({exc}); dense track disabled")
                cls._load_failed = True
                return None

    def _load(self) -> None:
        if self._loaded:
            return
        with self._lock:
            if self._loaded:
                return
            self._loaded = True
            if not self.npz_path.exists() or not self.meta_path.exists():
                return
            try:
                import numpy as np

                meta = json.loads(self.meta_path.read_text(encoding="utf-8"))
                self._hashes = meta.get("hashes") or {}
                node_ids_map = meta.get("node_ids") or {}
                data = np.load(str(self.npz_path))
                for k in data.files:
                    nids = node_ids_map.get(k) or []
                    arr = data[k]
                    if len(nids) == len(arr) and len(nids) > 0:
                        self._vecs[k] = (nids, arr.astype(np.float32))
            except Exception as exc:
                log.warning(f"[enrich] Failed loading node_embeddings cache: {exc}")

    def _save(self) -> None:
        import numpy as np

        self.index_dir.mkdir(parents=True, exist_ok=True)
        arrays = {k: v[1] for k, v in self._vecs.items()}
        node_ids_map = {k: v[0] for k, v in self._vecs.items()}
        np.savez_compressed(str(self.npz_path), **arrays)
        self.meta_path.write_text(
            json.dumps({"model": EMBED_MODEL_NAME, "hashes": self._hashes, "node_ids": node_ids_map}),
            encoding="utf-8",
        )

    def ensure_doc(self, doc_name: str, file_hash: str, leaf_nodes: Sequence[Dict[str, Any]]) -> bool:
        """Compute and persist normalized embeddings for ``doc_name`` if missing or stale."""
        if not leaf_nodes:
            return False
        self._load()
        if self._hashes.get(doc_name) == file_hash and doc_name in self._vecs:
            if len(self._vecs[doc_name][0]) == len(leaf_nodes):
                return True
        model = self._get_model()
        if model is None:
            return False
        texts = [
            f"{n.get('breadcrumb', n.get('title', ''))}. {n.get('summary', '')}".strip()[:600]
            for n in leaf_nodes
        ]
        vecs = model.encode(texts, normalize_embeddings=True, show_progress_bar=False, batch_size=64)
        import numpy as np

        with self._lock:
            self._vecs[doc_name] = ([str(n["node_id"]) for n in leaf_nodes], np.asarray(vecs, dtype=np.float32))
            self._hashes[doc_name] = file_hash
            self._save()
        return True

    def search_doc(
        self,
        query: str,
        doc_name: str,
        top_k: int = 24,
    ) -> List[Tuple[str, float]]:
        """Return top-k ``(node_id, cosine_sim)`` for ``doc_name``."""
        self._load()
        entry = self._vecs.get(doc_name)
        if not entry or not query.strip():
            return []
        model = self._get_model()
        if model is None:
            return []
        import numpy as np

        q_vec = np.asarray(model.encode([query], normalize_embeddings=True, show_progress_bar=False)[0], dtype=np.float32)
        nids, mat = entry
        sims = mat @ q_vec
        order = np.argsort(-sims)[:top_k]
        return [(nids[int(i)], float(sims[int(i)])) for i in order]


def stable_content_hash(pages: Sequence[Dict[str, Any]], extra: str = "") -> str:
    h = hashlib.sha256()
    h.update(extra.encode("utf-8"))
    for p in pages:
        h.update(str(p.get("page", "")).encode("utf-8"))
        h.update(str(p.get("content", "")).encode("utf-8"))
    return h.hexdigest()[:20]
