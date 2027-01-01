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

    def test_stage0_mixed_annual_report_and_quarter_keeps_both(self) -> None:
        upsert_pageindex_document(
            wiki_root=self.kb_dir,
            doc_id="halq2doc",
            doc_name="HAL_FY26_Q2_Concall",
            doc_description="HAL Q2 FY26 concall transcript",
            structure=[
                {"node_id": "0001", "title": "Q2 FY26 Results", "start_index": 1, "end_index": 1},
            ],
            pages=[
                {"page": 1, "content": "HAL Q2 FY26 revenue grew sharply."},
            ],
            file_hash="halq2",
            symbol="HAL",
            filing_type="concall",
            fiscal_year=2026,
            quarter="Q2",
        )
        docs = self.reasoner._route_documents(
            "Compare HAL FY25 Annual Report against its Q2 FY26 concall",
            symbol_filter=["HAL"],
            doc_type="both",
        )
        names = {d["doc_name"] for d in docs}
        self.assertIn("HAL_2025_Annual_Report", names)
        self.assertIn("HAL_FY26_Q2_Concall", names)

    def test_unit_annotator_converts_millions_to_crores(self) -> None:
        from rag.fast_pipeline import _annotate_million_units

        note = _annotate_million_units("Order Book ₹26,290 Mn and Revenue ₹13,233 Mn")
        self.assertIn("26,290 Mn = 2,629 Cr", note)
        self.assertIn("13,233 Mn = 1,323.3 Cr", note)
        self.assertEqual(_annotate_million_units("Revenue Rs 5,000 crore"), "")
        # Foreign currencies must NEVER be converted with the INR Mn -> Cr rule
        self.assertEqual(_annotate_million_units("Maiden export order worth $13.37 million"), "")
        self.assertEqual(_annotate_million_units("Contract value USD 13.37 Mn and EUR 50 million"), "")
        mixed = _annotate_million_units("Export order $13.37 million; Netweb order book ₹26,290 Mn")
        self.assertNotIn("13.37", mixed)
        self.assertIn("26,290 Mn = 2,629 Cr", mixed)

    def test_persist_pageindex_artifacts_auto_splits_and_fails_open(self) -> None:
        import json
        import os
        from rag.pageindex_pipeline import _persist_pageindex_artifacts

        pages = [{"page": p, "content": f"Speaker commentary page {p} on margins and capex."} for p in range(1, 13)]
        coarse = [{"node_id": "0001", "title": "Q&A session", "start_index": 1, "end_index": 12, "nodes": []}]
        fake_pdf = self.kb_dir / "fake_upload.pdf"
        fake_pdf.write_bytes(b"placeholder")
        with patch.dict(os.environ, {"GEMINI_API_KEY": "", "PAGEINDEX_AUTO_ENRICH": "1"}):
            summary_md = _persist_pageindex_artifacts(
                wiki_root=self.kb_dir,
                doc_name="NEWCO_Q2_FY27_Transcript",
                symbol="NEWCO",
                doc_type="concall",
                staged_path=fake_pdf,
                pages=pages,
                structure=coarse,
                doc_description="Newco Q2 FY27 transcript",
                doc_id="newco_q2_id",
                mode="pageindex_local",
            )
        self.assertTrue(summary_md.exists())
        docs = self.reasoner._route_documents("margins and capex", symbol_filter=["NEWCO"])
        self.assertEqual(len(docs), 1)
        leaves = [n for n in self.reasoner._get_flat_nodes(docs[0]) if n.get("is_leaf", True)]
        self.assertGreaterEqual(len(leaves), 4)
        self.assertLessEqual(max(n["end_index"] - n["start_index"] + 1 for n in leaves), 3)
        self.assertTrue(json.loads((self.kb_dir / "wiki" / "sources" / "NEWCO_Q2_FY27_Transcript.json").read_text(encoding="utf-8")))

    def test_strip_image_markdown_and_qa_continuation(self) -> None:
        from rag.pageindex_tree import _strip_image_markdown

        raw = "![image](C:\\path\\to\\p5_img0.png)\n\n\nOrder book Rs 2,629 Cr.\n![chart](foo.png)"
        self.assertEqual(_strip_image_markdown(raw), "Order book Rs 2,629 Cr.")

        upsert_pageindex_document(
            wiki_root=self.kb_dir,
            doc_id="testq1doc",
            doc_name="TEST_Q1_Transcript",
            doc_description="TEST Q1 concall transcript",
            structure=[
                {"title": "Q&A", "node_id": "0001", "start_index": 1, "end_index": 3, "summary": "Order book discussion"}
            ],
            pages=[
                {"page": 1, "content": "Subject: Transcript of the Earnings Conference Call held on Aug 2025."},
                {"page": 2, "content": "Analyst: Could you outline what is the latest order book as of June 30th?"},
                {"page": 3, "content": "Management: Okay. The order book currently stands at around INR735 crores."},
            ],
            file_hash="testq1",
            symbol="TEST",
            filing_type="concall",
            fiscal_year=2026,
            quarter="Q1",
        )
        res = self.reasoner.retrieve(
            "What is the latest order book?",
            symbol_filter=["TEST"],
            top_k=3,
            use_llm=False,
        )
        pages = [c.page_start for c in res.chunks]
        self.assertIn(3, pages)
        self.assertNotIn(1, pages[:1])

    def test_slide_overlap_trim_and_query_centered_snippet(self) -> None:
        from rag.pageindex_tree import _flatten_tree_nodes, _query_centered_snippet

        slide_tree = [
            {"node_id": f"000{i}", "title": f"Slide {i + 1}", "start_index": i + 1, "end_index": i + 2}
            for i in range(5)
        ]
        flat_slides = _flatten_tree_nodes(slide_tree, "DECK_PPT")
        self.assertEqual([(n["start_index"], n["end_index"]) for n in flat_slides[:4]], [(1, 1), (2, 2), (3, 3), (4, 4)])

        # Long page where key metrics appear after 300 chars of header/glyph noise
        noisy_page = ("J 100 header text " * 25) + "15,727 employees and 40+ manufacturing facilities globally."
        snip = _query_centered_snippet(noisy_page, ["employees", "manufacturing", "facilities"], max_chars=180)
        self.assertIn("15,727 employees", snip)
        self.assertIn("40+ manufacturing facilities", snip)

    def test_split_oversized_nodes_and_quality_gate_and_visual_preservation(self) -> None:
        from rag.pageindex_enrich import page_needs_visual_repair, split_oversized_nodes

        coarse_tr = [
            {"node_id": "0001", "title": "Q&A session", "start_index": 9, "end_index": 18, "nodes": []}
        ]
        pages = [{"page": p, "content": f"Speaker answer on page {p} about revenue and margins."} for p in range(1, 19)]
        split_tr = split_oversized_nodes(coarse_tr, pages, doc_type="transcript")
        self.assertEqual(len(split_tr), 1)
        self.assertGreaterEqual(len(split_tr[0]["nodes"]), 5)
        self.assertLessEqual(
            max(c["end_index"] - c["start_index"] + 1 for c in split_tr[0]["nodes"]),
            3,
        )

        # Broken rupee glyph ('J 6,277') and scrambled visual slide must be flagged
        from rag.pageindex_enrich import repair_broken_rupee_glyphs

        self.assertIn("broken_currency_glyph", page_needs_visual_repair("J 6,277 Cr. Net Worth\nJ 1,468 Cr. Debt"))
        fixed_rupee = repair_broken_rupee_glyphs("(J in Crore)\nJ 6,277 Cr. Net Worth\nJ 1,468 Cr. Debt")
        self.assertIn("(₹ in Crore)", fixed_rupee)
        self.assertIn("₹ 6,277 Cr.", fixed_rupee)
        self.assertEqual(repair_broken_rupee_glyphs("John paid J 5 yesterday."), "John paid J 5 yesterday.")
        scrambled = "![image](x.png)\n64.5k\nF31\nF26\n82k\n92k\n132k\n24.4%\n32.3%"
        self.assertIn("visual_chart_or_table", page_needs_visual_repair(scrambled, has_images=True))
        self.assertEqual(page_needs_visual_repair("Management reported steady revenue growth across domestic markets this quarter."), [])

        # _make_chunk must preserve [VERIFIED VISUAL TRANSCRIPTION] ahead of raw text truncation
        upsert_pageindex_document(
            wiki_root=self.kb_dir,
            doc_id="visdoc1",
            doc_name="VIS_PPT_Test",
            doc_description="Visual transcription priority test",
            structure=[{"node_id": "0001", "title": "Capacity Slide", "start_index": 1, "end_index": 1}],
            pages=[{
                "page": 1,
                "content": ("scrambled noise " * 350) + "\n\n[VERIFIED VISUAL TRANSCRIPTION]\n- F26 exit: 64.5k\n- F27 exit: 82k\n- F31 exit: 132k",
            }],
            file_hash="vishash1",
            symbol="VIS",
            filing_type="concall",
            fiscal_year=2027,
            quarter="Q2",
        )
        res = self.reasoner.retrieve("SUV capacity F27 F31", symbol_filter=["VIS"], top_k=1, use_llm=False)
        self.assertEqual(len(res.chunks), 1)
        self.assertIn("[VERIFIED VISUAL TRANSCRIPTION]", res.chunks[0].text)
        self.assertIn("F27 exit: 82k", res.chunks[0].text)

    def test_full_outline_mode_for_compact_docs(self) -> None:
        # Both HAL and BEL are <=80 leaves, so Stage-1 must expose ALL non-boilerplate leaves
        docs = self.reasoner._route_documents("totally unrelated wording xyz", symbol_filter=["HAL", "BEL"])
        all_nodes = [n for d in docs for n in self.reasoner._get_flat_nodes(d)]
        cands, _fts, _syms, is_multi, _ov = self.reasoner._select_candidates(
            "totally unrelated wording xyz",
            docs,
            all_nodes,
            symbol_filter=["HAL", "BEL"],
            q_toks_list=["unrelated", "wording"],
        )
        self.assertTrue(is_multi)
        self.assertEqual(len(cands), 6)  # all 3 HAL + 3 BEL leaves even with 0 FTS hits!


if __name__ == "__main__":
    unittest.main()
