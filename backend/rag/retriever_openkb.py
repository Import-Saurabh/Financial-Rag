"""Vectorless PageIndex adapter and OpenKB metadata utilities.

All hybrid BM25/dense vector embeddings (SentenceTransformer / embeddings.npy)
have been removed in favor of pure PageIndex hierarchical tree reasoning.
"""

from __future__ import annotations

import logging
import re
import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

log = logging.getLogger(__name__)

_TOKEN_RE = re.compile(r"[a-z0-9]+")
_YEAR_RE = re.compile(r"(?i)(?:fy\s*(?:20)?(\d{2})|(?<![0-9])(20\d{2})(?![0-9]))")
_PAGE_RE = re.compile(r"(?i)pages?\s*(\d+)")
_SYMBOL_TAG_RE = re.compile(r"\[SYMBOL:\s*([A-Za-z0-9_-]+)\]")
_YAML_SYMBOL_RE = re.compile(r'(?mi)^symbol:\s*["\']?([A-Za-z0-9_&-]+)["\']?\s*$')
_PREFIX_SYM_RE = re.compile(r"^([A-Z0-9&\-]{2,15})_")

_SYNONYMS: Dict[str, List[str]] = {
    "business":    ["operations", "company", "segment", "products", "services", "overview", "manufacturing", "portfolio"],
    "customer":    ["client", "buyer", "end-user", "counterparty", "purchaser", "consumer"],
    "missile":     ["weapon", "munition", "armament", "projectile", "rocket"],
    "produce":     ["manufacture", "make", "build", "develop", "fabricate", "supply", "deliver"],
    "product":     ["products", "system", "platform", "equipment", "solution", "offering", "portfolio", "manufacturing"],
    "revenue":     ["income", "turnover", "sales", "topline"],
    "profit":      ["earnings", "pat", "net income", "bottomline"],
    "supplier":    ["vendor", "partner", "subcontractor", "provider"],
    "defence":     ["defense", "military", "armed forces", "strategic"],
    "defense":     ["defence", "military", "armed forces", "strategic"],
    "order":       ["contract", "deal", "procurement", "tender", "award"],
    "growth":      ["increase", "expansion", "improvement", "surge", "uptick"],
    "subsidiary":  ["unit", "arm", "division", "group company"],
    "acquisition": ["purchase", "takeover", "buyout", "merger"],
    "export":      ["overseas", "international", "global", "foreign"],
    "partner":     ["collaborator", "ally", "associate", "joint venture"],
    "strategy":    ["plan", "roadmap", "vision", "direction", "initiative"],
    "torpedo":     ["underwater weapon", "homing system", "naval weapon"],
    "mine":        ["naval mine", "ground mine", "undersea mine", "limpet"],
    "drone":       ["uav", "unmanned", "remotely piloted", "counter-drone"],
    "shareholder": ["investor", "promoter", "stakeholder", "shareholding"],
}


@dataclass
class RetrievedChunk:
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
    if not (candidate / "wiki").exists() and not (candidate / ".openkb").exists():
        pkg_fallback = Path(__file__).resolve().parent.parent / "data" / "openkb_wiki"
        if (pkg_fallback / "wiki").exists() or (pkg_fallback / ".openkb").exists():
            candidate = pkg_fallback
    return candidate.absolute()


def _tokenize_words(text: str) -> List[str]:
    return _TOKEN_RE.findall((text or "").lower())


def _parse_year(text: str, filename: str) -> int:
    for src in (text, filename):
        m = _YEAR_RE.search(src or "")
        if m:
            raw = m.group(1) or m.group(2)
            val = int(raw)
            return (2000 + val) if val < 100 else val
    return 0


def _parse_chunk_metadata(
    chunk_text: str, filename: str, default_symbol: str = "Unknown"
) -> Tuple[str, int, str]:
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


def _extract_related_symbols(text: str, filename: str) -> Set[str]:
    symbols: Set[str] = set()
    for m in _SYMBOL_TAG_RE.finditer(text or ""):
        symbols.add(m.group(1).upper())
    try:
        from agent.entity_registry import get_registry

        reg = get_registry()
        norm = reg._normalize_phrase(f"{filename} {(text or '')[:1500]}")
        words = norm.split()
        for n in range(min(5, len(words)), 1, -1):
            for i in range(0, len(words) - n + 1):
                sym = reg._phrase_to_symbol.get(" ".join(words[i : i + n]))
                if sym:
                    symbols.add(sym)
    except Exception:
        pass
    return symbols


def invalidate_openkb_cache(wiki_dir: str = "backend/data/openkb_wiki") -> None:
    """Remove any legacy vector/BM25 disk cache directory if present."""
    resolved = _resolve_wiki_dir(wiki_dir)
    disk_cache_dir = resolved / ".cache"
    if disk_cache_dir.exists():
        shutil.rmtree(disk_cache_dir, ignore_errors=True)


class FinancialRetriever:
    """Pure vectorless PageIndex retriever compatible with legacy callers."""

    def __init__(self, wiki_dir: str = "backend/data/openkb_wiki") -> None:
        self.wiki_dir = _resolve_wiki_dir(wiki_dir)
        from rag.pageindex_tree import PageIndexTreeReasoner, backfill_missing_pageindex_trees

        backfill_missing_pageindex_trees(str(self.wiki_dir))
        self.reasoner = PageIndexTreeReasoner(wiki_dir=str(self.wiki_dir))
        self.index = self.reasoner._load_matching_docs(symbol_filter=None)

    def retrieve(
        self,
        question: str,
        top_k: int = 5,
        symbol_filter: Optional[List[str]] = None,
        section_filter: Optional[List[str]] = None,
    ) -> List[RetrievedChunk]:
        if not question.strip():
            return []
        res = self.reasoner.retrieve(
            query=question,
            symbol_filter=symbol_filter,
            top_k=top_k,
        )
        chunks = res.chunks
        if section_filter:
            allowed = {s.lower() for s in section_filter}
            filtered = [c for c in chunks if c.section_type.lower() in allowed]
            if filtered:
                return filtered[:top_k]
        return chunks[:top_k]
