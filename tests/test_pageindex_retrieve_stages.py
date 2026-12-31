"""Isolated unit tests for each stage of PageIndexTreeReasoner.retrieve()."""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

BACKEND_DIR = Path(__file__).resolve().parent.parent / "backend"
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from rag.pageindex_tree import PageIndexTreeReasoner, upsert_pageindex_document  # noqa: E402


class TestPageIndexRetrieveStages(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.kb_dir = Path(self.tmp.name)

        upsert_pageindex_document(
            wiki_root=self.kb_dir,
            doc_id="hal2025doc",
            doc_name="HAL_2025_Annual_Report",
            doc_description="HAL FY2025 annual report",
            structure=[
                {"node_id": "0001", "title": "Cover Page", "start_index": 1, "end_index": 1},
                {"node_id": "0002", "title": "Revenue & Order Book", "start_index": 2, "end_index": 3},
                {"node_id": "0003", "title": "Capex Guidance", "start_index": 4, "end_index": 4},
            ],
            pages=[
                {"page": 1, "content": "HAL Annual Report FY2025 Cover"},
                {"page": 2, "content": "Overview of operations"},
                {"page": 3, "content": "Order book reached Rs 94,000 crore with strong revenue visibility."},
                {"page": 4, "content": "Capex outlay planned at Rs 3,200 crore for LCA Tejas expansion."},
            ],
            file_hash="hal2025",
            symbol="HAL",
            filing_type="annual_report",
            fiscal_year=2025,
        )
        upsert_pageindex_document(
            wiki_root=self.kb_dir,
            doc_id="bel2024doc",
            doc_name="BEL_2024_Annual_Report",
            doc_description="BEL FY2024 annual report",
            structure=[
                {"node_id": "0001", "title": "Cover Page", "start_index": 1, "end_index": 1},
                {"node_id": "0002", "title": "Defense Order Book", "start_index": 2, "end_index": 2},
                {"node_id": "0003", "title": "Margins & Guidance", "start_index": 3, "end_index": 3},
            ],
            pages=[
                {"page": 1, "content": "BEL Annual Report FY2024 Cover"},
                {"page": 2, "content": "BEL order book stood at Rs 76,000 crore across radar systems."},
                {"page": 3, "content": "EBITDA margin guidance maintained around 24 percent."},
            ],
            file_hash="bel2024",
            symbol="BEL",
            filing_type="annual_report",
            fiscal_year=2024,
        )
        self.reasoner = PageIndexTreeReasoner(wiki_dir=str(self.kb_dir))

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_stage0_route_documents_fallback_and_multi_company(self) -> None:
        # Strict year that doesn't exist should fall back to latest available HAL doc
        docs = self.reasoner._route_documents(
            "order book FY2029",
            symbol_filter=["HAL"],
            year=2029,
        )
        self.assertEqual([d["symbol"] for d in docs], ["HAL"])

        # Multi-company query with HAL's year must still keep BEL
        multi_docs = self.reasoner._route_documents(
            "compare order book",
            symbol_filter=["HAL", "BEL"],
            year=2025,
        )
        self.assertEqual({d["symbol"] for d in multi_docs}, {"HAL", "BEL"})

    def test_stage1_select_candidates_multi_company(self) -> None:
        docs = self.reasoner._route_documents("compare order book", symbol_filter=["HAL", "BEL"])
        all_nodes = [n for d in docs for n in self.reasoner._get_flat_nodes(d)]
        cands, _fts, doc_symbols, is_multi, is_overview = self.reasoner._select_candidates(
            "compare order book",
            docs,
            all_nodes,
            symbol_filter=["HAL", "BEL"],
            q_toks_list=["compare", "order", "book"],
        )
        self.assertTrue(is_multi)
        self.assertTrue(is_overview)
        self.assertEqual(set(doc_symbols), {"HAL", "BEL"})
        self.assertGreaterEqual(len(cands), 4)

    def test_stage2_fuse_rrf_and_deprioritize(self) -> None:
        n1 = {"doc_name": "HAL", "node_id": "0001", "title": "Cover Page", "start_index": 1, "end_index": 1}
        n2 = {"doc_name": "HAL", "node_id": "0002", "title": "Order Book", "start_index": 2, "end_index": 3}
        n3 = {"doc_name": "HAL", "node_id": "0003", "title": "Capex", "start_index": 4, "end_index": 4}

        fused = PageIndexTreeReasoner._fuse_rrf_nodes([n3, n2], [n2, n1], max_nodes=3)
        # n2 appears in both lists, so it must rank first under RRF.
        self.assertEqual(fused[0]["node_id"], "0002")

        reordered = PageIndexTreeReasoner._deprioritize_low_value_nodes([n1, n2, n3])
        self.assertEqual(reordered[-1]["node_id"], "0001")

    def test_stage2_rank_and_select_nodes_with_mock_llm(self) -> None:
        docs = self.reasoner._route_documents("capex guidance", symbol_filter=["HAL"])
        doc_by_name = {d["doc_name"]: d for d in docs}
        all_nodes = [n for d in docs for n in self.reasoner._get_flat_nodes(d)]
        cands, fts, syms, is_multi, is_overview = self.reasoner._select_candidates(
            "capex guidance", docs, all_nodes, symbol_filter=["HAL"], q_toks_list=["capex", "guidance"]
        )
        capex_node = next(n for n in cands if n["node_id"] == "0003")
        with patch.object(self.reasoner, "_llm_select", return_value=([capex_node], "Picked capex")):
            selected, thinking, mode = self.reasoner._rank_and_select_nodes(
                "capex guidance",
                docs,
                doc_by_name,
                cands,
                fts,
                syms,
                is_multi_company=is_multi,
                is_overview=is_overview,
                use_llm=True,
            )
        self.assertEqual(mode, "llm_tree")
        self.assertEqual(thinking, "Picked capex")
        self.assertIn("0003", [n["node_id"] for n in selected])

    def test_stage3_build_ranked_chunks_picks_best_page_and_respects_top_k(self) -> None:
        docs = self.reasoner._route_documents("order book", symbol_filter=["HAL"])
        doc_by_name = {d["doc_name"]: d for d in docs}
        order_node = next(n for n in self.reasoner._get_flat_nodes(docs[0]) if n["node_id"] == "0002")
        chunks = self.reasoner._build_ranked_chunks(
            "order book Rs 94,000 crore",
            [order_node],
            doc_by_name,
            fts_candidates=[],
            doc_symbols=["HAL"],
            q_toks_list=["order", "book"],
            top_k=1,
        )
        self.assertEqual(len(chunks), 1)
        self.assertEqual(chunks[0].page_start, 3)
        self.assertIn("94,000", chunks[0].text)


if __name__ == "__main__":
    unittest.main()
