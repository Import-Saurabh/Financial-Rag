"""Vectorless PageIndex agentic retriever (no embeddings or CrossEncoder)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import List, Optional

from rag.pageindex_tree import PageIndexTreeReasoner
from rag.retriever_openkb import RetrievedChunk


@dataclass
class RetrievedNode:
    node_id: str
    title: str
    start_index: int
    end_index: int
    doc_name: str
    symbol: str = "Unknown"
    year: int = 0
    score: float = 0.0
    reasoning: str = ""


class PageIndexRetriever:
    """Pure vectorless PageIndex tree-reasoning retriever."""

    def __init__(self, wiki_dir: str = "backend/data/openkb_wiki") -> None:
        self.reasoner = PageIndexTreeReasoner(wiki_dir=wiki_dir)

    def retrieve(
        self,
        query: str,
        symbol_filter: Optional[List[str]] = None,
        top_k: int = 6,
    ) -> List[RetrievedChunk]:
        return self.reasoner.retrieve(
            query=query,
            symbol_filter=symbol_filter,
            top_k=top_k,
        ).chunks


PageIndexHybridRetriever = PageIndexRetriever
