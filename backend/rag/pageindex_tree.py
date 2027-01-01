"""
Vectorless PageIndex Tree-Reasoning Builder & Retriever over ``pageindex.db``.

Builds hierarchical TOC trees (at $0 LLM cost using PDF bookmarks, printed
TOC titles, and page section headers) and performs 3-stage Tree-Reasoning
Retrieval at query time:
  0. Deterministic metadata & period routing (symbol, filing_type, FY, quarter).
  1. SQLite FTS5 BM25 node pre-filtering (with heuristic fallback).
  2. Conditional LLM tree reasoning over pruned candidates, drilling down into
     ONLY the winning nodes' ``start_index..end_index`` pages.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import math
import os
import re
import sqlite3
import threading
import time
import uuid
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, FrozenSet, List, Optional, Sequence, Set, Tuple

log = logging.getLogger(__name__)

_TOKEN_RE = re.compile(r"[a-z0-9]+")
_YEAR_RE = re.compile(r"(?i)(?:fy\s*(?:20)?(\d{2})|(?<![0-9])(20\d{2})(?![0-9]))")
_QUARTER_RE = re.compile(r"(?i)(?<![a-z0-9])Q([1-4])(?:\s*FY\s*(?:20)?\d{2})?(?![a-z0-9])")
_HISTORICAL_RE = re.compile(
    r"(?i)\b(historical|history|trend|over the years|multi[\s\-]?year|past \d+ years|last \d+ years|\d+[\s\-]?year)\b"
)
_SYMBOL_TAG_RE = re.compile(r"\[SYMBOL:\s*([A-Za-z0-9_-]+)\]")
_YAML_SYMBOL_RE = re.compile(r'(?mi)^symbol:\s*["\']?([A-Za-z0-9_&-]+)["\']?\s*$')
_PREFIX_SYM_RE = re.compile(r"^(?=[A-Z0-9&\-]*[A-Z])([A-Z0-9&\-]{2,15})_")
CHUNK_TEXT_LIMIT = 4000

_BOILERPLATE_TITLE_TOKENS = (
    "agm",
    "annual general meeting",
    "e-voting",
    "evoting",
    "proxy form",
    "attendance slip",
    "book closure",
    "regulatory filing notice",
    "safe harbor",
    "disclaimer",
)
_BOILERPLATE_QUERY_TOKENS = {
    "agm", "notice", "evoting", "voting", "proxy", "record", "closure", "auditor", "audit", "dividend",
}
_OVERVIEW_QUERY_TOKENS = frozenset({
    "highlight", "highlights", "summary", "summarize", "summarise", "overview",
    "takeaway", "takeaways", "key", "commentary", "commentry", "managment", "management",
})
_LOW_VALUE_TITLE_TOKENS = (
    "disclosure under regulation",
    "transcript of the",
    "website:",
    "moderator",
    "note: this transcript",
    "closing comments",
    "management participants",
)

# In-memory cache of flattened tree nodes keyed by (db_path, doc_name, file_hash)
_TREE_CACHE: Dict[Tuple[str, str, str], List[Dict[str, Any]]] = {}
_TREE_CACHE_LOCK = threading.Lock()


@dataclass
class RetrievedChunk:
    """Qualitative page/section excerpt returned by PageIndex tree reasoning."""

    text: str
    section: str = "Unknown"
    symbol: str = "Unknown"
    year: int = 0
    doc_type: str = "Unknown"
    page_start: int = 0
    section_type: str = "Unknown"
    importance_score: float = 0.0
    chunk_id: str = ""
    heading: str = ""
    doc_id: str = ""
    total_pages: int = 0

    @property
    def score(self) -> float:
        return self.importance_score

    @property
    def metadata(self) -> Dict[str, Any]:
        return {
            "doc_type": self.doc_type,
            "symbol": self.symbol,
            "year": self.year,
            "section": self.section,
            "page_start": self.page_start,
        }


def _resolve_wiki_dir(wiki_dir: str = "backend/data/openkb_wiki") -> Path:
    candidate = Path(wiki_dir)
    if (
        wiki_dir == "backend/data/openkb_wiki"
        and not (candidate / "wiki").exists()
        and not (candidate / ".openkb").exists()
    ):
        pkg_fallback = Path(__file__).resolve().parent.parent / "data" / "openkb_wiki"
        if (pkg_fallback / "wiki").exists() or (pkg_fallback / ".openkb").exists():
            candidate = pkg_fallback
    return candidate.absolute()


def _tokenize_words(text: str) -> List[str]:
    return _TOKEN_RE.findall((text or "").lower())


def _extract_orig_tokens(query: str, stopwords: FrozenSet[str] = frozenset()) -> List[str]:
    """Return deduplicated normalized query tokens (stemming is handled natively by FTS5 porter)."""
    raw = query or ""
    extra: List[str] = []
    if re.search(r"(?i)\bo\s*&\s*m\b", raw):
        extra.extend(["operation", "maintenance"])
    if re.search(r"(?i)\br\s*&\s*d\b", raw):
        extra.extend(["research", "development"])
    base = [
        t for t in _tokenize_words(re.sub(r"[_/]+", " ", raw))
        if len(t) > 1 and t not in stopwords
    ]
    return list(dict.fromkeys(base + extra))


def _expand_query_tokens(query: str, stopwords: FrozenSet[str] = frozenset()) -> List[str]:
    """Return normalized unique query tokens without hardcoded synonym dictionaries.

    Morphological matching (e.g. plural/tense variants) is performed natively by
    SQLite FTS5's ``porter unicode61`` tokenizer rather than static word maps.
    """
    return _extract_orig_tokens(query, stopwords=stopwords)


def _parse_year(text: str, filename: str) -> int:
    for src in (text, filename):
        m = _YEAR_RE.search(src or "")
        if m:
            raw = m.group(1) or m.group(2)
            val = int(raw)
            return (2000 + val) if val < 100 else val
    return 0


def _parse_quarter(text: str, filename: str, filing_type: str = "") -> str:
    for src in (filename, text):
        m = _QUARTER_RE.search(src or "")
        if m:
            return f"Q{m.group(1)}"
    return "FY" if filing_type == "annual_report" else ""


def _extract_query_period_filters(
    query: str, explicit_year: Optional[int] = None, explicit_quarter: Optional[str] = None
) -> Tuple[List[int], List[str], bool]:
    """Extract target fiscal years, quarters, and historical intent from query + args.

    Explicit ``FY26`` / ``FY2026`` maps to ``[2026]``. Bare calendar years like
    ``2026`` span two Indian fiscal years (Apr–Mar), mapping to ``[2026, 2027]``
    so late-2026 filings stored under ``FY2027`` are not dropped at Stage 0.
    """
    years: List[int] = []
    if explicit_year:
        yr_val = int(explicit_year)
        years.append((2000 + yr_val) if yr_val < 100 else yr_val)
    for m in _YEAR_RE.finditer(query or ""):
        fy_part = m.group(1)
        cal_part = m.group(2)
        if fy_part:
            val = int(fy_part)
            fy = (2000 + val) if val < 100 else val
            if fy not in years:
                years.append(fy)
        elif cal_part:
            cal_yr = int(cal_part)
            for fy in (cal_yr, cal_yr + 1):
                if fy not in years:
                    years.append(fy)

    quarters: List[str] = []
    if explicit_quarter:
        q_norm = explicit_quarter.strip().upper()
        if q_norm in {"Q1", "Q2", "Q3", "Q4"}:
            quarters.append(q_norm)
    for m in _QUARTER_RE.finditer(query or ""):
        q_str = f"Q{m.group(1)}"
        if q_str not in quarters:
            quarters.append(q_str)

    is_historical = bool(_HISTORICAL_RE.search(query or "")) or len(years) > 1
    return years, quarters, is_historical


def _is_boilerplate_node(title: str, breadcrumb: str = "") -> bool:
    low = f"{title} {breadcrumb}".lower()
    if any(tok in low for tok in _BOILERPLATE_TITLE_TOKENS):
        return True
    return low.strip() == "notice" or low.endswith("> notice")


_IMAGE_MD_RE = re.compile(r"!\[[^\]]*\]\([^\)]*\)")
_MULTI_NL_RE = re.compile(r"\n{3,}")
_NUMERIC_QUERY_RE = re.compile(
    r"(?i)\b(?:order\s*book|backlog|revenue|sales|ebitda|ebit|pat|profit|margin|roe|roce|eps|"
    r"debt|capex|sum|total|rank|employees?|headcount|footprint|sq\.?\s*ft|guidance|targets?|"
    r"ratios?|growth|net\s*worth|funnel|how\s+much|amount|size|value)\b"
)
_CURRENCY_NUM_RE = re.compile(
    r"(?i)(?:₹|rs\.?|inr|\$)\s*\d|\b\d[\d,]*(?:\.\d+)?\s*(?:crores?|cr\.?|millions?|mn|lakhs?|billions?|bn|sq\.?\s*ft|%|x)\b"
)
_QA_FOLLOWUP_RE = re.compile(
    r"(?i)(?:\?|\b(?:could\s+you|can\s+you|please\s+share|outline|what\s+is\s+the|what\s+are\s+the|give\s+some\s+guidance)\b)"
)


def _strip_image_markdown(text: str) -> str:
    """Remove bulky local/inline markdown image links so text budgets hold real content."""
    if not text or "![" not in text:
        return text or ""
    cleaned = _IMAGE_MD_RE.sub("", text)
    cleaned = _MULTI_NL_RE.sub("\n\n", cleaned)
    return cleaned.strip()


def _is_low_value_page(pno: int, clean_text: str) -> bool:
    """Detect cover/transmittal-letter pages that should not displace substantive pages."""
    t = (clean_text or "").strip()
    if len(t) < 120:
        return True
    low = t[:400].lower()
    if pno <= 2 and (
        "subject: transcript of" in low
        or "disclosure under regulation 30" in low
        or "intimating the transcript" in low
    ):
        return True
    return False


def _bm25_light_stem(token: str) -> str:
    """Minimal suffix normalization for in-memory page BM25 (mirrors FTS5 porter)."""
    if len(token) > 4 and token.endswith("ies"):
        return token[:-3] + "y"
    if len(token) > 4 and token.endswith(("es",)) and token[:-2].endswith(("s", "x", "z", "ch", "sh")):
        return token[:-2]
    if len(token) > 3 and token.endswith("s") and not token.endswith("ss"):
        return token[:-1]
    return token


def _bm25_rank_pages(
    span_pages: Sequence[Tuple[int, str]],
    q_tokens: Sequence[str],
    k1: float = 1.5,
    b: float = 0.75,
    orig_tokens: Optional[Set[str]] = None,
    prefer_numeric: bool = False,
    doc_df: Optional[Dict[str, int]] = None,
    doc_page_count: int = 0,
) -> List[Tuple[int, str]]:
    """Rank pages inside a wide node using BM25 (weighting original terms and whole-doc IDF)."""
    if len(span_pages) <= 1 or not q_tokens:
        return list(span_pages)

    q_terms = list(dict.fromkeys(_bm25_light_stem(t) for t in q_tokens))
    orig_stemmed = {_bm25_light_stem(t) for t in orig_tokens} if orig_tokens is not None else None
    tokenized = [
        (
            _pno,
            _txt,
            _strip_image_markdown(_txt),
            [_bm25_light_stem(t) for t in _tokenize_words(_strip_image_markdown(_txt))],
        )
        for _pno, _txt in span_pages
    ]
    n_docs = len(tokenized)
    avgdl = sum(len(toks) for _, _, _, toks in tokenized) / max(1, n_docs)

    use_doc_idf = bool(doc_df) and doc_page_count > n_docs
    df: Counter[str] = Counter()
    if not use_doc_idf:
        for _, _, _, toks in tokenized:
            tok_set = set(toks)
            for qt in q_terms:
                if qt in tok_set:
                    df[qt] += 1

    # When whole-doc IDF is available, skip ubiquitous header/footer terms (>70% of pages)
    # whenever at least one rarer topical query term exists.
    active_terms = q_terms
    if use_doc_idf and doc_df is not None:
        rare = [qt for qt in q_terms if (doc_df.get(qt, 0) / max(1, doc_page_count)) <= 0.70]
        if rare:
            active_terms = rare

    scored: List[Tuple[float, int, str]] = []
    for pno, raw_txt, clean_txt, toks in tokenized:
        dl = len(toks)
        tf = Counter(toks)
        score = 0.0
        for qt in active_terms:
            f = tf.get(qt, 0)
            if f == 0:
                continue
            w = 1.0 if (orig_stemmed is None or qt in orig_stemmed) else 0.35
            if use_doc_idf and doc_df is not None:
                gdf = doc_df.get(qt, 0)
                idf = math.log(1.0 + (doc_page_count - gdf + 0.5) / (gdf + 0.5))
            else:
                idf = math.log(1.0 + (n_docs - df[qt] + 0.5) / (df[qt] + 0.5))
            denom = f + k1 * (1.0 - b + b * (dl / max(1.0, avgdl)))
            score += w * idf * ((f * (k1 + 1.0)) / max(1e-9, denom))
        if prefer_numeric:
            num_hits = len(_CURRENCY_NUM_RE.findall(clean_txt))
            if num_hits > 0 and score > 0:
                score += min(0.65, 0.22 * math.log1p(num_hits))
            elif num_hits == 0 and clean_txt.rstrip().endswith("?"):
                score -= 0.4
        if _is_low_value_page(pno, clean_txt):
            score *= 0.25
        scored.append((score, pno, raw_txt))

    scored.sort(key=lambda item: (item[0], -item[1]), reverse=True)
    return [(pno, txt) for _, pno, txt in scored]


def _parse_chunk_metadata(
    chunk_text: str, filename: str, default_symbol: str = "Unknown"
) -> Tuple[str, int, str]:
    """Infer `(symbol, year, doc_type)` from chunk frontmatter tags and filename."""
    sym = default_symbol or "Unknown"

    m_sym = _SYMBOL_TAG_RE.search(chunk_text or "") or _YAML_SYMBOL_RE.search(chunk_text or "")
    if m_sym:
        sym = m_sym.group(1).upper()

    if sym == "Unknown":
        m_pref = _PREFIX_SYM_RE.match(filename or "")
        if m_pref:
            sym = m_pref.group(1).upper()

    if sym == "Unknown":
        try:
            from agent.entity_registry import resolve_entity

            resolved = resolve_entity((filename or "").replace("_", " "))
            if resolved:
                sym = resolved[0]
        except Exception:
            pass

    yr = _parse_year(chunk_text, filename)
    fn_lower = (filename or "").lower()
    dt = "concall" if ("concall" in fn_lower or "transcript" in fn_lower) else "annual_report"
    return sym, yr, dt


def classify_section(chunk_text: str, filename: str) -> str:
    """Classify a retrieved page/node into an institutional filing section type."""
    chunk_lower = (chunk_text or "").lower()
    text = f"{(filename or '').lower()} {chunk_lower}"
    if any(
        k in chunk_lower
        for k in (
            "annual general meeting",
            "intimation of record date",
            "book closure",
            "proxy form",
            "e-voting",
        )
    ):
        return "notice"
    if "auditor" in text:
        return "auditor"
    if "management discussion" in text or "md&a" in text:
        return "mda"
    if "risk" in text:
        return "risk"
    if any(k in text for k in ("financial", "statement", "balance sheet", "profit and loss")):
        return "financials"
    if any(
        k in text
        for k in (
            "corporate overview", "about us", "business overview",
            "product", "manufacturing", "message", "director",
        )
    ):
        return "overview"
    return "general"

_TOC_LINE_PREFIX_NO_RE = re.compile(r"^\s*(\d{1,3})\s+([A-Z][A-Za-z0-9 ’'&,\-]{3,65})\s*$")
_TOC_LINE_SUFFIX_NO_RE = re.compile(r"^\s*([A-Z][A-Za-z0-9 ’'&,\-]{3,65})\s+\.{2,}\s*(\d{1,3})\s*$")


@dataclass
class TreeReasoningResult:
    chunks: List[RetrievedChunk] = field(default_factory=list)
    thinking: str = ""
    selected_nodes: List[Dict[str, Any]] = field(default_factory=list)
    mode: str = "none"  # "llm_tree" | "heuristic_tree" | "none"


def _extractive_summary(pages: Sequence[Dict[str, Any]], start_p: int, end_p: int, limit: int = 240) -> str:
    snippets: List[str] = []
    for p in pages:
        pno = int(p.get("page", 0))
        if start_p <= pno <= end_p:
            txt = re.sub(r"\s+", " ", str(p.get("content", ""))).strip()
            if txt:
                snippets.append(txt)
            if sum(len(s) for s in snippets) >= limit:
                break
    joined = " ".join(snippets)
    return (joined[:limit].rsplit(" ", 1)[0] + "...") if len(joined) > limit else joined


def _extract_toc_candidates_from_pages(pages: Sequence[Dict[str, Any]]) -> List[str]:
    """Read printed TOC titles from the opening pages (if any)."""
    candidates: List[str] = []
    seen: Set[str] = set()
    for p in pages[:12]:
        txt = str(p.get("content", ""))
        if "inside" not in txt.lower() and "contents" not in txt.lower() and "table of" not in txt.lower():
            continue
        for line in txt.splitlines():
            m = _TOC_LINE_PREFIX_NO_RE.match(line) or _TOC_LINE_SUFFIX_NO_RE.match(line)
            if not m:
                continue
            title = (m.group(2) if m.re is _TOC_LINE_PREFIX_NO_RE else m.group(1)).strip()
            low = title.lower()
            if len(title) >= 4 and low not in seen:
                seen.add(low)
                candidates.append(title)
    return candidates


def _structure_from_pdf_toc(
    toc: List[List[Any]], pages: Sequence[Dict[str, Any]]
) -> List[Dict[str, Any]]:
    """Convert PyMuPDF ``get_toc()`` [(level, title, page), ...] into OpenKB tree nodes."""
    total_pages = len(pages)
    cleaned: List[Tuple[int, str, int]] = []
    for entry in toc:
        if len(entry) < 3:
            continue
        lvl, title, pg = int(entry[0]), str(entry[1]).strip(), max(1, min(total_pages, int(entry[2])))
        if title:
            cleaned.append((lvl, title, pg))
    if not cleaned:
        return []

    flat: List[Dict[str, Any]] = []
    for idx, (lvl, title, start_p) in enumerate(cleaned):
        end_p = total_pages
        for nxt_lvl, _, nxt_pg in cleaned[idx + 1 :]:
            if nxt_lvl <= lvl:
                end_p = max(start_p, nxt_pg - 1)
                break
        flat.append({
            "level": lvl,
            "node_id": f"{idx:04d}",
            "title": title,
            "start_index": start_p,
            "end_index": end_p,
            "summary": _extractive_summary(pages, start_p, end_p),
            "nodes": [],
        })

    # Nest children under parent level when hierarchy exists
    roots: List[Dict[str, Any]] = []
    stack: List[Dict[str, Any]] = []
    for node in flat:
        lvl = node.pop("level")
        while stack and stack[-1][0] >= lvl:
            stack.pop()
        if stack:
            stack[-1][1]["nodes"].append(node)
        else:
            roots.append(node)
        stack.append((lvl, node))
    return roots


def _is_toc_page(text: str) -> bool:
    low = (text or "").lower()
    if "inside the report" in low or "inside\nthe report" in low or "table of contents" in low:
        return True
    toc_hits = sum(
        1 for ln in (text or "").splitlines()
        if _TOC_LINE_PREFIX_NO_RE.match(ln) or _TOC_LINE_SUFFIX_NO_RE.match(ln)
    )
    return toc_hits >= 3


def _locate_sections_in_pages(
    pages: Sequence[Dict[str, Any]],
    titles: Sequence[str],
    *,
    fallback_titles: Sequence[str] = (),
) -> List[Tuple[int, str]]:
    """Find actual PDF 1-based start pages for printed/canonical section titles."""
    anchors: List[Tuple[int, str]] = []
    used_pages: Set[int] = set()
    toc_pages = {int(p.get("page", 0)) for p in pages[:12] if _is_toc_page(str(p.get("content", "")))}

    last_page = 1
    for title in titles:
        t_norm = re.sub(r"[’']", "'", title).lower()
        t_re = re.compile(r"\b" + re.escape(t_norm) + r"\b", re.IGNORECASE)
        for p in pages:
            pno = int(p.get("page", 0))
            if pno < last_page or pno in used_pages or pno in toc_pages:
                continue
            head_chunk = re.sub(r"[’']", "'", str(p.get("content", ""))[:900])
            if t_re.search(head_chunk):
                anchors.append((pno, title))
                used_pages.add(pno)
                last_page = pno + 1
                break

    # Second pass for canonical headings (e.g., Financial Overview) that fall between TOC entries
    matched_norm = {re.sub(r"[’']", "'", t).lower() for _, t in anchors}
    for title in fallback_titles:
        t_norm = re.sub(r"[’']", "'", title).lower()
        if t_norm in matched_norm:
            continue
        t_re = re.compile(r"\b" + re.escape(t_norm) + r"\b", re.IGNORECASE)
        for p in pages:
            pno = int(p.get("page", 0))
            if pno in used_pages or pno in toc_pages:
                continue
            head_chunk = re.sub(r"[’']", "'", str(p.get("content", ""))[:350])
            if t_re.search(head_chunk):
                anchors.append((pno, title))
                used_pages.add(pno)
                matched_norm.add(t_norm)
                break
    return anchors


def build_pageindex_structure(
    pages: Sequence[Dict[str, Any]],
    *,
    doc_type: str = "annual_report",
    pdf_bytes: Optional[bytes] = None,
) -> List[Dict[str, Any]]:
    """Build an OpenKB-compatible PageIndex tree ``structure`` for ``pages``."""
    total_pages = len(pages)
    if total_pages == 0:
        return []

    # Tier 1: Embedded PDF bookmarks via PyMuPDF
    if pdf_bytes:
        try:
            import pymupdf

            with pymupdf.open(stream=pdf_bytes, filetype="pdf") as pdf_doc:
                toc = pdf_doc.get_toc()
            if len(toc) >= 3:
                tree = _structure_from_pdf_toc(toc, pages)
                if tree:
                    from rag.pageindex_enrich import split_oversized_nodes

                    return split_oversized_nodes(tree, pages, doc_type=doc_type)
        except Exception as exc:
            log.debug(f"[pageindex] PDF outline extraction skipped: {exc}")

    # Tier 2: Document-native printed TOC entries (no hardcoded section headings)
    toc_titles = _extract_toc_candidates_from_pages(pages)
    anchors = (
        _locate_sections_in_pages(pages, toc_titles)
        if (doc_type != "concall" and toc_titles)
        else []
    )

    first_pg = int(pages[0].get("page", 1)) if pages else 1
    last_pg = int(pages[-1].get("page", total_pages)) if pages else total_pages

    if anchors:
        anchors.sort(key=lambda x: x[0])
        # Ensure first page opening letter/cover is included when later anchors start after it
        if anchors[0][0] > first_pg:
            anchors.insert(0, (first_pg, "Cover & Regulatory Filing Notice"))
        nodes: List[Dict[str, Any]] = []
        for idx, (start_p, title) in enumerate(anchors):
            end_p = anchors[idx + 1][0] - 1 if idx + 1 < len(anchors) else last_pg
            end_p = max(start_p, end_p)
            children: List[Dict[str, Any]] = []
            if (end_p - start_p + 1) >= 25:
                sub_window = 20
                for sub_i, sub_s in enumerate(range(start_p, end_p + 1, sub_window)):
                    sub_e = min(end_p, sub_s + sub_window - 1)
                    children.append({
                        "node_id": f"{idx:04d}.{sub_i:02d}",
                        "title": f"{title} (pp. {sub_s}-{sub_e})",
                        "start_index": sub_s,
                        "end_index": sub_e,
                        "summary": _extractive_summary(pages, sub_s, sub_e),
                        "nodes": [],
                    })
            nodes.append({
                "node_id": f"{idx:04d}",
                "title": title,
                "start_index": start_p,
                "end_index": end_p,
                "summary": _extractive_summary(pages, start_p, end_p),
                "nodes": children,
            })
        from rag.pageindex_enrich import split_oversized_nodes

        return split_oversized_nodes(nodes, pages, doc_type=doc_type)

    # Tier 3: Concall / unstructured doc — clean multi-page window nodes using actual page numbers
    window = 5 if total_pages > 10 else max(1, total_pages)
    nodes = []
    node_idx = 0
    for offset in range(0, total_pages, window):
        chunk_pages = pages[offset : offset + window]
        start_p = int(chunk_pages[0].get("page", offset + 1))
        end_p = int(chunk_pages[-1].get("page", start_p))
        first_txt = str(chunk_pages[0].get("content", "")).strip()
        first_line = next((ln.strip() for ln in first_txt.splitlines() if len(ln.strip()) > 8), "")
        if doc_type == "concall":
            if offset == 0:
                title = f"Management Opening Remarks (pp. {start_p}-{end_p})"
            elif "q&a" in first_txt.lower() or "question" in first_txt.lower():
                title = f"Analyst Q&A Session (pp. {start_p}-{end_p})"
            else:
                title = f"Discussion & Commentary (pp. {start_p}-{end_p})"
        else:
            title = (first_line[:60] if first_line else f"Section Pages {start_p}-{end_p}")
        nodes.append({
            "node_id": f"{node_idx:04d}",
            "title": title,
            "start_index": start_p,
            "end_index": end_p,
            "summary": _extractive_summary(pages, start_p, end_p),
            "nodes": [],
        })
        node_idx += 1
    from rag.pageindex_enrich import split_oversized_nodes

    return split_oversized_nodes(nodes, pages, doc_type=doc_type)


def _has_fts5(conn: sqlite3.Connection) -> bool:
    try:
        conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='tree_nodes_fts'")
        return True
    except sqlite3.OperationalError:
        return False


def _ensure_pageindex_schema(conn: sqlite3.Connection) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS collections (
            name TEXT PRIMARY KEY,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS documents (
            doc_id TEXT PRIMARY KEY,
            collection_name TEXT NOT NULL,
            doc_name TEXT,
            doc_description TEXT,
            file_path TEXT,
            file_hash TEXT,
            doc_type TEXT NOT NULL,
            symbol TEXT NOT NULL DEFAULT 'UNKNOWN',
            filing_type TEXT NOT NULL DEFAULT 'annual_report',
            fiscal_year INTEGER NOT NULL DEFAULT 0,
            quarter TEXT NOT NULL DEFAULT '',
            structure JSON,
            pages JSON,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
        """
    )
    existing_cols = {
        row[1] for row in conn.execute("PRAGMA table_info(documents)").fetchall()
    }
    if "symbol" not in existing_cols:
        conn.execute("ALTER TABLE documents ADD COLUMN symbol TEXT NOT NULL DEFAULT 'UNKNOWN'")
    if "filing_type" not in existing_cols:
        conn.execute("ALTER TABLE documents ADD COLUMN filing_type TEXT NOT NULL DEFAULT 'annual_report'")
    if "fiscal_year" not in existing_cols:
        conn.execute("ALTER TABLE documents ADD COLUMN fiscal_year INTEGER NOT NULL DEFAULT 0")
    if "quarter" not in existing_cols:
        conn.execute("ALTER TABLE documents ADD COLUMN quarter TEXT NOT NULL DEFAULT ''")

    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_docs_route "
        "ON documents(symbol, filing_type, fiscal_year DESC, quarter)"
    )
    try:
        conn.execute(
            """
            CREATE VIRTUAL TABLE IF NOT EXISTS tree_nodes_fts USING fts5(
                doc_name UNINDEXED,
                node_id UNINDEXED,
                symbol UNINDEXED,
                filing_type UNINDEXED,
                fiscal_year UNINDEXED,
                quarter UNINDEXED,
                is_boilerplate UNINDEXED,
                title,
                breadcrumb,
                summary,
                tokenize='porter unicode61'
            )
            """
        )
    except sqlite3.OperationalError as exc:
        log.debug(f"[pageindex] FTS5 unavailable, using heuristic fallback: {exc}")

    conn.execute(
        "INSERT OR IGNORE INTO collections(name, created_at) VALUES (?, ?)",
        ("default", time.strftime("%Y-%m-%d %H:%M:%S")),
    )


