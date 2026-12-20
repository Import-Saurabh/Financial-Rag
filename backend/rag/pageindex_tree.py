"""
True PageIndex Tree-Reasoning Builder & Retriever over OpenKB's ``pageindex.db``.

Builds OpenKB-compatible hierarchical TOC trees (at $0 LLM cost using PDF
bookmarks, printed TOC titles, and page section headers) and performs
two-stage Tree-Reasoning Retrieval at query time:
  1. Reason over document tree skeletons (LLM with deterministic fallback)
     to select the most relevant sections/nodes.
  2. Drill down into ONLY those nodes' exact ``start_index..end_index`` pages.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import os
import re
import sqlite3
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

from rag.retriever_openkb import (
    RetrievedChunk,
    _SYNONYMS,
    _parse_chunk_metadata,
    _resolve_wiki_dir,
    _tokenize_words,
    classify_section,
)

log = logging.getLogger(__name__)

# Canonical section headings commonly found in Indian Annual Reports / Concalls
_KNOWN_REPORT_SECTIONS: Tuple[str, ...] = (
    "Corporate Overview",
    "About Us",
    "Global Presence",
    "Milestones",
    "Chairman's Message",
    "Chairman’s Message",
    "MD and CEO's Message",
    "MD and CEO’s Message",
    "Managing Director's Message",
    "Business Model",
    "Strategic Growth Drivers",
    "Risk Management",
    "Financial Capital",
    "Manufactured Capital",
    "Intellectual Capital",
    "Human Capital",
    "Corporate Information",
    "Board of Directors",
    "Management Discussion and Analysis",
    "Board's Report",
    "Board’s Report",
    "Directors' Report",
    "Directors’ Report",
    "Report on Corporate Governance",
    "Corporate Governance",
    "Business Responsibility and Sustainability Report",
    "Independent Auditor's Report",
    "Independent Auditor’s Report",
    "Standalone Financial Statements",
    "Standalone Balance Sheet",
    "Standalone Statement of Profit and Loss",
    "Standalone Cash Flow Statement",
    "Consolidated Financial Statements",
    "Consolidated Balance Sheet",
    "Consolidated Statement of Profit and Loss",
    "Consolidated Cash Flow Statement",
    "Notice",
)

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
    pages: Sequence[Dict[str, Any]], titles: Sequence[str]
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
                    return tree
        except Exception as exc:
            log.debug(f"[pageindex] PDF outline extraction skipped: {exc}")

    # Tier 2: Printed TOC titles + canonical financial-report section anchors
    toc_titles = _extract_toc_candidates_from_pages(pages)
    combined_titles = toc_titles + [
        t for t in _KNOWN_REPORT_SECTIONS
        if t.lower() not in {x.lower() for x in toc_titles}
    ]
    anchors = _locate_sections_in_pages(pages, combined_titles) if doc_type != "concall" else []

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
            nodes.append({
                "node_id": f"{idx:04d}",
                "title": title,
                "start_index": start_p,
                "end_index": end_p,
                "summary": _extractive_summary(pages, start_p, end_p),
                "nodes": [],
            })
        return nodes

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
    return nodes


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
            structure JSON,
            pages JSON,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
        """
    )
    conn.execute(
        "INSERT OR IGNORE INTO collections(name, created_at) VALUES (?, ?)",
        ("default", time.strftime("%Y-%m-%d %H:%M:%S")),
    )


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
    sources_dir = wiki_root / "wiki" / "sources"
    openkb_dir = wiki_root / ".openkb"
    sources_dir.mkdir(parents=True, exist_ok=True)
    openkb_dir.mkdir(parents=True, exist_ok=True)

    normalized_pages = [
        {"page": int(p.get("page", i)), "content": str(p.get("content", "")), "images": p.get("images", [])}
        for i, p in enumerate(pages, start=1)
    ]
    structure = build_pageindex_structure(normalized_pages, doc_type=doc_type, pdf_bytes=pdf_bytes)

    # Save OpenKB sources/{doc_name}.json
    src_json_path = sources_dir / f"{doc_name}.json"
    src_json_path.write_text(json.dumps(normalized_pages, ensure_ascii=False), encoding="utf-8")

    # Upsert row into .openkb/pageindex.db
    sym_upper = (symbol or "GENERAL").upper()
    doc_desc = (
        f"[SYMBOL: {sym_upper}] {doc_name} ({doc_type.replace('_', ' ')}, "
        f"{len(normalized_pages)} pages, {len(structure)} top-level tree sections)"
    )
    raw_hash = hashlib.sha256(
        (pdf_bytes if pdf_bytes else json.dumps(normalized_pages).encode("utf-8"))
    ).hexdigest()

    db_path = openkb_dir / "pageindex.db"
    with contextlib.closing(sqlite3.connect(str(db_path))) as conn:
        _ensure_pageindex_schema(conn)
        existing = conn.execute(
            "SELECT doc_id FROM documents WHERE doc_name = ?", (doc_name,)
        ).fetchone()
        doc_id = existing[0] if existing else str(uuid.uuid4())
        if existing:
            conn.execute(
                """
                UPDATE documents
                SET doc_description = ?, file_hash = ?, doc_type = ?, structure = ?, pages = ?, created_at = ?
                WHERE doc_id = ?
                """,
                (
                    doc_desc,
                    raw_hash,
                    "pdf",
                    json.dumps(structure, ensure_ascii=False),
                    json.dumps(normalized_pages, ensure_ascii=False),
                    time.strftime("%Y-%m-%d %H:%M:%S"),
                    doc_id,
                ),
            )
        else:
            conn.execute(
                """
                INSERT INTO documents
                (doc_id, collection_name, doc_name, doc_description, file_path, file_hash, doc_type, structure, pages, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    doc_id,
                    "default",
                    doc_name,
                    doc_desc,
                    str(src_json_path),
                    raw_hash,
                    "pdf",
                    json.dumps(structure, ensure_ascii=False),
                    json.dumps(normalized_pages, ensure_ascii=False),
                    time.strftime("%Y-%m-%d %H:%M:%S"),
                ),
            )
        conn.commit()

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
    flat: List[Dict[str, Any]] = []
    for n in nodes:
        title = str(n.get("title", "")).strip()
        breadcrumb = f"{parent_path} > {title}" if parent_path else title
        flat.append({
            "doc_name": doc_name,
            "node_id": str(n.get("node_id", "")),
            "title": title,
            "breadcrumb": breadcrumb,
            "start_index": int(n.get("start_index") or 1),
            "end_index": int(n.get("end_index") or n.get("start_index") or 1),
            "summary": str(n.get("summary", "")).strip(),
        })
        children = n.get("nodes") or []
        if children:
            flat.extend(_flatten_tree_nodes(children, doc_name, breadcrumb))
    return flat


class PageIndexTreeReasoner:
    """Two-stage PageIndex Tree-Reasoning retriever over ``pageindex.db``."""

    def __init__(self, wiki_dir: str = "backend/data/openkb_wiki") -> None:
        self.wiki_dir = _resolve_wiki_dir(wiki_dir)
        self.db_path = self.wiki_dir / ".openkb" / "pageindex.db"
        try:
            from config.settings import GROQ_API_KEY, GROQ_MODEL
        except ImportError:
            GROQ_API_KEY = os.getenv("GROQ_API_KEY", "")
            GROQ_MODEL = "openai/gpt-oss-20b"
        self.groq_api_key = GROQ_API_KEY
        self.model = GROQ_MODEL
        self._groq_client = None

    def _load_matching_docs(
        self, symbol_filter: Optional[Sequence[str]], doc_type_filter: str = "both"
    ) -> List[Dict[str, Any]]:
        if not self.db_path.exists():
            return []

        allowed = {s.upper() for s in symbol_filter} if symbol_filter else None
        matched: List[Dict[str, Any]] = []
        with contextlib.closing(sqlite3.connect(str(self.db_path))) as conn:
            conn.row_factory = sqlite3.Row
            rows = conn.execute(
                "SELECT doc_name, doc_description, structure, pages FROM documents"
            ).fetchall()

        for row in rows:
            doc_name = row["doc_name"]
            desc = row["doc_description"] or ""
            sym, yr, dt = _parse_chunk_metadata(desc, doc_name)
            if sym == "Unknown" and desc:
                try:
                    from agent.entity_registry import resolve_entity
                    resolved = resolve_entity(desc)
                    if resolved:
                        sym = resolved[0]
                except Exception:
                    pass
            if allowed and sym.upper() not in allowed:
                continue
            if doc_type_filter == "annual_report" and dt != "annual_report":
                continue
            if doc_type_filter == "concall" and dt != "concall":
                continue
            try:
                structure = json.loads(row["structure"] or "[]")
            except Exception:
                continue
            if not structure:
                continue
            matched.append({
                "doc_name": doc_name,
                "symbol": sym,
                "year": yr,
                "doc_type": dt,
                "structure": structure,
                "pages_raw": row["pages"],
            })
        matched.sort(key=lambda d: (d["year"], 1 if d["doc_type"] == "concall" else 0), reverse=True)
        return matched

    @staticmethod
    def _heuristic_select(
        query: str, all_nodes: Sequence[Dict[str, Any]], max_nodes: int = 4
    ) -> Tuple[List[Dict[str, Any]], str]:
        q_tokens = set(_tokenize_words(re.sub(r"[_/]+", " ", query)))
        expanded = set(q_tokens)
        for tok in q_tokens:
            if tok in _SYNONYMS:
                for syn in _SYNONYMS[tok]:
                    expanded.update(_tokenize_words(syn))

        scored: List[Tuple[float, Dict[str, Any]]] = []
        for node in all_nodes:
            title_low = node["breadcrumb"].lower()
            sum_low = node["summary"].lower()
            title_toks = set(_tokenize_words(title_low))
            sum_toks = set(_tokenize_words(sum_low))
            t_hits = len(title_toks & expanded)
            s_hits = len(sum_toks & expanded)
            score = (t_hits * 3.0) + (s_hits * 1.0)
            if "notice" in title_low or "auditor" in title_low:
                score *= 0.35
            if any(k in title_low for k in ("management discussion", "business", "about us", "segment", "product", "overview")):
                if expanded & {"business", "segment", "product", "products", "operations", "overview", "growth", "outlook"}:
                    score += 2.5
            if score > 0:
                scored.append((score, node))

        scored.sort(key=lambda pair: pair[0], reverse=True)
        chosen = [n for _, n in scored[:max_nodes]] if scored else list(all_nodes[:max_nodes])
        titles = ", ".join(f"{n['node_id']}:{n['title']}" for n in chosen)
        return chosen, f"Heuristic TOC match selected [{titles}]"

    def _llm_select(
        self, query: str, docs: Sequence[Dict[str, Any]], all_nodes: Sequence[Dict[str, Any]], max_nodes: int = 4
    ) -> Optional[Tuple[List[Dict[str, Any]], str]]:
        if not self.groq_api_key:
            return None
        try:
            from groq import Groq

            lines: List[str] = []
            node_lookup: Dict[str, Dict[str, Any]] = {}
            for d_idx, doc in enumerate(docs):
                lines.append(f"Document D{d_idx}: {doc['doc_name']} ({doc['symbol']} FY{doc['year']})")
                doc_nodes = _flatten_tree_nodes(doc["structure"], doc["doc_name"])
                for n in doc_nodes[:80]:
                    key = f"D{d_idx}:{n['node_id']}"
                    node_lookup[key] = n
                    lines.append(
                        f"  [{key}] {n['breadcrumb']} (pp.{n['start_index']}-{n['end_index']}): {n['summary'][:140]}"
                    )

            outline = "\n".join(lines)[:14000]
            prompt = (
                f"Query: {query}\n\n"
                f"Document Tree Outlines:\n{outline}\n\n"
                f"Select up to {max_nodes} tree node keys [D#:node_id] whose pages are most likely "
                "to contain the exact answer. Prefer Business/MD&A/Segment/Note sections over AGM notices.\n"
                'Return strict JSON only: {"node_keys": ["D0:0001"], "thinking": "concise 1-sentence reason"}'
            )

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
            raw = re.sub(r"^```(?:json)?\s*|\s*```$", "", (resp.choices[0].message.content or "").strip())
            parsed = json.loads(raw)
            keys = parsed.get("node_keys") or []
            chosen = [node_lookup[k] for k in keys if k in node_lookup][:max_nodes]
            if not chosen:
                return None
            return chosen, str(parsed.get("thinking") or "LLM tree reasoning")
        except Exception as exc:
            log.debug(f"[pageindex] LLM tree reasoning fallback to heuristic: {exc}")
            return None

    def _load_doc_pages(self, doc: Dict[str, Any]) -> Dict[int, str]:
        pages_list: List[Dict[str, Any]] = []
        if doc.get("pages_raw"):
            try:
                pages_list = json.loads(doc["pages_raw"])
            except Exception:
                pages_list = []
        if not pages_list:
            src_json = self.wiki_dir / "wiki" / "sources" / f"{doc['doc_name']}.json"
            if src_json.exists():
                try:
                    pages_list = json.loads(src_json.read_text(encoding="utf-8"))
                except Exception:
                    pages_list = []
        return {int(p.get("page", i)): str(p.get("content", "")) for i, p in enumerate(pages_list, 1)}

    def retrieve(
        self,
        query: str,
        *,
        symbol_filter: Optional[Sequence[str]] = None,
        doc_type: str = "both",
        top_k: int = 6,
        use_llm: bool = True,
    ) -> TreeReasoningResult:
        docs = self._load_matching_docs(symbol_filter, doc_type_filter=doc_type)
        if not docs or not query.strip():
            return TreeReasoningResult()

        all_nodes: List[Dict[str, Any]] = []
        doc_by_name = {d["doc_name"]: d for d in docs}
        for d in docs:
            all_nodes.extend(_flatten_tree_nodes(d["structure"], d["doc_name"]))
        if not all_nodes:
            return TreeReasoningResult()

        llm_res = self._llm_select(query, docs, all_nodes, max_nodes=4) if use_llm else None
        if llm_res:
            selected_nodes, thinking = llm_res
            mode = "llm_tree"
        else:
            selected_nodes, thinking = self._heuristic_select(query, all_nodes, max_nodes=4)
            mode = "heuristic_tree"

        q_toks = set(_tokenize_words(re.sub(r"[_/]+", " ", query)))
        chunks: List[RetrievedChunk] = []
        seen_pages: Set[Tuple[str, int]] = set()
        pages_cache: Dict[str, Dict[int, str]] = {}

        for node_rank, node in enumerate(selected_nodes):
            d_name = node["doc_name"]
            doc = doc_by_name[d_name]
            if d_name not in pages_cache:
                pages_cache[d_name] = self._load_doc_pages(doc)
            page_map = pages_cache[d_name]

            span_pages = [
                (pno, page_map.get(pno, ""))
                for pno in range(node["start_index"], node["end_index"] + 1)
                if page_map.get(pno, "").strip()
            ]
            # For wide sections (>3 pages), rank pages inside the reasoned node by query overlap
            if len(span_pages) > 3:
                span_pages.sort(
                    key=lambda item: len(set(_tokenize_words(item[1])) & q_toks),
                    reverse=True,
                )
                span_pages = span_pages[:3]

            base_score = 18.0 - (node_rank * 1.5)
            for p_offset, (pno, txt) in enumerate(span_pages):
                if (d_name, pno) in seen_pages:
                    continue
                seen_pages.add((d_name, pno))
                chunks.append(
                    RetrievedChunk(
                        text=f"{node['breadcrumb']} (Page {pno})\n{txt[:2400]}",
                        section=d_name,
                        symbol=doc["symbol"],
                        year=doc["year"],
                        doc_type=doc["doc_type"],
                        page_start=pno,
                        section_type=classify_section(f"{node['breadcrumb']} {txt[:400]}", d_name),
                        importance_score=round(base_score - p_offset * 0.2, 3),
                        heading=node["breadcrumb"],
                    )
                )
                if len(chunks) >= top_k:
                    break
            if len(chunks) >= top_k:
                break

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