def _tree_file_path(
    wiki_root: Path,
    *,
    symbol: str,
    filing_type: str,
    fiscal_year: int,
    quarter: str,
    doc_name: str,
) -> Path:
    sym_dir = re.sub(r"[^A-Za-z0-9_&-]", "_", (symbol or "UNKNOWN").upper()) or "UNKNOWN"
    type_dir = "concalls" if filing_type == "concall" else "annual_reports"
    fy_dir = f"FY{fiscal_year}" if fiscal_year > 0 else "FY_unknown"
    base = wiki_root / "wiki" / "trees" / sym_dir / type_dir / fy_dir
    if filing_type == "concall" and quarter in {"Q1", "Q2", "Q3", "Q4"}:
        base = base / quarter
    return base / f"{doc_name}.tree.json"


def _build_node_fts_text(
    node: Dict[str, Any],
    pages_by_num: Optional[Dict[int, str]] = None,
    max_chars: int = 16000,
) -> str:
    """Combine node summary with balanced snippets across ALL pages in the node span."""
    summary = str(node.get("summary") or "").strip()
    if not pages_by_num:
        return summary

    s_idx = int(node.get("start_index") or 1)
    e_idx = max(s_idx, int(node.get("end_index") or s_idx))
    page_nums = list(range(s_idx, e_idx + 1))
    # Cap sampled pages at 30 with even stride so even 100-page nodes cover start, middle, and end
    if len(page_nums) > 30:
        step = len(page_nums) / 30.0
        page_nums = [page_nums[int(i * step)] for i in range(30)]

    per_page_budget = max(250, max_chars // max(1, len(page_nums)))
    snippets: List[str] = []
    used = 0
    for pno in page_nums:
        raw = str(pages_by_num.get(pno) or "").strip()
        if not raw:
            continue
        cleaned = re.sub(r"!\[[^\]]*\]\([^\)]*\)", " ", raw)
        cleaned = re.sub(r"\s+", " ", cleaned).strip()
        if not cleaned:
            continue
        take = min(len(cleaned), per_page_budget)
        snippets.append(cleaned[:take])
        used += take
        if used >= max_chars:
            break

    page_text = " ".join(snippets).strip()
    if summary and page_text:
        return f"{summary}\n{page_text}"[:max_chars]
    return (summary or page_text)[:max_chars]


def _pages_list_to_map(pages: Optional[Sequence[Dict[str, Any]]]) -> Dict[int, str]:
    if not pages:
        return {}
    return {
        int(p.get("page", i)): str(p.get("content", ""))
        for i, p in enumerate(pages, 1)
    }


def _sync_doc_fts_nodes(
    conn: sqlite3.Connection,
    *,
    doc_name: str,
    symbol: str,
    filing_type: str,
    fiscal_year: int,
    quarter: str,
    structure: Sequence[Dict[str, Any]],
    pages: Optional[Sequence[Dict[str, Any]]] = None,
) -> None:
    try:
        conn.execute("DELETE FROM tree_nodes_fts WHERE doc_name = ?", (doc_name,))
        flat_nodes = _flatten_tree_nodes(structure, doc_name)
        pages_by_num = _pages_list_to_map(pages)
        rows = [
            (
                doc_name,
                n["node_id"],
                symbol,
                filing_type,
                int(fiscal_year),
                quarter,
                1 if _is_boilerplate_node(n["title"], n["breadcrumb"]) else 0,
                n["title"],
                n["breadcrumb"],
                _build_node_fts_text(n, pages_by_num),
            )
            for n in flat_nodes
        ]
        if rows:
            conn.executemany(
                "INSERT INTO tree_nodes_fts "
                "(doc_name, node_id, symbol, filing_type, fiscal_year, quarter, is_boilerplate, title, breadcrumb, summary) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                rows,
            )
    except sqlite3.OperationalError:
        pass


def _migrate_existing_documents(conn: sqlite3.Connection) -> None:
    """Backfill indexed routing columns and page-aware FTS5 node index for legacy rows."""
    try:
        fts_count = conn.execute("SELECT COUNT(*) FROM tree_nodes_fts").fetchone()[0]
        fts_version = int(conn.execute("PRAGMA user_version").fetchone()[0] or 0)
    except sqlite3.OperationalError:
        fts_count = -1
        fts_version = 0

    rows = conn.execute(
        "SELECT doc_id, doc_name, doc_description, file_path, symbol, filing_type, fiscal_year, quarter, structure, pages "
        "FROM documents"
    ).fetchall()
    if not rows:
        return

    needs_fts = (fts_count == 0) or (fts_count > 0 and fts_version < 3)
    changed = False
    for doc_id, doc_name, desc, file_path, cur_sym, cur_ft, cur_yr, cur_q, struct_raw, pages_raw in rows:
        sym_needs_fix = cur_sym in (None, "", "UNKNOWN", "Unknown") or str(cur_sym).isdigit()
        if sym_needs_fix or not cur_yr:
            sym, yr, dt = _parse_chunk_metadata(desc or "", doc_name or "")
            if sym == "Unknown" and desc:
                try:
                    from agent.entity_registry import resolve_entity

                    resolved = resolve_entity(desc)
                    if resolved:
                        sym = resolved[0]
                except Exception:
                    pass
            qtr = _parse_quarter(desc or "", doc_name or "", dt)
            sym_clean = (sym or "UNKNOWN").upper()
            eff_yr = int(cur_yr or yr or 0)
            eff_ft = cur_ft or dt
            eff_qtr = cur_q or qtr
            conn.execute(
                "UPDATE documents SET symbol = ?, filing_type = ?, fiscal_year = ?, quarter = ? WHERE doc_id = ?",
                (sym_clean, eff_ft, eff_yr, eff_qtr, doc_id),
            )
            if fts_count > 0:
                conn.execute(
                    "UPDATE tree_nodes_fts SET symbol = ?, filing_type = ?, fiscal_year = ?, quarter = ? WHERE doc_name = ?",
                    (sym_clean, eff_ft, eff_yr, eff_qtr, doc_name),
                )
            dt, yr, qtr = eff_ft, eff_yr, eff_qtr
            changed = True
        else:
            sym_clean = cur_sym
            dt = cur_ft or "annual_report"
            yr = int(cur_yr or 0)
            qtr = cur_q or ""

        if needs_fts and struct_raw:
            try:
                struct = json.loads(struct_raw)
                if isinstance(struct, list) and struct:
                    doc_pages: Sequence[Dict[str, Any]] = ()
                    if pages_raw:
                        doc_pages = json.loads(pages_raw) or ()
                    elif file_path and str(file_path).lower().endswith(".json") and Path(file_path).exists():
                        doc_pages = json.loads(Path(file_path).read_text(encoding="utf-8")) or ()
                    _sync_doc_fts_nodes(
                        conn,
                        doc_name=doc_name,
                        symbol=sym_clean,
                        filing_type=dt,
                        fiscal_year=yr,
                        quarter=qtr,
                        structure=struct,
                        pages=doc_pages,
                    )
                    changed = True
            except Exception:
                pass
    if needs_fts and fts_count >= 0:
        conn.execute("PRAGMA user_version = 3")
        changed = True
    if changed:
        conn.commit()


def upsert_pageindex_document(
    *,
    wiki_root: Path,
    doc_name: str,
    doc_description: str,
    structure: Sequence[Dict[str, Any]],
    pages: Sequence[Dict[str, Any]],
    file_hash: str,
    doc_type: str = "pdf",
    doc_id: Optional[str] = None,
    match_filenames: Sequence[str] = (),
    symbol: Optional[str] = None,
    filing_type: Optional[str] = None,
    fiscal_year: Optional[int] = None,
    quarter: Optional[str] = None,
) -> Tuple[str, Path]:
    """Write ``wiki/sources/<doc_name>.json``, partitioned ``wiki/trees/...``, and upsert ``pageindex.db``."""
    sources_dir = wiki_root / "wiki" / "sources"
    openkb_dir = wiki_root / ".openkb"
    sources_dir.mkdir(parents=True, exist_ok=True)
    openkb_dir.mkdir(parents=True, exist_ok=True)

    src_json_path = sources_dir / f"{doc_name}.json"
    src_json_path.write_text(json.dumps(list(pages), ensure_ascii=False), encoding="utf-8")

    parsed_sym, parsed_yr, parsed_ft = _parse_chunk_metadata(
        doc_description or "", doc_name, default_symbol=(symbol or "Unknown")
    )
    eff_sym = (symbol or parsed_sym or "UNKNOWN").upper()
    if eff_sym == "UNKNOWN" and parsed_sym not in ("", "Unknown"):
        eff_sym = parsed_sym.upper()
    eff_ft = (
        filing_type
        if filing_type in ("annual_report", "concall")
        else parsed_ft
    )
    eff_yr = int(fiscal_year if fiscal_year is not None else parsed_yr)
    eff_qtr = (
        quarter.upper()
        if quarter
        else _parse_quarter(doc_description or "", doc_name, eff_ft)
    )

    tree_path = _tree_file_path(
        wiki_root,
        symbol=eff_sym,
        filing_type=eff_ft,
        fiscal_year=eff_yr,
        quarter=eff_qtr,
        doc_name=doc_name,
    )
    tree_path.parent.mkdir(parents=True, exist_ok=True)
    tree_path.write_text(
        json.dumps(
            {
                "doc_name": doc_name,
                "symbol": eff_sym,
                "filing_type": eff_ft,
                "fiscal_year": eff_yr,
                "quarter": eff_qtr,
                "file_hash": file_hash,
                "pages_path": str(src_json_path),
                "structure": list(structure),
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    db_path = openkb_dir / "pageindex.db"
    now_str = time.strftime("%Y-%m-%d %H:%M:%S")
    struct_json = json.dumps(list(structure), ensure_ascii=False)
    pages_json = json.dumps(list(pages), ensure_ascii=False)
    lookup_names = list(dict.fromkeys([doc_name, *match_filenames]))

    with contextlib.closing(sqlite3.connect(str(db_path))) as conn:
        _ensure_pageindex_schema(conn)
        placeholders = ",".join("?" for _ in lookup_names)
        if doc_id:
            existing = conn.execute(
                f"SELECT doc_id FROM documents WHERE doc_id = ? OR doc_name IN ({placeholders})",
                (doc_id, *lookup_names),
            ).fetchone()
        else:
            existing = conn.execute(
                f"SELECT doc_id FROM documents WHERE doc_name IN ({placeholders})",
                tuple(lookup_names),
            ).fetchone()

        target_id = existing[0] if existing else (doc_id or str(uuid.uuid4()))
        if existing:
            conn.execute(
                """
                UPDATE documents
                SET doc_name = ?, doc_description = ?, file_path = ?, file_hash = ?,
                    doc_type = ?, symbol = ?, filing_type = ?, fiscal_year = ?, quarter = ?,
                    structure = ?, pages = ?, created_at = ?
                WHERE doc_id = ?
                """,
                (
                    doc_name, doc_description, str(src_json_path), file_hash,
                    doc_type, eff_sym, eff_ft, eff_yr, eff_qtr,
                    struct_json, pages_json, now_str, target_id,
                ),
            )
        else:
            conn.execute(
                """
                INSERT INTO documents
                (doc_id, collection_name, doc_name, doc_description, file_path, file_hash,
                 doc_type, symbol, filing_type, fiscal_year, quarter, structure, pages, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    target_id, "default", doc_name, doc_description, str(src_json_path), file_hash,
                    doc_type, eff_sym, eff_ft, eff_yr, eff_qtr, struct_json, pages_json, now_str,
                ),
            )
        _sync_doc_fts_nodes(
            conn,
            doc_name=doc_name,
            symbol=eff_sym,
            filing_type=eff_ft,
            fiscal_year=eff_yr,
            quarter=eff_qtr,
            structure=structure,
            pages=pages,
        )
        try:
            conn.execute("PRAGMA user_version = 3")
        except sqlite3.OperationalError:
            pass
        conn.commit()

    with _TREE_CACHE_LOCK:
        stale_keys = [k for k in _TREE_CACHE if k[1] == doc_name]
        for k in stale_keys:
            _TREE_CACHE.pop(k, None)

    return target_id, src_json_path


def build_and_store_pageindex(
    *,
    doc_name: str,
    symbol: str,
    doc_type: str,
    pages: Sequence[Dict[str, Any]],
    pdf_bytes: Optional[bytes] = None,
    wiki_dir: str = "backend/data/openkb_wiki",
) -> List[Dict[str, Any]]:
    """Build a PageIndex tree and persist it to ``wiki/sources/{doc_name}.json`` & ``pageindex.db``."""
    wiki_root = _resolve_wiki_dir(wiki_dir)

    normalized_pages = [
        {"page": int(p.get("page", i)), "content": str(p.get("content", "")), "images": p.get("images", [])}
        for i, p in enumerate(pages, start=1)
    ]
    structure = build_pageindex_structure(normalized_pages, doc_type=doc_type, pdf_bytes=pdf_bytes)

    sym_upper = (symbol or "GENERAL").upper()
    doc_desc = (
        f"[SYMBOL: {sym_upper}] {doc_name} ({doc_type.replace('_', ' ')}, "
        f"{len(normalized_pages)} pages, {len(structure)} top-level tree sections)"
    )
    raw_hash = hashlib.sha256(
        (pdf_bytes if pdf_bytes else json.dumps(normalized_pages).encode("utf-8"))
    ).hexdigest()

    upsert_pageindex_document(
        wiki_root=wiki_root,
        doc_name=doc_name,
        doc_description=doc_desc,
        structure=structure,
        pages=normalized_pages,
        file_hash=raw_hash,
        doc_type="pdf",
        symbol=sym_upper,
        filing_type=doc_type,
    )

    log.info(f"[pageindex] Stored tree for '{doc_name}' ({len(structure)} root nodes, {len(normalized_pages)} pages)")
    return structure


def backfill_missing_pageindex_trees(wiki_dir: str = "backend/data/openkb_wiki") -> int:
    """Create PageIndex trees in ``pageindex.db`` for any ``wiki/summaries/*.md`` missing one."""
    wiki_root = _resolve_wiki_dir(wiki_dir)
    summaries_dir = wiki_root / "wiki" / "summaries"
    db_path = wiki_root / ".openkb" / "pageindex.db"
    if not summaries_dir.exists():
        return 0

    existing_docs: Set[str] = set()
    if db_path.exists():
        with contextlib.closing(sqlite3.connect(str(db_path))) as conn:
            _ensure_pageindex_schema(conn)
            conn.commit()
            existing_docs = {
                r[0] for r in conn.execute("SELECT doc_name FROM documents").fetchall()
            }

    created = 0
    for md_path in sorted(summaries_dir.glob("*.md")):
        doc_name = md_path.stem
        if doc_name in existing_docs:
            continue
        text = md_path.read_text(encoding="utf-8", errors="ignore")
        page_splits = re.split(r"(?m)^## Page (\d+)[^\n]*\n", text)
        if len(page_splits) < 3:
            continue
        pages: List[Dict[str, Any]] = []
        for i in range(1, len(page_splits), 2):
            pno = int(page_splits[i])
            body = page_splits[i + 1].strip() if i + 1 < len(page_splits) else ""
            pages.append({"page": pno, "content": body, "images": []})
        if not pages:
            continue

        sym, _, dt = _parse_chunk_metadata(text[:1500], doc_name)
        build_and_store_pageindex(
            doc_name=doc_name,
            symbol=sym,
            doc_type=dt,
            pages=pages,
            wiki_dir=str(wiki_root),
        )
        created += 1

    return created


def _flatten_tree_nodes(
    nodes: Sequence[Dict[str, Any]], doc_name: str, parent_path: str = ""
) -> List[Dict[str, Any]]:
    # Detect slide-deck trees where adjacent siblings overlap by 1 page (end == next_start,
    # span == 2) due to inclusive page-boundary extraction, and trim end_index to start_index
    # so each slide owns strictly its own page (flowing narrative PDFs are untouched).
    trim_sibling_overlaps = False
    if len(nodes) >= 4:
        adj_pairs = 0
        slide_overlaps = 0
        for i in range(len(nodes) - 1):
            s1 = int(nodes[i].get("start_index") or 1)
            e1 = int(nodes[i].get("end_index") or s1)
            s2 = int(nodes[i + 1].get("start_index") or 1)
            adj_pairs += 1
            if e1 == s2 and s2 > s1 and (e1 - s1) == 1:
                slide_overlaps += 1
        trim_sibling_overlaps = adj_pairs > 0 and (slide_overlaps / adj_pairs) >= 0.6

    flat: List[Dict[str, Any]] = []
    for i, n in enumerate(nodes):
        title = str(n.get("title", "")).strip()
        breadcrumb = f"{parent_path} > {title}" if parent_path else title
        s_idx = int(n.get("start_index") or 1)
        e_idx = max(s_idx, int(n.get("end_index") or s_idx))
        if trim_sibling_overlaps and i + 1 < len(nodes):
            nxt_s = int(nodes[i + 1].get("start_index") or 1)
            if e_idx == nxt_s and nxt_s > s_idx:
                e_idx = max(s_idx, nxt_s - 1)
        children = n.get("nodes") or []
        flat.append({
            "doc_name": doc_name,
            "node_id": str(n.get("node_id", "")),
            "title": title,
            "breadcrumb": breadcrumb,
            "start_index": s_idx,
            "end_index": e_idx,
            "summary": str(n.get("summary", "")).strip(),
            "is_leaf": not bool(children),
        })
        if children:
            flat.extend(_flatten_tree_nodes(children, doc_name, breadcrumb))
    return flat


def _query_centered_snippet(
    raw_text: str,
    q_tokens: Sequence[str],
    *,
    max_chars: int = 280,
    doc_df: Optional[Dict[str, int]] = None,
    doc_page_count: int = 0,
) -> str:
    """Return a clean window of ``raw_text`` centered on the highest IDF-weighted query match."""
    cleaned = re.sub(r"\s+", " ", _strip_image_markdown(raw_text)).strip()
    if not cleaned or len(cleaned) <= max_chars:
        return cleaned
    if not q_tokens:
        return cleaned[:max_chars]

    stems = list(dict.fromkeys(_bm25_light_stem(t) for t in q_tokens if len(t) > 1))
    if not stems:
        return cleaned[:max_chars]

    use_doc_idf = bool(doc_df) and doc_page_count > 1
    weights: Dict[str, float] = {}
    if use_doc_idf and doc_df is not None:
        rare = [st for st in stems if (doc_df.get(st, 0) / max(1, doc_page_count)) <= 0.65]
        active = rare if rare else stems
        for st in active:
            gdf = doc_df.get(st, 0)
            weights[st] = math.log(1.0 + (doc_page_count + 1.0) / (gdf + 1.0))
    else:
        for st in stems:
            weights[st] = 2.0

    step = max(40, max_chars // 4)
    best_pos = 0
    best_score = -1.0
    for pos in range(0, max(1, len(cleaned) - max_chars + 1), step):
        win = cleaned[pos : pos + max_chars]
        toks = {_bm25_light_stem(t) for t in _tokenize_words(win)}
        idf_hits = sum(weights[st] for st in toks if st in weights)
        num_bonus = min(1.5, 0.25 * len(_CURRENCY_NUM_RE.findall(win)))
        sc = idf_hits + (num_bonus if idf_hits > 0 else 0.0)
        if sc > best_score:
            best_score = sc
            best_pos = pos

    if best_score <= 0:
        return cleaned[:max_chars]
    if best_pos > 0:
        sp = cleaned.find(" ", best_pos)
        if sp != -1 and sp < best_pos + 30:
            best_pos = sp + 1
    snippet = cleaned[best_pos : best_pos + max_chars]
    prefix = "…" if best_pos > 0 else ""
    suffix = "…" if (best_pos + max_chars) < len(cleaned) else ""
    return f"{prefix}{snippet}{suffix}"


class PageIndexTreeReasoner:
    """Three-stage PageIndex Tree-Reasoning retriever over ``pageindex.db``."""

    _STOPWORDS = frozenset({
        "a", "an", "and", "are", "as", "at", "be", "by", "did", "do", "does",
        "for", "from", "had", "has", "have", "how", "in", "is", "it", "its",
        "of", "on", "or", "that", "the", "their", "this", "to", "was", "were",
        "what", "when", "where", "which", "who", "why", "will", "with", "about",
        "all", "also", "both", "each", "every", "into", "over", "than", "then",
        "them", "they", "been", "being", "can", "could", "would", "should",
        "may", "might", "more", "most", "much", "such", "only", "same", "some",
        "across", "against", "between", "during", "through", "whether", "already",
        "compare", "contrast", "build", "table", "covering", "summarize", "summarise",
        "specifying", "explain", "describe", "show", "give", "list", "tell",
    })

    def __init__(self, wiki_dir: str = "backend/data/openkb_wiki") -> None:
        self.wiki_dir = _resolve_wiki_dir(wiki_dir)
        self.db_path = self.wiki_dir / ".openkb" / "pageindex.db"
        try:
            from config.settings import GROQ_API_KEY, GROQ_MODEL
        except ImportError:
            GROQ_API_KEY = os.getenv("GROQ_API_KEY", "")
            GROQ_MODEL = "openai/gpt-oss-20b"
        self.groq_api_key = GROQ_API_KEY
        self.gemini_api_key = os.getenv("GEMINI_API_KEY", "").strip()
        self.llm_provider = os.getenv("PAGEINDEX_PROVIDER", "auto").strip().lower()
        self.gemini_model = os.getenv("PAGEINDEX_GEMINI_MODEL", "gemini-3.5-flash-lite").strip() or "gemini-3.5-flash-lite"
        self.model = self.gemini_model if self.llm_provider == "gemini" else GROQ_MODEL
        self._groq_client = None
        self._groq_blocked_until = 0.0
        self._migrated = False
        self.full_outline_leaf_cap = int(os.getenv("PAGEINDEX_FULL_OUTLINE_CAP", "80"))
        self.enable_backtrack = os.getenv("PAGEINDEX_ENABLE_BACKTRACK", "1").strip() not in ("0", "false", "no")
        try:
            from rag.pageindex_enrich import NodeEmbeddingIndex

            self._embed_index: Optional[Any] = NodeEmbeddingIndex(self.wiki_dir / ".openkb")
        except Exception:
            self._embed_index = None

    def _get_leaf_nodes(self, doc: Dict[str, Any]) -> List[Dict[str, Any]]:
        flat = self._get_flat_nodes(doc)
        leaves = [n for n in flat if n.get("is_leaf", True)]
        return leaves or flat

    def _ensure_ready(self, conn: sqlite3.Connection) -> None:
        if not self._migrated:
            _ensure_pageindex_schema(conn)
            _migrate_existing_documents(conn)
            self._migrated = True

    def _get_flat_nodes(self, doc: Dict[str, Any]) -> List[Dict[str, Any]]:
        key = (str(self.db_path), doc["doc_name"], str(doc.get("file_hash") or ""))
        with _TREE_CACHE_LOCK:
            cached = _TREE_CACHE.get(key)
        if cached is not None:
            return cached
        flat = _flatten_tree_nodes(doc["structure"], doc["doc_name"])
        with _TREE_CACHE_LOCK:
            if len(_TREE_CACHE) > 1024:
                _TREE_CACHE.clear()
            _TREE_CACHE[key] = flat
        return flat

    def _load_matching_docs(
        self,
        symbol_filter: Optional[Sequence[str]],
        doc_type_filter: str = "both",
        *,
        fiscal_years: Optional[Sequence[int]] = None,
        quarters: Optional[Sequence[str]] = None,
        include_annual_reports_on_quarter: bool = False,
        recency_limits: Optional[Dict[str, int]] = None,
        doc_names: Optional[Sequence[str]] = None,
        limit: Optional[int] = None,
    ) -> List[Dict[str, Any]]:
        if not self.db_path.exists():
            return []

        where_clauses: List[str] = []
        params: List[Any] = []

        if symbol_filter:
            allowed = sorted({s.upper() for s in symbol_filter if s})
            if allowed:
                ph = ",".join("?" for _ in allowed)
                where_clauses.append(f"symbol IN ({ph})")
                params.extend(allowed)

        if doc_type_filter in ("annual_report", "concall"):
            where_clauses.append("filing_type = ?")
            params.append(doc_type_filter)

        if fiscal_years:
            yrs = sorted({int(y) for y in fiscal_years if int(y) > 0})
            if yrs:
                ph = ",".join("?" for _ in yrs)
                where_clauses.append(f"fiscal_year IN ({ph})")
                params.extend(yrs)

        if quarters:
            qtrs = sorted({q.upper() for q in quarters if q})
            if qtrs:
                ph = ",".join("?" for _ in qtrs)
                if include_annual_reports_on_quarter:
                    where_clauses.append(f"(filing_type = 'annual_report' OR quarter IN ({ph}))")
                else:
                    where_clauses.append(f"quarter IN ({ph})")
                params.extend(qtrs)

        if doc_names:
            dnames = list(dict.fromkeys(doc_names))
            ph = ",".join("?" for _ in dnames)
            where_clauses.append(f"doc_name IN ({ph})")
            params.extend(dnames)

        where_sql = f"WHERE {' AND '.join(where_clauses)}" if where_clauses else ""
        limit_sql = f" LIMIT {int(limit)}" if limit and int(limit) > 0 else ""
        sql = (
            "SELECT doc_id, doc_name, doc_description, file_hash, symbol, filing_type, fiscal_year, quarter, structure "
            f"FROM documents {where_sql} "
            "ORDER BY fiscal_year DESC, CASE WHEN filing_type = 'concall' THEN 1 ELSE 0 END DESC, quarter DESC, created_at DESC"
            f"{limit_sql}"
        )

        matched: List[Dict[str, Any]] = []
        with contextlib.closing(sqlite3.connect(str(self.db_path))) as conn:
            conn.row_factory = sqlite3.Row
            self._ensure_ready(conn)
            rows = conn.execute(sql, params).fetchall()

        per_bucket_counts: Dict[Tuple[str, str], int] = {}
        seen_logical_docs: Set[Tuple[str, str, str]] = set()
        for row in rows:
            try:
                structure = json.loads(row["structure"] or "[]")
            except Exception:
                continue
            if not structure:
                continue
            sym = (row["symbol"] or "UNKNOWN").upper()
            dt = row["filing_type"] or "annual_report"
            yr = int(row["fiscal_year"] or 0)
            qtr = row["quarter"] or ""
            if recency_limits and dt in recency_limits:
                # Group split multi-part filings (e.g., *_part1, *_part2) as one logical filing
                base_stem = re.sub(r"(?i)[_\-\s]+part\s*\d+$", "", str(row["doc_name"] or ""))
                logical_key = (sym, dt, base_stem.lower())
                if logical_key not in seen_logical_docs:
                    bucket = (sym, dt)
                    cnt = per_bucket_counts.get(bucket, 0)
                    if cnt >= recency_limits[dt]:
                        continue
                    per_bucket_counts[bucket] = cnt + 1
                    seen_logical_docs.add(logical_key)
            matched.append({
                "doc_id": row["doc_id"] or "",
                "doc_name": row["doc_name"],
                "file_hash": row["file_hash"] or "",
                "symbol": sym,
                "year": yr,
                "quarter": qtr,
                "doc_type": dt,
                "structure": structure,
            })

        matched.sort(key=lambda d: (d["year"], 1 if d["doc_type"] == "concall" else 0), reverse=True)
        return matched

    def _get_doc_page_df(
        self, doc: Dict[str, Any], page_map: Dict[int, str]
    ) -> Tuple[Dict[str, int], int]:
        """Compute (and cache) stemmed per-page document frequency for running-header IDF damping."""
        cache_key = (str(self.db_path), doc["doc_name"], str(doc.get("file_hash") or ""))
        df_store = getattr(self, "_page_df_cache", None)
        if df_store is None:
            df_store = {}
            self._page_df_cache = df_store
        cached = df_store.get(cache_key)
        if cached is not None:
            return cached
        df_counts: Counter[str] = Counter()
        n_pages = 0
        for raw_txt in page_map.values():
            clean = _strip_image_markdown(str(raw_txt or ""))
            if not clean.strip():
                continue
            n_pages += 1
            seen_toks = {_bm25_light_stem(t) for t in _tokenize_words(clean) if len(t) > 1}
            df_counts.update(seen_toks)
        val = (dict(df_counts), max(1, n_pages))
        if len(df_store) > 64:
            df_store.clear()
        df_store[cache_key] = val
        return val

    def _dynamic_framing_tokens(
        self, docs: Sequence[Dict[str, Any]], symbol_filter: Optional[Sequence[str]] = None
    ) -> Set[str]:
        """Build document-routing noise tokens dynamically from active doc metadata (zero hardcoded companies)."""
        # Pure filing-type / structural routing words already handled in Stage 0
        noise: Set[str] = {
            "annual", "report", "reports", "concall", "transcript", "transcripts",
            "ppt", "presentation", "presentations", "slide", "slides",
            "part", "parts", "strictly", "combine", "using", "based", "limited", "ltd", "pvt",
            "company", "companies", "indian", "india", "disclosures", "disclosure", "statutory",
            "filing", "filings", "latest", "data",
        }
        for sym in (symbol_filter or ()):
            for tok in _tokenize_words(str(sym)):
                noise.add(tok)
        for d in docs:
            for tok in _tokenize_words(str(d.get("symbol") or "")):
                noise.add(tok)
            # Extract company-name words from doc_name prefix / header when resolvable
            dn_clean = re.sub(r"(?i)(?:_part\d+|_annual_report|_transcript|_ppt|_[0-9a-f]{6}|_from_bse)", " ", str(d.get("doc_name") or ""))
            for tok in _tokenize_words(dn_clean):
                if tok in {"fy", "ar", "bse", "nse", "from", "financial", "year", "jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"}:
                    noise.add(tok)
        # Dynamically add entity names from the registry for active symbols
        try:
            from agent.entity_registry import get_registry

            reg = get_registry()
            active_syms = {str(d.get("symbol") or "").upper() for d in docs}
            active_syms |= {str(s).upper() for s in (symbol_filter or ()) if s}
            ents = getattr(reg, "entities", {}) or {}
            items = ents.values() if isinstance(ents, dict) else ents
            for rec in items:
                if isinstance(rec, dict):
                    rsym = str(rec.get("symbol") or "").upper()
                    vals = (rec.get("name"), rec.get("company_name"), rec.get("short_name"))
                else:
                    rsym = str(getattr(rec, "symbol", "") or "").upper()
                    vals = (
                        getattr(rec, "name", None),
                        getattr(rec, "company_name", None),
                        getattr(rec, "short_name", None),
                    )
                if rsym in active_syms:
                    for field_val in vals:
                        if field_val:
                            for tok in _tokenize_words(str(field_val)):
                                if len(tok) > 1:
                                    noise.add(tok)
        except Exception:
            pass
        return noise

    def _build_fts_query(
        self, query: str, *, exclude_tokens: Optional[Set[str]] = None
    ) -> str:
        tokens = _extract_orig_tokens(query, stopwords=self._STOPWORDS)
        if not tokens:
            return ""
        if exclude_tokens:
            excl_stem = {_bm25_light_stem(t) for t in exclude_tokens}
            filtered = [
                t for t in tokens
                if t not in exclude_tokens
                and _bm25_light_stem(t) not in excl_stem
                and not re.fullmatch(r"fy\d{2,4}|20\d{2}|q[1-4]|h[12]", t)
            ]
            if filtered:
                tokens = filtered
        return " OR ".join(f'"{t}"' for t in tokens[:64])

    def _fts_global_doc_names(
        self,
        query: str,
        *,
        doc_type_filter: str = "both",
        fiscal_years: Optional[Sequence[int]] = None,
        quarters: Optional[Sequence[str]] = None,
        allow_boilerplate: bool = False,
        max_docs: int = 4,
    ) -> List[str]:
        """Stage-1 global FTS5 lookup for unfiltered queries (avoids loading all trees)."""
        fts_q = self._build_fts_query(query)
        if not fts_q or not self.db_path.exists():
            return []

        filters: List[str] = ["tree_nodes_fts MATCH ?"]
        params: List[Any] = [fts_q]
        if doc_type_filter in ("annual_report", "concall"):
            filters.append("filing_type = ?")
            params.append(doc_type_filter)
        if fiscal_years:
            yrs = sorted({int(y) for y in fiscal_years if int(y) > 0})
            if yrs:
                ph = ",".join("?" for _ in yrs)
                filters.append(f"fiscal_year IN ({ph})")
                params.extend(yrs)
        if quarters:
            qtrs = sorted({q.upper() for q in quarters if q})
            if qtrs:
                ph = ",".join("?" for _ in qtrs)
                filters.append(f"quarter IN ({ph})")
                params.extend(qtrs)
        if not allow_boilerplate:
            filters.append("is_boilerplate = 0")

        sql = (
            "SELECT doc_name, MIN(bm25(tree_nodes_fts, 3.0, 2.0, 1.0)) AS best_rank "
            f"FROM tree_nodes_fts WHERE {' AND '.join(filters)} "
            "GROUP BY doc_name ORDER BY best_rank ASC LIMIT ?"
        )
        params.append(max_docs)
        try:
            with contextlib.closing(sqlite3.connect(str(self.db_path))) as conn:
                self._ensure_ready(conn)
                rows = conn.execute(sql, params).fetchall()
            return [r[0] for r in rows]
        except sqlite3.OperationalError:
            return []

    def _fts_select_nodes(
        self,
        query: str,
        docs: Sequence[Dict[str, Any]],
        *,
        allow_boilerplate: bool = False,
        max_candidates: int = 28,
        leaves_only: bool = False,
        exclude_tokens: Optional[Set[str]] = None,
    ) -> List[Dict[str, Any]]:
        """Stage-1 SQLite FTS5 BM25 node pre-filter across ``docs``."""
        fts_q = self._build_fts_query(query, exclude_tokens=exclude_tokens)
        if not fts_q or not docs or not self.db_path.exists():
            return []

        node_map: Dict[Tuple[str, str], Dict[str, Any]] = {}
        for d in docs:
            for n in self._get_flat_nodes(d):
                node_map[(d["doc_name"], n["node_id"])] = n

        dnames = [d["doc_name"] for d in docs]
        ph = ",".join("?" for _ in dnames)
        bp_clause = "" if allow_boilerplate else "AND is_boilerplate = 0"
        # Fetch extra rows before deduplicating overlapping parent/child spans and
        # down-ranking Standalone/Auditor sections when not requested by the query.
        q_low = (query or "").lower()
        wants_standalone = "standalone" in q_low
        wants_audit = ("audit" in q_low) or ("auditor" in q_low)
        fetch_limit = max(max_candidates * 4, 48)
        sql = (
            "SELECT doc_name, node_id, bm25(tree_nodes_fts, 3.0, 2.0, 1.0) AS rank_score "
            f"FROM tree_nodes_fts WHERE tree_nodes_fts MATCH ? AND doc_name IN ({ph}) {bp_clause} "
            "ORDER BY rank_score ASC LIMIT ?"
        )
        params: List[Any] = [fts_q, *dnames, fetch_limit]
        try:
            with contextlib.closing(sqlite3.connect(str(self.db_path))) as conn:
                self._ensure_ready(conn)
                rows = conn.execute(sql, params).fetchall()
        except sqlite3.OperationalError:
            return []

        raw_candidates: List[Dict[str, Any]] = []
        for doc_name, node_id, _ in rows:
            node = node_map.get((doc_name, node_id))
            if node is None:
                continue
            if leaves_only and not node.get("is_leaf", True):
                continue
            title_low = node["title"].lower()
            if not wants_audit and not allow_boilerplate and "auditor" in title_low:
                continue
            raw_candidates.append(node)

        # Prefer Consolidated / general sections over Standalone when query does not ask for Standalone.
        if not wants_standalone:
            primary = [n for n in raw_candidates if "standalone" not in n["title"].lower()]
            secondary = [n for n in raw_candidates if "standalone" in n["title"].lower()]
            raw_candidates = primary + secondary

        if leaves_only:
            # Leaf spans are disjoint (or minimally overlapping), so return directly without
            # allowing container nodes to shadow children.
            return raw_candidates[:max_candidates]

        # Deduplicate overlapping parent/child spans inside the same document, always preferring
        # the tighter child node over a broader enclosing parent container.
        candidates: List[Dict[str, Any]] = []
        for node in raw_candidates:
            s1, e1 = int(node["start_index"]), int(node["end_index"])
            span1 = max(1, e1 - s1 + 1)
            replaced = False
            skip = False
            for idx_kept, kept in enumerate(candidates):
                if kept["doc_name"] != node["doc_name"]:
                    continue
                s2, e2 = int(kept["start_index"]), int(kept["end_index"])
                span2 = max(1, e2 - s2 + 1)
                if s1 <= s2 and e1 >= e2 and span1 > span2:
                    skip = True
                    break
                if s2 <= s1 and e2 >= e1 and span2 > span1:
                    if not kept.get("is_leaf", True) or node.get("is_leaf", True):
                        candidates[idx_kept] = node
                        replaced = True
                        break
                    skip = True
                    break
            if skip or replaced:
                continue
            candidates.append(node)
            if len(candidates) >= max_candidates:
                break
        return candidates

    @staticmethod
    def _heuristic_select(
        query: str,
        all_nodes: Sequence[Dict[str, Any]],
        max_nodes: int = 4,
        fts_ranks: Optional[Dict[Tuple[str, str], int]] = None,
    ) -> Tuple[List[Dict[str, Any]], str]:
        expanded = set(_expand_query_tokens(query))

        scored: List[Tuple[float, Dict[str, Any]]] = []
        for node in all_nodes:
            title_only_low = node["title"].lower()
            title_low = node["breadcrumb"].lower()
            sum_low = node["summary"].lower()
            title_toks = set(_tokenize_words(title_low))
            sum_toks = set(_tokenize_words(sum_low))
            t_hits = len(title_toks & expanded)
            s_hits = len(sum_toks & expanded)
            score = (t_hits * 3.0) + (s_hits * 1.0)
            if fts_ranks is not None:
                rank_idx = fts_ranks.get((node["doc_name"], node["node_id"]))
                if rank_idx is not None:
                    score += max(1.0, 7.0 - rank_idx * 0.35)
            if "notice" in title_only_low or "auditor" in title_only_low:
                score *= 0.35
            if any(k in title_only_low for k in _LOW_VALUE_TITLE_TOKENS):
                score *= 0.45
            if any(k in title_low for k in (
                "management discussion", "business", "about us", "segment", "product",
                "overview", "key messages", "highlights", "financial performance", "q&a", "question-and-answer"
            )):
                if expanded & {
                    "business", "segment", "product", "products", "operations", "overview",
                    "growth", "outlook", "highlights", "highlight", "key", "summary", "guidance",
                }:
                    score += 2.5
            if score > 0:
                scored.append((score, node))

        scored.sort(key=lambda pair: pair[0], reverse=True)
        chosen = [n for _, n in scored[:max_nodes]] if scored else list(all_nodes[:max_nodes])
        titles = ", ".join(f"{n['node_id']}:{n['title']}" for n in chosen)
        return chosen, f"Heuristic TOC match selected [{titles}]"

    def _call_gemini_tree_select(self, prompt: str) -> Optional[str]:
        if not self.gemini_api_key:
            return None
        import urllib.error
        import urllib.request

        url = "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions"
        payload = {
            "model": self.gemini_model,
            "messages": [
                {"role": "system", "content": "You are a PageIndex tree-navigation engine. Return valid JSON only."},
                {"role": "user", "content": prompt},
            ],
            "temperature": 0.0,
            "max_tokens": 700,
            "response_format": {"type": "json_object"},
        }
        req = urllib.request.Request(
            url,
            data=json.dumps(payload).encode("utf-8"),
            headers={
                "Authorization": f"Bearer {self.gemini_api_key}",
                "Content-Type": "application/json",
            },
            method="POST",
        )
        for attempt in range(3):
            try:
                with urllib.request.urlopen(req, timeout=15.0) as resp:
                    data = json.loads(resp.read().decode("utf-8"))
                return (data.get("choices") or [{}])[0].get("message", {}).get("content") or ""
            except urllib.error.HTTPError as exc:
                if exc.code in (429, 500, 502, 503, 504) and attempt < 2:
                    time.sleep(2.5 * (attempt + 1))
                    continue
                raise
        return None

    def _llm_select(
        self,
        query: str,
        docs: Sequence[Dict[str, Any]],
        candidate_nodes: Sequence[Dict[str, Any]],
        max_nodes: int = 5,
        pages_cache: Optional[Dict[str, Dict[int, str]]] = None,
    ) -> Optional[Tuple[List[Dict[str, Any]], str]]:
        prefer_gemini = self.llm_provider == "gemini"
        use_groq = bool(
            not prefer_gemini
            and self.groq_api_key
            and time.monotonic() >= self._groq_blocked_until
        )
        use_gemini = bool(self.gemini_api_key and (prefer_gemini or self.llm_provider == "auto"))
        if (not use_groq and not use_gemini) or not candidate_nodes:
            return None
        try:
            doc_idx_by_name = {d["doc_name"]: idx for idx, d in enumerate(docs)}
            grouped: Dict[int, List[Dict[str, Any]]] = {}
            for n in candidate_nodes:
                d_idx = doc_idx_by_name.get(n["doc_name"])
                if d_idx is not None:
                    grouped.setdefault(d_idx, []).append(n)

            local_pages = pages_cache if pages_cache is not None else {}
            frame_tokens = self._dynamic_framing_tokens(docs)
            raw_q_toks = _extract_orig_tokens(query, stopwords=self._STOPWORDS)
            excl_stems = {_bm25_light_stem(t) for t in frame_tokens}
            orig_q_toks = [
                t for t in raw_q_toks
                if t not in frame_tokens
                and _bm25_light_stem(t) not in excl_stems
                and not re.fullmatch(r"fy\d{2,4}|20\d{2}|q[1-4]|h[12]", t)
            ] or raw_q_toks
            orig_q_set = set(orig_q_toks)
            lines: List[str] = []
            node_lookup: Dict[str, Dict[str, Any]] = {}
            multi_doc = len(grouped) >= 2
            compact_max_chars = 160 if multi_doc else 240
            outline_char_cap = 48000 if multi_doc else 28000
            for d_idx, doc in enumerate(docs):
                nodes_for_doc = grouped.get(d_idx)
                if not nodes_for_doc:
                    continue
                # Compact docs (<=full_outline_leaf_cap) show ALL candidate leaves so
                # Stage-1 never blinds Stage-2; large candidate pools stay bounded.
                per_doc_line_cap = (
                    len(nodes_for_doc)
                    if len(nodes_for_doc) <= self.full_outline_leaf_cap
                    else max(28, 72 // max(1, len(grouped)))
                )
                shown_nodes = nodes_for_doc[:per_doc_line_cap]
                needs_pages = any(
                    (not str(n.get("summary") or "").strip())
                    or (int(n["end_index"]) > int(n["start_index"]))
                    for n in shown_nodes
                )
                if needs_pages and doc["doc_name"] not in local_pages:
                    local_pages[doc["doc_name"]] = self._load_doc_pages(doc)
                page_map = local_pages.get(doc["doc_name"], {})
                doc_df, doc_page_count = (
                    self._get_doc_page_df(doc, page_map) if page_map else ({}, 0)
                )

                q_tag = f" {doc['quarter']}" if doc.get("quarter") else ""
                ft_tag = "PPT/Concall" if doc.get("doc_type") == "concall" else "AR"
                lines.append(f"D{d_idx}: {doc['doc_name']} ({doc['symbol']} {ft_tag} FY{doc['year']}{q_tag})")
                for n in shown_nodes:
                    key = f"D{d_idx}:{n['node_id']}"
                    node_lookup[key] = n
                    summary_txt = str(n.get("summary") or "").strip()
                    is_multi_page = int(n["end_index"]) > int(n["start_index"])
                    preview = ""
                    # Enriched concise summaries describe the leaf; for multi-page leaves
                    # (e.g. pp.56-58 or pp.43-46), also append an IDF-weighted query-centered
                    # match from the best page so buried tables/turns stay visible to Stage-2.
                    if summary_txt and len(summary_txt) <= 260:
                        preview = _query_centered_snippet(
                            summary_txt, orig_q_toks, max_chars=compact_max_chars,
                            doc_df=doc_df, doc_page_count=doc_page_count,
                        )
                        if is_multi_page and page_map and orig_q_toks:
                            span_p = [
                                (pno, str(page_map.get(pno, "") or ""))
                                for pno in range(n["start_index"], n["end_index"] + 1)
                                if page_map.get(pno, "")
                            ]
                            if span_p:
                                best_pno, best_raw = _bm25_rank_pages(
                                    span_p, orig_q_toks, orig_tokens=orig_q_set,
                                    doc_df=doc_df, doc_page_count=doc_page_count,
                                )[0]
                                q_snip = _query_centered_snippet(
                                    best_raw, orig_q_toks, max_chars=140,
                                    doc_df=doc_df, doc_page_count=doc_page_count,
                                )
                                if q_snip and q_snip[:24].lower() not in preview.lower():
                                    preview = f"{preview} | p.{best_pno}: {q_snip}"
                    elif page_map and orig_q_toks:
                        span_p = [
                            (pno, str(page_map.get(pno, "") or ""))
                            for pno in range(n["start_index"], n["end_index"] + 1)
                            if page_map.get(pno, "")
                        ]
                        if span_p:
                            _, best_raw = (
                                _bm25_rank_pages(
                                    span_p, orig_q_toks, orig_tokens=orig_q_set,
                                    doc_df=doc_df, doc_page_count=doc_page_count,
                                )[0]
                                if len(span_p) > 1
                                else span_p[0]
                            )
                            preview = _query_centered_snippet(
                                best_raw, orig_q_toks, max_chars=compact_max_chars,
                                doc_df=doc_df, doc_page_count=doc_page_count,
                            )
                    if not preview:
                        preview = _query_centered_snippet(
                            summary_txt, orig_q_toks, max_chars=compact_max_chars,
                            doc_df=doc_df, doc_page_count=doc_page_count,
                        )
                    if not preview and page_map:
                        raw_p = str(page_map.get(n["start_index"], "") or "")
                        preview = _query_centered_snippet(
                            raw_p, orig_q_toks, max_chars=compact_max_chars,
                            doc_df=doc_df, doc_page_count=doc_page_count,
                        )
                    lines.append(
                        f"  [{key}] {n['breadcrumb']} (pp.{n['start_index']}-{n['end_index']}): {preview}"
                    )

            if not node_lookup:
                return None

            outline = "\n".join(lines)[:outline_char_cap]
            multi_hint = (
                " Ensure you select nodes covering EACH company being compared."
                if len({d["symbol"] for d in docs}) >= 2
                else ""
            )
            prompt = (
                f"Query: {query}\n\n"
                f"Candidate Tree Nodes:\n{outline}\n\n"
                f"Select up to {max_nodes} node keys [D#:node_id] most likely to answer the query.{multi_hint}\n"
                'Return strict JSON only: {"node_keys": ["D0:0001"], "thinking": "concise 1-sentence reason"}'
            )

            raw: Optional[str] = None
            if use_groq:
                try:
                    from groq import Groq

                    if self._groq_client is None:
                        self._groq_client = Groq(api_key=self.groq_api_key, timeout=6.0)
                    extra_kwargs: Dict[str, Any] = {}
                    if "gpt-oss" in self.model.lower():
                        extra_kwargs["reasoning_effort"] = "low"
                    resp = self._groq_client.chat.completions.create(
                        model=self.model,
                        messages=[
                            {"role": "system", "content": "You are a PageIndex tree-navigation engine. Return valid JSON only."},
                            {"role": "user", "content": prompt},
                        ],
                        temperature=0.0,
                        max_tokens=700,
                        response_format={"type": "json_object"},
                        **extra_kwargs,
                    )
                    raw = (resp.choices[0].message.content or "").strip()
                except Exception as groq_exc:
                    msg_l = str(groq_exc).lower()
                    if "429" in msg_l or "rate limit" in msg_l or "rate_limit" in msg_l:
                        self._groq_blocked_until = time.monotonic() + 300.0
                    if use_gemini:
                        log.warning(f"[pageindex] Groq tree selection failed ({groq_exc}); falling back to Gemini {self.gemini_model}")
                    else:
                        raise

            if raw is None and use_gemini:
                raw = self._call_gemini_tree_select(prompt)
            if not raw:
                return None

            raw = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw.strip(), flags=re.I | re.S).strip()
            if not raw.startswith("{"):
                m_obj = re.search(r"\{.*\}", raw, flags=re.S)
                if m_obj:
                    raw = m_obj.group(0)
            parsed = json.loads(raw)
            keys = parsed.get("node_keys") or []
            chosen = [node_lookup[k] for k in keys if k in node_lookup][:max_nodes]
            if not chosen:
                return None
            return chosen, str(parsed.get("thinking") or "LLM tree reasoning")
        except Exception as exc:
            log.warning(f"[pageindex] LLM tree reasoning fallback to heuristic: {exc}")
            return None

    def _load_doc_pages(self, doc: Dict[str, Any]) -> Dict[int, str]:
        """Lazy-load page contents ONLY for a selected winning document."""
        pages_list: List[Dict[str, Any]] = []
        src_json = self.wiki_dir / "wiki" / "sources" / f"{doc['doc_name']}.json"
        if src_json.exists():
            try:
                pages_list = json.loads(src_json.read_text(encoding="utf-8"))
            except Exception:
                pages_list = []
        if not pages_list and self.db_path.exists():
            try:
                with contextlib.closing(sqlite3.connect(str(self.db_path))) as conn:
                    row = conn.execute(
                        "SELECT pages FROM documents WHERE doc_name = ?",
                        (doc["doc_name"],),
                    ).fetchone()
                if row and row[0]:
                    pages_list = json.loads(row[0])
            except Exception:
                pages_list = []
        return {int(p.get("page", i)): str(p.get("content", "")) for i, p in enumerate(pages_list, 1)}

    @staticmethod
    def _fuse_rrf_nodes(
        llm_nodes: Sequence[Dict[str, Any]],
        fts_candidates: Sequence[Dict[str, Any]],
        *,
        max_nodes: int,
        rrf_k: float = 4.0,
    ) -> List[Dict[str, Any]]:
        """Fuse Stage-2 LLM selections with Stage-1 FTS5 BM25 hits via RRF."""
        if not fts_candidates:
            return list(llm_nodes)
        llm_rank = {(n["doc_name"], n["node_id"]): idx for idx, n in enumerate(llm_nodes)}
        fts_rank: Dict[Tuple[str, str], int] = {}
        doc_cursor: Dict[str, int] = {}
        for n in fts_candidates:
            dn = n["doc_name"]
            rk = doc_cursor.get(dn, 0)
            fts_rank[(dn, n["node_id"])] = rk
            doc_cursor[dn] = rk + 1
        pool_by_key: Dict[Tuple[str, str], Dict[str, Any]] = {}
        for n in (*llm_nodes, *fts_candidates):
            pool_by_key.setdefault((n["doc_name"], n["node_id"]), n)
        fused_keys = sorted(
            pool_by_key.keys(),
            key=lambda k: (
                (1.0 / (rrf_k + llm_rank[k]) if k in llm_rank else 0.0)
                + (1.0 / (rrf_k + fts_rank[k]) if k in fts_rank else 0.0)
            ),
            reverse=True,
        )
        return [pool_by_key[k] for k in fused_keys[:max_nodes]]

    @staticmethod
    def _deprioritize_low_value_nodes(
        selected_nodes: Sequence[Dict[str, Any]],
    ) -> List[Dict[str, Any]]:
        """Move cover/header/moderator nodes behind substantive content nodes."""
        content_nodes = [
            n for n in selected_nodes
            if not any(tok in n["title"].lower() for tok in _LOW_VALUE_TITLE_TOKENS)
            and not (n["start_index"] <= 1 and n["end_index"] <= 2 and len(selected_nodes) > 1)
        ]
        if not content_nodes:
            return list(selected_nodes)
        low_val_nodes = [n for n in selected_nodes if n not in content_nodes]
        return content_nodes + low_val_nodes

    def _route_documents(
        self,
        query: str,
        *,
        symbol_filter: Optional[Sequence[str]] = None,
        doc_type: str = "both",
        year: Optional[int] = None,
        quarter: Optional[str] = None,
        allow_boilerplate: bool = False,
    ) -> List[Dict[str, Any]]:
        """Stage 0: Deterministic metadata & period routing with multi-company & empty-filter fallbacks."""
        fiscal_years, quarters, is_historical = _extract_query_period_filters(
            query, explicit_year=year, explicit_quarter=quarter
        )
        recency_limits: Optional[Dict[str, int]] = None
        if not fiscal_years and not quarters and not is_historical:
            recency_limits = {"annual_report": 1, "concall": 3}

        global_doc_names: Optional[List[str]] = None
        if not symbol_filter:
            global_doc_names = self._fts_global_doc_names(
                query,
                doc_type_filter=doc_type,
                fiscal_years=fiscal_years or None,
                quarters=quarters or None,
                allow_boilerplate=allow_boilerplate,
                max_docs=4,
            )

        # When a query explicitly asks for both an Annual Report / audited FY figures and a
        # quarterly concall (e.g. "FY26 Annual Report vs Q2 FY27"), do not let the quarter
        # filter silently drop Annual Reports (whose quarter column is 'FY').
        mentions_annual_report = bool(
            re.search(r"\b(?:annual\s+reports?|fy\s*\d{2,4}\s*ar|audited)\b", query, re.I)
        )
        include_ar_on_quarter = bool(quarters and doc_type == "both" and mentions_annual_report)

        docs = self._load_matching_docs(
            symbol_filter,
            doc_type_filter=doc_type,
            fiscal_years=fiscal_years or None,
            quarters=quarters or None,
            include_annual_reports_on_quarter=include_ar_on_quarter,
            recency_limits=recency_limits if symbol_filter else None,
            doc_names=global_doc_names or None,
            limit=20 if (not symbol_filter and not global_doc_names) else None,
        )
        # In multi-company comparisons, a period mentioned for Company A (e.g. "2026 Annual Report")
        # must not silently drop Company B when Company B only has filings from another FY/quarter.
        if symbol_filter and (fiscal_years or quarters) and len({s.upper() for s in symbol_filter if s}) >= 2:
            loaded_syms = {d["symbol"].upper() for d in docs}
            missing_syms = [
                s.upper() for s in dict.fromkeys(symbol_filter)
                if s and s.upper() not in loaded_syms
            ]
            if missing_syms:
                extra_docs = self._load_matching_docs(
                    missing_syms,
                    doc_type_filter=doc_type,
                    recency_limits={"annual_report": 1, "concall": 3},
                )
                seen_dn = {d["doc_name"] for d in docs}
                docs.extend(ed for ed in extra_docs if ed["doc_name"] not in seen_dn)

        # Graceful fallback if strict year/quarter filter matched no ingested docs.
        if not docs and (fiscal_years or quarters):
            docs = self._load_fallback_documents(
                query,
                symbol_filter=symbol_filter,
                doc_type=doc_type,
                allow_boilerplate=allow_boilerplate,
            )
        return docs

    def _load_fallback_documents(
        self,
        query: str,
        *,
        symbol_filter: Optional[Sequence[str]] = None,
        doc_type: str = "both",
        allow_boilerplate: bool = False,
    ) -> List[Dict[str, Any]]:
        """Reload matching docs without strict fiscal-year/quarter filters."""
        fallback_doc_names: Optional[List[str]] = None
        if not symbol_filter:
            fallback_doc_names = self._fts_global_doc_names(
                query,
                doc_type_filter=doc_type,
                allow_boilerplate=allow_boilerplate,
                max_docs=4,
            )
        return self._load_matching_docs(
            symbol_filter,
            doc_type_filter=doc_type,
            recency_limits={"annual_report": 1, "concall": 3} if symbol_filter else None,
            doc_names=fallback_doc_names or None,
            limit=20 if (not symbol_filter and not fallback_doc_names) else None,
        )

    def _select_candidates(
        self,
        query: str,
        docs: Sequence[Dict[str, Any]],
        all_nodes: Sequence[Dict[str, Any]],
        *,
        symbol_filter: Optional[Sequence[str]] = None,
        q_toks_list: Sequence[str] = (),
        allow_boilerplate: bool = False,
    ) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]], List[str], bool, bool]:
        """Stage 1: Size-adaptive leaf candidate selection.

        - Compact trees (<= ``full_outline_leaf_cap`` non-boilerplate leaves, e.g. concalls/PPTs):
          expose the FULL leaf outline to Stage-2 (zero FTS5 blind spot).
        - Large trees (> ``full_outline_leaf_cap`` leaves, e.g. 500-700 pp annual reports):
          fuse SQLite FTS5 BM25 hits with local ``all-MiniLM-L6-v2`` dense hits via RRF.
        """
        doc_symbols = list(dict.fromkeys(d["symbol"] for d in docs))
        is_multi_company = bool(symbol_filter and len(doc_symbols) >= 2)
        frame_tokens = self._dynamic_framing_tokens(docs, symbol_filter=symbol_filter)
        per_doc_fts_cap = max(28, 72 // max(1, len(docs))) if is_multi_company else 36
        per_doc_hits: List[List[Dict[str, Any]]] = []
        selected_by_doc: List[List[Dict[str, Any]]] = []

        for d in docs:
            d_name = d["doc_name"]
            raw_leaves = self._get_leaf_nodes(d)
            non_bp_leaves = [
                n for n in raw_leaves
                if allow_boilerplate or not _is_boilerplate_node(n["title"], n["breadcrumb"])
            ] or raw_leaves
            leaf_by_id = {str(n["node_id"]): n for n in non_bp_leaves}

            # Always query leaves_only=True so parent containers never shadow their own children.
            leaf_bm25 = self._fts_select_nodes(
                query,
                [d],
                allow_boilerplate=allow_boilerplate,
                max_candidates=per_doc_fts_cap,
                leaves_only=True,
                exclude_tokens=frame_tokens,
            )
            per_doc_hits.append(leaf_bm25)

            if len(non_bp_leaves) <= self.full_outline_leaf_cap:
                # Full outline mode: show every leaf node of this doc to Stage-2!
                selected_by_doc.append(non_bp_leaves)
                continue

            # Large AR tree (> full_outline_leaf_cap leaves): hybrid BM25 + local dense RRF
            dense_ids: List[str] = []
            if self._embed_index is not None:
                try:
                    if self._embed_index.ensure_doc(d_name, str(d.get("file_hash") or ""), non_bp_leaves):
                        dense_ids = [
                            nid for nid, _ in self._embed_index.search_doc(query, d_name, top_k=per_doc_fts_cap)
                            if nid in leaf_by_id
                        ]
                except Exception as exc:
                    log.debug(f"[pageindex] Dense search skipped for {d_name}: {exc}")

            bm25_ids = [str(n["node_id"]) for n in leaf_bm25 if str(n["node_id"]) in leaf_by_id]
            if dense_ids or bm25_ids:
                rrf_scores: Dict[str, float] = {}
                rrf_k = 30.0
                for rk, nid in enumerate(bm25_ids):
                    rrf_scores[nid] = rrf_scores.get(nid, 0.0) + 1.0 / (rrf_k + rk)
                for rk, nid in enumerate(dense_ids):
                    rrf_scores[nid] = rrf_scores.get(nid, 0.0) + 1.0 / (rrf_k + rk)
                ordered_ids = sorted(rrf_scores.keys(), key=lambda x: rrf_scores[x], reverse=True)
                doc_cands = [leaf_by_id[nid] for nid in ordered_ids[: max(32, per_doc_fts_cap)]]
                selected_by_doc.append(doc_cands)
            else:
                selected_by_doc.append(non_bp_leaves[: max(32, per_doc_fts_cap)])

        # Interleave FTS hits round-robin across docs for fair per-doc BM25 ranking
        fts_candidates: List[Dict[str, Any]] = []
        seen_fts_k: Set[Tuple[str, str]] = set()
        max_fts_len = max((len(lst) for lst in per_doc_hits), default=0)
        for r_idx in range(max_fts_len):
            for lst in per_doc_hits:
                if r_idx < len(lst):
                    n = lst[r_idx]
                    nk = (n["doc_name"], n["node_id"])
                    if nk not in seen_fts_k:
                        seen_fts_k.add(nk)
                        fts_candidates.append(n)

        candidate_nodes: List[Dict[str, Any]] = []
        seen_cand_k: Set[Tuple[str, str]] = set()
        for doc_cands in selected_by_doc:
            for n in doc_cands:
                nk = (n["doc_name"], n["node_id"])
                if nk not in seen_cand_k:
                    seen_cand_k.add(nk)
                    candidate_nodes.append(n)
        if not candidate_nodes:
            candidate_nodes = list(all_nodes)

        is_overview = bool(set(q_toks_list) & _OVERVIEW_QUERY_TOKENS) or is_multi_company
        return candidate_nodes, fts_candidates, doc_symbols, is_multi_company, is_overview

    def _balance_multi_company_nodes(
        self,
        selected_nodes: Sequence[Dict[str, Any]],
        candidate_nodes: Sequence[Dict[str, Any]],
        docs: Sequence[Dict[str, Any]],
        doc_by_name: Dict[str, Dict[str, Any]],
        doc_symbols: Sequence[str],
        *,
        allow_boilerplate: bool = False,
    ) -> List[Dict[str, Any]]:
        """Ensure every matched (symbol, filing_type) has representation and >=2 nodes per symbol."""
        balanced = list(selected_nodes)
        selected_keys = {(n["doc_name"], n["node_id"]) for n in balanced}

        # Guarantee at least 1 node per loaded document (PPT + Transcript + AR + split parts)
        # when the routed doc set is compact (<=10 docs); otherwise guarantee per filing_type.
        if len(docs) <= 10:
            for d in docs:
                d_name = d["doc_name"]
                if any(n["doc_name"] == d_name for n in balanced):
                    continue
                d_cands = [n for n in candidate_nodes if n["doc_name"] == d_name]
                if not d_cands:
                    d_cands = [
                        n for n in self._get_flat_nodes(d)
                        if allow_boilerplate or not _is_boilerplate_node(n["title"], n["breadcrumb"])
                    ]
                for cand in d_cands:
                    ck = (cand["doc_name"], cand["node_id"])
                    if ck not in selected_keys:
                        balanced.append(cand)
                        selected_keys.add(ck)
                        break
        else:
            for sym in doc_symbols:
                sym_ftypes = list(dict.fromkeys(d.get("doc_type", "") for d in docs if d["symbol"] == sym))
                for ftype in sym_ftypes:
                    has_ft = any(
                        doc_by_name[n["doc_name"]]["symbol"] == sym
                        and doc_by_name[n["doc_name"]].get("doc_type", "") == ftype
                        for n in balanced
                    )
                    if has_ft:
                        continue
                    ft_cands = [
                        n for n in candidate_nodes
                        if doc_by_name[n["doc_name"]]["symbol"] == sym
                        and doc_by_name[n["doc_name"]].get("doc_type", "") == ftype
                    ]
                    if not ft_cands:
                        ft_cands = [
                            n for d in docs if d["symbol"] == sym and d.get("doc_type", "") == ftype
                            for n in self._get_flat_nodes(d)
                            if allow_boilerplate or not _is_boilerplate_node(n["title"], n["breadcrumb"])
                        ]
                    for cand in ft_cands:
                        ck = (cand["doc_name"], cand["node_id"])
                        if ck not in selected_keys:
                            balanced.append(cand)
                            selected_keys.add(ck)
                            break

        for sym in doc_symbols:
            sym_sel = [n for n in balanced if doc_by_name[n["doc_name"]]["symbol"] == sym]
            if len(sym_sel) < 2:
                sym_cands = [n for n in candidate_nodes if doc_by_name[n["doc_name"]]["symbol"] == sym]
                if not sym_cands:
                    sym_cands = [
                        n for d in docs if d["symbol"] == sym
                        for n in self._get_flat_nodes(d)
                        if allow_boilerplate or not _is_boilerplate_node(n["title"], n["breadcrumb"])
                    ]
                for cand in sym_cands:
                    ck = (cand["doc_name"], cand["node_id"])
                    if ck not in selected_keys:
                        balanced.append(cand)
                        selected_keys.add(ck)
                        sym_sel.append(cand)
                        if len(sym_sel) >= 2:
                            break

        by_sym_nodes: Dict[str, List[Dict[str, Any]]] = {sym: [] for sym in doc_symbols}
        for n in balanced:
            by_sym_nodes.setdefault(doc_by_name[n["doc_name"]]["symbol"], []).append(n)
        interleaved: List[Dict[str, Any]] = []
        while any(by_sym_nodes.values()):
            for sym in doc_symbols:
                bucket = by_sym_nodes.get(sym)
                if bucket:
                    interleaved.append(bucket.pop(0))
        return interleaved

    def _rank_and_select_nodes(
        self,
        query: str,
        docs: Sequence[Dict[str, Any]],
        doc_by_name: Dict[str, Dict[str, Any]],
        candidate_nodes: Sequence[Dict[str, Any]],
        fts_candidates: Sequence[Dict[str, Any]],
        doc_symbols: Sequence[str],
        *,
        is_multi_company: bool = False,
        is_overview: bool = False,
        allow_boilerplate: bool = False,
        use_llm: bool = True,
        pages_cache: Optional[Dict[str, Dict[int, str]]] = None,
    ) -> Tuple[List[Dict[str, Any]], str, str]:
        """Stage 2: LLM tree reasoning fused with FTS5 via RRF, with heuristic fallback and balancing."""
        target_max_nodes = (
            max(8, min(14, max(len(doc_symbols) * 4, len(docs) * 3)))
            if is_multi_company
            else (min(10, max(6, len(docs) * 4)) if len(docs) >= 2 else (5 if is_overview else 4))
        )
        needs_llm_reasoning = use_llm and (len(candidate_nodes) >= 2 or is_overview)
        llm_res = (
            self._llm_select(
                query,
                docs,
                candidate_nodes,
                max_nodes=target_max_nodes,
                pages_cache=pages_cache if pages_cache is not None else {},
            )
            if needs_llm_reasoning
            else None
        )
        if llm_res:
            llm_nodes, thinking = llm_res
            mode = "llm_tree"
            selected_nodes = self._fuse_rrf_nodes(
                llm_nodes,
                fts_candidates,
                max_nodes=max(target_max_nodes, 6),
            )
        elif fts_candidates and not is_overview:
            selected_nodes = list(fts_candidates[:max(target_max_nodes, 6)])
            titles = ", ".join(f"{n['node_id']}:{n['title']}" for n in selected_nodes)
            thinking = f"FTS5 BM25 tree match selected [{titles}]"
            mode = "heuristic_tree"
        else:
            # Score using each node's BM25 rank *within its own document* so later docs
            # are not penalized by concatenation order across companies/filings.
            fts_ranks: Dict[Tuple[str, str], int] = {}
            doc_rank_cursor: Dict[str, int] = {}
            for n in fts_candidates:
                dn = n["doc_name"]
                rk = doc_rank_cursor.get(dn, 0)
                fts_ranks[(dn, n["node_id"])] = rk
                doc_rank_cursor[dn] = rk + 1
            selected_nodes, thinking = self._heuristic_select(
                query, candidate_nodes, max_nodes=max(target_max_nodes, 6), fts_ranks=fts_ranks
            )
            mode = "heuristic_tree"

        if is_multi_company or len(docs) >= 2:
            selected_nodes = self._balance_multi_company_nodes(
                selected_nodes,
                candidate_nodes,
                docs,
                doc_by_name,
                doc_symbols,
                allow_boilerplate=allow_boilerplate,
            )

        selected_nodes = self._deprioritize_low_value_nodes(selected_nodes)
        return selected_nodes, thinking, mode

    def _build_ranked_chunks(
        self,
        query: str,
        selected_nodes: Sequence[Dict[str, Any]],
        doc_by_name: Dict[str, Dict[str, Any]],
        fts_candidates: Sequence[Dict[str, Any]],
        doc_symbols: Sequence[str],
        *,
        q_toks_list: Sequence[str] = (),
        top_k: int = 6,
        is_multi_company: bool = False,
        pages_cache: Optional[Dict[str, Dict[int, str]]] = None,
    ) -> List[RetrievedChunk]:
        """Stage 3: Rank pages inside winning nodes, interleave across nodes, and backfill from FTS."""
        cache = pages_cache if pages_cache is not None else {}
        chunks: List[RetrievedChunk] = []
        seen_pages: Set[Tuple[str, int]] = set()
        raw_q_tokens = _extract_orig_tokens(query, stopwords=self._STOPWORDS)
        frame_tokens = self._dynamic_framing_tokens(list(doc_by_name.values()))
        excl_stems = {_bm25_light_stem(t) for t in frame_tokens}
        orig_q_tokens = [
            t for t in raw_q_tokens
            if t not in frame_tokens
            and _bm25_light_stem(t) not in excl_stems
            and not re.fullmatch(r"fy\d{2,4}|20\d{2}|q[1-4]|h[12]", t)
        ] or raw_q_tokens
        orig_q_set = set(orig_q_tokens)
        expanded_q_tokens = orig_q_tokens or list(q_toks_list)
        prefer_numeric = bool(_NUMERIC_QUERY_RE.search(query or ""))
        is_multi_doc = len(doc_by_name) >= 2

        if len(selected_nodes) == 1:
            per_node_limit = min(max(3, top_k), 6)
        else:
            per_node_limit = 2 if (len(selected_nodes) >= 3 and top_k >= 6) else 3
        per_sym_chunk_cap = (
            max(2, (top_k + len(doc_symbols) - 1) // len(doc_symbols))
            if is_multi_company
            else top_k
        )
        sym_chunk_counts: Dict[str, int] = {}

        def _make_chunk(node: Dict[str, Any], doc: Dict[str, Any], pno: int, raw_txt: str, score: float, total_pages: int) -> RetrievedChunk:
            clean_txt = _strip_image_markdown(raw_txt)
            marker = "[VERIFIED VISUAL TRANSCRIPTION]"
            if marker in clean_txt and len(clean_txt) > CHUNK_TEXT_LIMIT:
                # Preserve verified table/chart transcription verbatim ahead of raw garbled text.
                before, after = clean_txt.split(marker, 1)
                vis_block = f"{marker}{after}"[: CHUNK_TEXT_LIMIT - 400]
                rem = max(0, CHUNK_TEXT_LIMIT - len(vis_block) - 2)
                body_txt = f"{vis_block}\n\n{before[:rem]}" if rem > 0 else vis_block
            else:
                body_txt = clean_txt[:CHUNK_TEXT_LIMIT]
            return RetrievedChunk(
                text=f"{node['breadcrumb']} (Page {pno})\n{body_txt}",
                section=node["doc_name"],
                symbol=doc["symbol"],
                year=doc["year"],
                doc_type=doc["doc_type"],
                page_start=pno,
                section_type=classify_section(f"{node['breadcrumb']} {body_txt[:400]}", node["doc_name"]),
                importance_score=round(score, 3),
                heading=node["breadcrumb"],
                doc_id=str(doc.get("doc_id") or ""),
                total_pages=total_pages,
            )

        # Precompute ranked pages per selected node so we interleave 1st-best page across nodes
        # before taking 2nd/3rd pages (prevents one node from crowding out other winning nodes/docs).
        node_ranked_pages: List[Tuple[int, Dict[str, Any], Dict[str, Any], int, List[Tuple[int, str]]]] = []
        for node_rank, node in enumerate(selected_nodes):
            d_name = node["doc_name"]
            doc = doc_by_name[d_name]
            if d_name not in cache:
                cache[d_name] = self._load_doc_pages(doc)
            page_map = cache[d_name]
            doc_total_pages = max(page_map.keys(), default=0)
            doc_df, doc_page_count = (
                self._get_doc_page_df(doc, page_map) if page_map else ({}, 0)
            )
            node_limit = (
                max(per_node_limit, 3)
                if (doc.get("doc_type") == "annual_report" and top_k >= 10)
                else per_node_limit
            )

            span_pages = [
                (pno, page_map.get(pno, ""))
                for pno in range(node["start_index"], max(node["start_index"], node["end_index"]) + 1)
                if _strip_image_markdown(page_map.get(pno, "")).strip()
            ]
            # Avoid cover/transmittal pages when substantive alternatives exist in the node
            non_lv = [
                (pno, raw) for pno, raw in span_pages
                if not _is_low_value_page(pno, _strip_image_markdown(raw)) and (pno > 1 or len(span_pages) == 1)
            ]
            if non_lv:
                span_pages = non_lv
            if len(span_pages) > 1:
                span_pages = _bm25_rank_pages(
                    span_pages,
                    expanded_q_tokens,
                    orig_tokens=orig_q_set,
                    prefer_numeric=prefer_numeric,
                    doc_df=doc_df,
                    doc_page_count=doc_page_count,
                )[:node_limit]
            # For concall/transcript Q&A pages ending on a question, pair the immediate next
            # answer page so split Q&A exchanges (e.g. Q on p.4, numeric A on p.5) stay together.
            if doc.get("doc_type") == "concall" and span_pages:
                expanded_span: List[Tuple[int, str]] = []
                in_span = {p for p, _ in span_pages}
                for pno, raw in span_pages:
                    expanded_span.append((pno, raw))
                    clean_tail = _strip_image_markdown(raw)[-650:]
                    nxt = pno + 1
                    if (
                        nxt not in in_span
                        and nxt in page_map
                        and _QA_FOLLOWUP_RE.search(clean_tail)
                        and _strip_image_markdown(page_map[nxt]).strip()
                    ):
                        expanded_span.append((nxt, page_map[nxt]))
                        in_span.add(nxt)
                span_pages = expanded_span[: node_limit + 1]
            node_ranked_pages.append((node_rank, node, doc, doc_total_pages, span_pages))

        # Pass 1: In multi-company or multi-part doc queries, guarantee 1 substantive chunk
        # per (symbol, doc_name) before filling remaining slots (prevents part2 from starving part1,
        # or PPTs from starving Transcripts / ARs).
        if is_multi_company or is_multi_doc:
            covered_sym_doc: Set[Tuple[str, str]] = set()
            for node_rank, node, doc, doc_total_pages, span_pages in node_ranked_pages:
                if len(chunks) >= top_k or not span_pages:
                    break
                n_sym = doc["symbol"]
                d_name = node["doc_name"]
                doc_key = (n_sym, d_name)
                if doc_key in covered_sym_doc or sym_chunk_counts.get(n_sym, 0) >= per_sym_chunk_cap:
                    continue
                pno, txt = span_pages[0]
                if (d_name, pno) in seen_pages:
                    continue
                seen_pages.add((d_name, pno))
                covered_sym_doc.add(doc_key)
                sym_chunk_counts[n_sym] = sym_chunk_counts.get(n_sym, 0) + 1
                chunks.append(_make_chunk(node, doc, pno, txt, 18.0 - (node_rank * 1.5), doc_total_pages))

        max_offsets = max((len(sp) for *_, sp in node_ranked_pages), default=0)
        for p_offset in range(max_offsets):
            if len(chunks) >= top_k:
                break
            for node_rank, node, doc, doc_total_pages, span_pages in node_ranked_pages:
                if p_offset >= len(span_pages):
                    continue
                d_name = node["doc_name"]
                n_sym = doc["symbol"]
                if is_multi_company and sym_chunk_counts.get(n_sym, 0) >= per_sym_chunk_cap:
                    continue
                pno, txt = span_pages[p_offset]
                if (d_name, pno) not in seen_pages:
                    seen_pages.add((d_name, pno))
                    sym_chunk_counts[n_sym] = sym_chunk_counts.get(n_sym, 0) + 1
                    base_score = 18.0 - (node_rank * 1.5)
                    chunks.append(_make_chunk(node, doc, pno, txt, base_score - p_offset * 0.2, doc_total_pages))
                    if len(chunks) >= top_k:
                        break
                # For compact <=2-page selected nodes (e.g. a 2-page commentary or split Q&A),
                # emit the companion page alongside the winner so key metrics aren't dropped
                # behind lower-ranked nodes exhausting the per-company chunk cap first.
                node_span = int(node["end_index"]) - int(node["start_index"]) + 1
                if p_offset == 0 and node_span == 2 and len(span_pages) >= 2:
                    if not (is_multi_company and sym_chunk_counts.get(n_sym, 0) >= per_sym_chunk_cap):
                        pno2, txt2 = span_pages[1]
                        if (d_name, pno2) not in seen_pages:
                            seen_pages.add((d_name, pno2))
                            sym_chunk_counts[n_sym] = sym_chunk_counts.get(n_sym, 0) + 1
                            base_score = 18.0 - (node_rank * 1.5)
                            chunks.append(_make_chunk(node, doc, pno2, txt2, base_score - 0.15, doc_total_pages))
                            if len(chunks) >= top_k:
                                break

        if len(chunks) < top_k and fts_candidates:
            sel_keys = {(n["doc_name"], n["node_id"]) for n in selected_nodes}
            for extra_n in fts_candidates:
                if len(chunks) >= top_k:
                    break
                ek = (extra_n["doc_name"], extra_n["node_id"])
                if ek in sel_keys:
                    continue
                d_name = extra_n["doc_name"]
                doc = doc_by_name[d_name]
                n_sym = doc["symbol"]
                if is_multi_company and sym_chunk_counts.get(n_sym, 0) >= per_sym_chunk_cap:
                    continue
                if d_name not in cache:
                    cache[d_name] = self._load_doc_pages(doc)
                page_map = cache[d_name]
                span_pages = [
                    (pno, page_map.get(pno, ""))
                    for pno in range(extra_n["start_index"], extra_n["end_index"] + 1)
                    if _strip_image_markdown(page_map.get(pno, "")).strip()
                ]
                non_lv = [
                    (pno, raw) for pno, raw in span_pages
                    if not _is_low_value_page(pno, _strip_image_markdown(raw)) and (pno > 1 or len(span_pages) == 1)
                ]
                if non_lv:
                    span_pages = non_lv
                if len(span_pages) > 1:
                    span_pages = _bm25_rank_pages(
                        span_pages,
                        expanded_q_tokens,
                        orig_tokens=orig_q_set,
                        prefer_numeric=prefer_numeric,
                    )[:1]
                for pno, txt in span_pages:
                    if (d_name, pno) in seen_pages:
                        continue
                    seen_pages.add((d_name, pno))
                    sym_chunk_counts[n_sym] = sym_chunk_counts.get(n_sym, 0) + 1
                    chunks.append(
                        _make_chunk(extra_n, doc, pno, txt, 8.0, max(page_map.keys(), default=0))
                    )
                    if len(chunks) >= top_k:
                        break
        return chunks

    def retrieve(
        self,
        query: str,
        *,
        symbol_filter: Optional[Sequence[str]] = None,
        doc_type: str = "both",
        top_k: int = 6,
        use_llm: bool = True,
        year: Optional[int] = None,
        quarter: Optional[str] = None,
    ) -> TreeReasoningResult:
        if not query.strip() or not self.db_path.exists():
            return TreeReasoningResult()

        q_toks_list = _tokenize_words(re.sub(r"[_/]+", " ", query))
        allow_boilerplate = bool(set(q_toks_list) & _BOILERPLATE_QUERY_TOKENS)

        # Stage 0: Deterministic metadata & period routing (+ fallbacks)
        docs = self._route_documents(
            query,
            symbol_filter=symbol_filter,
            doc_type=doc_type,
            year=year,
            quarter=quarter,
            allow_boilerplate=allow_boilerplate,
        )
        if not docs:
            return TreeReasoningResult()

        doc_by_name = {d["doc_name"]: d for d in docs}
        all_nodes: List[Dict[str, Any]] = []
        for d in docs:
            all_nodes.extend(self._get_flat_nodes(d))
        if not all_nodes:
            return TreeReasoningResult()

        # Stage 1: FTS5 BM25 candidate selection (+ structural blending)
        candidate_nodes, fts_candidates, doc_symbols, is_multi_company, is_overview = (
            self._select_candidates(
                query,
                docs,
                all_nodes,
                symbol_filter=symbol_filter,
                q_toks_list=q_toks_list,
                allow_boilerplate=allow_boilerplate,
            )
        )

        pages_cache: Dict[str, Dict[int, str]] = {}

        # Stage 2: LLM tree reasoning / RRF fusion / heuristic fallback / balancing
        selected_nodes, thinking, mode = self._rank_and_select_nodes(
            query,
            docs,
            doc_by_name,
            candidate_nodes,
            fts_candidates,
            doc_symbols,
            is_multi_company=is_multi_company,
            is_overview=is_overview,
            allow_boilerplate=allow_boilerplate,
            use_llm=use_llm,
            pages_cache=pages_cache,
        )

        # Stage 3: Page ranking, interleaving & FTS backfill
        chunks = self._build_ranked_chunks(
            query,
            selected_nodes,
            doc_by_name,
            fts_candidates,
            doc_symbols,
            q_toks_list=q_toks_list,
            top_k=top_k,
            is_multi_company=is_multi_company,
            pages_cache=pages_cache,
        )

        # Stage 3.5: Single cost-capped sufficiency/backtrack retry (PageIndex loop, max 1 call)
        if use_llm and self.enable_backtrack and mode == "llm_tree" and chunks:
            extra_nodes = self._backtrack_missing_nodes(
                query,
                docs,
                candidate_nodes,
                selected_nodes,
                chunks,
                max_extra=4 if len(docs) >= 2 else 3,
                fts_candidates=fts_candidates,
                pages_cache=pages_cache,
            )
            if extra_nodes:
                existing_keys = {(n["doc_name"], n["node_id"]) for n in selected_nodes}
                added = [n for n in extra_nodes if (n["doc_name"], n["node_id"]) not in existing_keys]
                if added:
                    # Insert backtracked nodes near the front so they win chunk slots inside top_k
                    # (right after the top anchor per symbol).
                    anchor_count = min(len(doc_symbols), len(selected_nodes))
                    selected_nodes = list(selected_nodes[:anchor_count]) + added + list(selected_nodes[anchor_count:])
                    chunks = self._build_ranked_chunks(
                        query,
                        selected_nodes,
                        doc_by_name,
                        fts_candidates,
                        doc_symbols,
                        q_toks_list=q_toks_list,
                        top_k=top_k,
                        is_multi_company=is_multi_company,
                        pages_cache=pages_cache,
                    )
                    thinking = f"{thinking} | backtrack:+{[n['node_id'] for n in added]}"

        log.info(
            f"[pageindex] mode={mode} | docs={len(docs)} | nodes={[n['node_id'] for n in selected_nodes]} "
            f"| chunks={len(chunks)} | thinking={thinking[:140]!r}"
        )
        return TreeReasoningResult(
            chunks=chunks,
            thinking=thinking,
            selected_nodes=selected_nodes,
            mode=mode,
        )

    def _backtrack_missing_nodes(
        self,
        query: str,
        docs: Sequence[Dict[str, Any]],
        candidate_nodes: Sequence[Dict[str, Any]],
        selected_nodes: Sequence[Dict[str, Any]],
        chunks: Sequence[RetrievedChunk],
        *,
        max_extra: int = 3,
        fts_candidates: Sequence[Dict[str, Any]] = (),
        pages_cache: Optional[Dict[str, Dict[int, str]]] = None,
    ) -> List[Dict[str, Any]]:
        """Run at most 1 lightweight sufficiency check to rescue missed sibling/neighbor pages."""
        prefer_gemini = self.llm_provider == "gemini"
        if not (self.gemini_api_key and (prefer_gemini or self.llm_provider == "auto")):
            return []
        wants_standalone = "standalone" in (query or "").lower()
        sel_keys = {(n["doc_name"], n["node_id"]) for n in selected_nodes}
        # Rank remaining candidates by FTS relevance (so buried hits rise into the backtrack window)
        # and exclude Standalone leaves unless explicitly requested.
        fts_order = {(n["doc_name"], n["node_id"]): idx for idx, n in enumerate(fts_candidates)}
        remaining = [
            n for n in candidate_nodes
            if (n["doc_name"], n["node_id"]) not in sel_keys
            and (wants_standalone or "standalone" not in str(n.get("title") or "").lower())
        ]
        if not remaining:
            return []
        remaining.sort(key=lambda n: fts_order.get((n["doc_name"], n["node_id"]), 9999))

        doc_idx_by_name = {d["doc_name"]: idx for idx, d in enumerate(docs)}
        doc_by_name = {d["doc_name"]: d for d in docs}
        local_pages = pages_cache if pages_cache is not None else {}
        frame_tokens = self._dynamic_framing_tokens(docs)
        raw_q_toks = _extract_orig_tokens(query, stopwords=self._STOPWORDS)
        excl_stems = {_bm25_light_stem(t) for t in frame_tokens}
        orig_q_toks = [
            t for t in raw_q_toks
            if t not in frame_tokens
            and _bm25_light_stem(t) not in excl_stems
            and not re.fullmatch(r"fy\d{2,4}|20\d{2}|q[1-4]|h[12]", t)
        ] or raw_q_toks
        orig_q_set = set(orig_q_toks)

        retrieved_lines = [
            f"- {c.symbol} {c.section} p.{c.page_start}: "
            + re.sub(r"\s+", " ", c.text)[:160]
            for c in chunks[:18]
        ]
        retrieved_summary = "\n".join(retrieved_lines)
        rem_lookup: Dict[str, Dict[str, Any]] = {}
        rem_lines: List[str] = []
        # Cap remaining leaves evenly across docs so backtrack prompt stays small & fast
        by_doc: Dict[str, List[Dict[str, Any]]] = {}
        for n in remaining:
            by_doc.setdefault(n["doc_name"], []).append(n)
        per_doc_rem = max(8, 48 // max(1, len(by_doc)))
        for dn, nlist in by_doc.items():
            d_idx = doc_idx_by_name.get(dn)
            doc = doc_by_name.get(dn)
            if d_idx is None or doc is None:
                continue
            if dn not in local_pages:
                local_pages[dn] = self._load_doc_pages(doc)
            page_map = local_pages.get(dn, {})
            doc_df, doc_page_count = (
                self._get_doc_page_df(doc, page_map) if page_map else ({}, 0)
            )
            for n in nlist[:per_doc_rem]:
                key = f"D{d_idx}:{n['node_id']}"
                rem_lookup[key] = n
                summ = re.sub(r"\s+", " ", str(n.get("summary") or "")).strip()[:120]
                if int(n["end_index"]) > int(n["start_index"]) and page_map and orig_q_toks:
                    span_p = [
                        (pno, str(page_map.get(pno, "") or ""))
                        for pno in range(n["start_index"], max(n["start_index"], n["end_index"]) + 1)
                        if page_map.get(pno, "")
                    ]
                    if span_p:
                        best_pno, best_raw = _bm25_rank_pages(
                            span_p, orig_q_toks, orig_tokens=orig_q_set,
                            doc_df=doc_df, doc_page_count=doc_page_count,
                        )[0]
                        q_snip = _query_centered_snippet(
                            best_raw, orig_q_toks, max_chars=120,
                            doc_df=doc_df, doc_page_count=doc_page_count,
                        )
                        if q_snip and q_snip[:24].lower() not in summ.lower():
                            summ = f"{summ} | p.{best_pno}: {q_snip}"
                rem_lines.append(f"[{key}] {dn} (pp.{n['start_index']}-{n['end_index']}) {n['title']}: {summ}")

        if not rem_lines:
            return []

        prompt = (
            f"Query: {query}\n\n"
            f"Already Retrieved Pages:\n{retrieved_summary}\n\n"
            f"Remaining Unselected Tree Leaves:\n" + "\n".join(rem_lines)[:16000] + "\n\n"
            f"Check if ANY critical fact, table, metric, guidance, or entity requested in the Query is clearly missing "
            f"from the Already Retrieved Pages and appears to be in the Remaining Unselected Tree Leaves.\n"
            f"Prefer Consolidated disclosures over Standalone unless Standalone was asked.\n"
            f"If already sufficient, return {{\"missing_keys\": []}}.\n"
            f"Otherwise select up to {max_extra} keys: {{\"missing_keys\": [\"D0:0001\"], \"reason\": \"...\"}}"
        )
        try:
            raw = self._call_gemini_tree_select(prompt)
            if not raw:
                return []
            raw = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw.strip(), flags=re.I | re.S).strip()
            if not raw.startswith("{"):
                m_obj = re.search(r"\{.*\}", raw, flags=re.S)
                if m_obj:
                    raw = m_obj.group(0)
            parsed = json.loads(raw)
            keys = parsed.get("missing_keys") or []
            return [rem_lookup[k] for k in keys if k in rem_lookup][:max_extra]
        except Exception as exc:
            log.debug(f"[pageindex] Backtrack check skipped: {exc}")
            return []
