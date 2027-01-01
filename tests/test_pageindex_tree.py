"""Unit tests for PageIndex tree building, persistence, and tree-reasoning retrieval."""

from __future__ import annotations

import contextlib
import json
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

BACKEND_DIR = Path(__file__).resolve().parent.parent / "backend"
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from rag.pageindex_tree import (  # noqa: E402
    PageIndexTreeReasoner,
    RetrievedChunk,
    _parse_chunk_metadata,
    _parse_year,
    backfill_missing_pageindex_trees,
    build_and_store_pageindex,
    build_pageindex_structure,
    upsert_pageindex_document,
)


class TestPageIndexTreeReasoning(unittest.TestCase):
    def test_build_structure_uses_printed_toc_and_actual_pdf_pages(self) -> None:
        # Simulate a 2-up spread report where printed page 94 (MD&A) lives on PDF page 6
        pages = [
            {"page": 1, "content": "Cover letter and AGM Notice for SOLARINDS"},
            {"page": 2, "content": "Inside the Report\n06 About Us\n94 Management Discussion and Analysis\n216 Standalone Financial Statements"},
            {"page": 3, "content": "About Us\nSolar Industries manufactures industrial explosives and initiating systems."},
            {"page": 4, "content": "Global presence across 90+ countries and 40+ facilities."},
            {"page": 5, "content": "Awards and milestones."},
            {"page": 6, "content": "Management Discussion and Analysis\nDefence segment revenue scaled sharply on Pinaka rockets."},
            {"page": 7, "content": "Standalone Financial Statements\nBalance Sheet and Profit & Loss for FY26."},
        ]
        tree = build_pageindex_structure(pages, doc_type="annual_report")
        titles = [n["title"] for n in tree]
        self.assertIn("About Us", titles)
        self.assertIn("Management Discussion and Analysis", titles)
        self.assertIn("Standalone Financial Statements", titles)
        mda_node = next(n for n in tree if n["title"] == "Management Discussion and Analysis")
        self.assertEqual(mda_node["start_index"], 6)

    def test_store_and_heuristic_tree_reasoning_drilldown(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            kb_dir = Path(tmp) / "kb"
            (kb_dir / "wiki" / "summaries").mkdir(parents=True)
            pages = [
                {"page": 1, "content": "Notice convening 31st Annual General Meeting and e-voting."},
                {"page": 2, "content": "Inside the Report\n03 About Us\n05 Management Discussion and Analysis"},
                {"page": 3, "content": "About Us\nSolar Industries India Limited is a leader in industrial explosives."},
                {"page": 4, "content": "Manufacturing footprint across Nagpur and overseas subsidiaries."},
                {"page": 5, "content": "Management Discussion and Analysis\nMajor business segments: Industrial Explosives and Defence Products."},
            ]
            build_and_store_pageindex(
                doc_name="SOLARINDS_2026_Annual_Report_2026",
                symbol="SOLARINDS",
                doc_type="annual_report",
                pages=pages,
                wiki_dir=str(kb_dir),
            )
            db_path = kb_dir / ".openkb" / "pageindex.db"
            self.assertTrue(db_path.exists())
            src_json = kb_dir / "wiki" / "sources" / "SOLARINDS_2026_Annual_Report_2026.json"
            self.assertTrue(src_json.exists())

            reasoner = PageIndexTreeReasoner(wiki_dir=str(kb_dir))
            res = reasoner.retrieve(
                "What is the major business segment of SOLARINDS?",
                symbol_filter=["SOLARINDS"],
                top_k=4,
                use_llm=False,
            )
            self.assertEqual(res.mode, "heuristic_tree")
            self.assertGreaterEqual(len(res.chunks), 1)
            self.assertTrue(any(c.page_start == 5 for c in res.chunks))
            self.assertTrue(all(c.symbol == "SOLARINDS" for c in res.chunks))

    def test_llm_tree_reasoning_selects_exact_node_id(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            kb_dir = Path(tmp) / "kb"
            (kb_dir / "wiki" / "summaries").mkdir(parents=True)
            pages = [
                {"page": 1, "content": "Notice of 31st AGM."},
                {"page": 2, "content": "Inside the Report\n03 Business Model\n04 Risk Management"},
                {"page": 3, "content": "Business Model\nIntegrated supply chain for bulk explosives and detonators."},
                {"page": 4, "content": "Risk Management\nRegulatory licensing and ammonium nitrate price volatility."},
            ]
            build_and_store_pageindex(
                doc_name="SOLARINDS_2026_Annual_Report_2026",
                symbol="SOLARINDS",
                doc_type="annual_report",
                pages=pages,
                wiki_dir=str(kb_dir),
            )

            reasoner = PageIndexTreeReasoner(wiki_dir=str(kb_dir))
            reasoner.groq_api_key = "dummy-key"

            mock_resp = MagicMock()
            mock_resp.choices = [
                MagicMock(
                    message=MagicMock(
                        content=json.dumps({
                            "thinking": "The Business Model node covers explosives products.",
                            "node_keys": ["D0:0001"],
                        })
                    )
                )
            ]
            mock_client = MagicMock()
            mock_client.chat.completions.create.return_value = mock_resp

            with patch("groq.Groq", return_value=mock_client):
                res = reasoner.retrieve(
                    "Explain business model and explosives supply chain",
                    symbol_filter=["SOLARINDS"],
                    use_llm=True,
                )
            self.assertEqual(res.mode, "llm_tree")
            self.assertIn("Business Model", res.thinking)
            self.assertEqual(res.chunks[0].page_start, 3)

    def test_backfill_and_multidoc_prioritization(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            kb_dir = Path(tmp) / "kb"
            summaries = kb_dir / "wiki" / "summaries"
            summaries.mkdir(parents=True)
            (summaries / "HAL_2025_Annual_Report.md").write_text(
                "# [SYMBOL: HAL] HAL_2025_Annual_Report\n\n"
                "## Page 1 - Annual Report\nCover page.\n\n"
                "## Page 2 - Annual Report\nAbout Us\nHAL manufactures aircraft and helicopters.\n",
                encoding="utf-8",
            )
            created = backfill_missing_pageindex_trees(wiki_dir=str(kb_dir))
            self.assertEqual(created, 1)
            with contextlib.closing(sqlite3.connect(str(kb_dir / ".openkb" / "pageindex.db"))) as conn:
                rows = conn.execute("SELECT doc_name FROM documents").fetchall()
            self.assertEqual([r[0] for r in rows], ["HAL_2025_Annual_Report"])

            build_and_store_pageindex(
                doc_name="HAL_2026_Aug_2026_Transcript",
                symbol="HAL",
                doc_type="concall",
                pages=[{"page": 1, "content": "Order book guidance for FY27."}],
                wiki_dir=str(kb_dir),
            )
            docs = PageIndexTreeReasoner(wiki_dir=str(kb_dir))._load_matching_docs(["HAL"])
            self.assertEqual(docs[0]["doc_name"], "HAL_2026_Aug_2026_Transcript")

    def test_parse_year_and_metadata_across_sectors_and_years(self) -> None:
        self.assertEqual(_parse_year("FY25 revenue grew", "report"), 2025)
        self.assertEqual(_parse_year("", "2019_Annual_Report_2019"), 2019)

        sym, yr, dt = _parse_chunk_metadata(
            "## Page 14\nHDFC Bank net interest margin expanded.",
            "HDFCBANK_2022_Annual_Report",
        )
        self.assertEqual((sym, yr, dt), ("HDFCBANK", 2022, "annual_report"))

        sym_yaml, _, dt_concall = _parse_chunk_metadata(
            '---\ntype: "Summary"\nsymbol: "SOLARINDS"\n---\n## Opening Remarks (pages 1-2)',
            "SOLARINDS_2026_Nov_2026_Transcript",
        )
        self.assertEqual((sym_yaml, dt_concall), ("SOLARINDS", "concall"))

        _, _, dt_ar = _parse_chunk_metadata(
            "The transcript of the AGM is archived on the website.",
            "SOLARINDS_2026_Annual_Report_2026",
        )
        self.assertEqual(dt_ar, "annual_report")

    def test_backfill_and_symbol_filter_isolates_docs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            kb_dir = Path(tmp) / "kb"
            summaries = kb_dir / "wiki" / "summaries"
            summaries.mkdir(parents=True)
            (summaries / "HDFCBANK_2025_Annual_Report.md").write_text(
                "# [SYMBOL: HDFCBANK] FY2025\n\n## Page 4 - Overview\n"
                "HDFC Bank retail lending and deposit franchise expanded strongly.",
                encoding="utf-8",
            )
            (summaries / "INFY_2025_Annual_Report.md").write_text(
                "# [SYMBOL: INFY] FY2025\n\n## Page 9 - Overview\n"
                "Infosys Topaz generative AI platform drives enterprise deals.",
                encoding="utf-8",
            )
            created = backfill_missing_pageindex_trees(wiki_dir=str(kb_dir))
            self.assertEqual(created, 2)
            reasoner = PageIndexTreeReasoner(wiki_dir=str(kb_dir))
            hits = reasoner.retrieve(
                "enterprise generative AI platform",
                top_k=2,
                symbol_filter=["INFY"],
                use_llm=False,
            ).chunks
            self.assertEqual(len(hits), 1)
            self.assertEqual(hits[0].symbol, "INFY")
            self.assertEqual(hits[0].page_start, 9)
            self.assertIsInstance(hits[0], RetrievedChunk)

    def test_heuristic_tree_avoids_agm_notice_and_picks_business_page(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            kb_dir = Path(tmp) / "kb"
            summaries = kb_dir / "wiki" / "summaries"
            summaries.mkdir(parents=True)
            (summaries / "SOLARINDS_2026_Annual_Report_2026.md").write_text(
                "# [SYMBOL: SOLARINDS] 2026_Annual_Report_2026\n\n"
                "## Page 1 - Annual Report\nNotice convening 31st Annual General Meeting and e-voting.\n\n"
                "## Page 6 - Annual Report\nAbout Us\nSolar Industries manufactures industrial explosives and defence systems.\n",
                encoding="utf-8",
            )
            backfill_missing_pageindex_trees(wiki_dir=str(kb_dir))
            hits = PageIndexTreeReasoner(wiki_dir=str(kb_dir)).retrieve(
                "SOLARINDS industrial explosives",
                top_k=2,
                symbol_filter=["SOLARINDS"],
                use_llm=False,
            ).chunks
            self.assertGreaterEqual(len(hits), 1)
            self.assertEqual(hits[0].page_start, 6)

    def test_partitioned_folder_trees_quarter_routing_and_lazy_pages(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            kb_dir = Path(tmp) / "kb"
            (kb_dir / "wiki" / "summaries").mkdir(parents=True)
            for q_label, year_str, topic in [
                ("Q1", "FY25", "Tejas Mk1A delivery schedule discussed in Q1 FY25."),
                ("Q2", "FY25", "Helicopter MRO expansion discussed in Q2 FY25."),
                ("Q3", "FY25", "Export pipeline discussed in Q3 FY25."),
                ("Q4", "FY25", "Full year order backlog discussed in Q4 FY25."),
                ("Q1", "FY26", "GE F404 engine supply update in Q1 FY26."),
            ]:
                build_and_store_pageindex(
                    doc_name=f"HAL_{year_str}_{q_label}_Concall",
                    symbol="HAL",
                    doc_type="concall",
                    pages=[{"page": 1, "content": topic}],
                    wiki_dir=str(kb_dir),
                )
            build_and_store_pageindex(
                doc_name="HAL_2026_Annual_Report",
                symbol="HAL",
                doc_type="annual_report",
                pages=[{"page": 1, "content": "HAL FY26 Annual Report Business Overview."}],
                wiki_dir=str(kb_dir),
            )

            # Verify Symbol -> Doc Type -> FY -> Quarter folder-of-trees layout
            q1_tree = (
                kb_dir / "wiki" / "trees" / "HAL" / "concalls" / "FY2025" / "Q1" / "HAL_FY25_Q1_Concall.tree.json"
            )
            ar_tree = (
                kb_dir / "wiki" / "trees" / "HAL" / "annual_reports" / "FY2026" / "HAL_2026_Annual_Report.tree.json"
            )
            self.assertTrue(q1_tree.exists())
            self.assertTrue(ar_tree.exists())

            reasoner = PageIndexTreeReasoner(wiki_dir=str(kb_dir))
            reasoner.groq_api_key = "dummy-key"

            # _load_matching_docs should NOT load pages blobs into memory
            loaded = reasoner._load_matching_docs(["HAL"])
            self.assertTrue(all("pages_raw" not in d for d in loaded))

            # Concall-only query bypasses LLM tree selection and routes straight to Q1 FY25 via FTS5
            with patch("groq.Groq") as mock_groq:
                res = reasoner.retrieve(
                    "What did HAL say about Tejas Mk1A in Q1 FY25?",
                    symbol_filter=["HAL"],
                    doc_type="concall",
                    use_llm=True,
                )
            mock_groq.assert_not_called()
            self.assertEqual(res.mode, "heuristic_tree")
            self.assertIn("FTS5 BM25", res.thinking)
            self.assertEqual(res.chunks[0].section, "HAL_FY25_Q1_Concall")

            # Unspecified period respects recency budget (1 AR + 3 concalls = 4 docs max)
            res_recent = reasoner.retrieve(
                "order backlog engine supply",
                symbol_filter=["HAL"],
                use_llm=False,
            )
            self.assertGreaterEqual(len(res_recent.chunks), 1)
            # Only Q1 FY26, Q4 FY25, Q3 FY25 (latest 3 concalls) + AR FY26 are eligible
            loaded_sections = {c.section for c in res_recent.chunks}
            self.assertNotIn("HAL_FY25_Q1_Concall", loaded_sections)

    def test_global_fts_and_bm25_wide_node_and_legacy_db_migration(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            kb_dir = Path(tmp) / "kb"
            (kb_dir / "wiki" / "sources").mkdir(parents=True)
            (kb_dir / ".openkb").mkdir(parents=True)

            # Simulate a legacy pageindex.db without symbol/filing_type/fiscal_year/quarter/FTS5
            db_path = kb_dir / ".openkb" / "pageindex.db"
            pages = [
                {"page": 1, "content": "Management Discussion and Analysis\nGeneral industry growth and company outlook across segments."},
                {"page": 2, "content": "General operational commentary growth company revenue growth outlook."},
                {"page": 3, "content": "Pinaka rocket motor contract milestone achieved with strong orderbook."},
                {"page": 4, "content": "Routine compliance update and employee welfare programs."},
                {"page": 5, "content": "General corporate overview and growth outlook."},
            ]
            structure = [
                {
                    "node_id": "0000",
                    "title": "Management Discussion and Analysis",
                    "start_index": 1,
                    "end_index": 5,
                    "summary": "Industry growth, Pinaka rocket contract, and outlook.",
                    "nodes": [],
                }
            ]
            with contextlib.closing(sqlite3.connect(str(db_path))) as conn:
                conn.execute(
                    """
                    CREATE TABLE documents (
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
                    "INSERT INTO documents VALUES (?, 'default', ?, ?, '', 'h1', 'pdf', ?, ?, CURRENT_TIMESTAMP)",
                    (
                        "legacy-1",
                        "SOLARINDS_2026_Annual_Report_2026",
                        "[SYMBOL: SOLARINDS] FY2026 Annual Report",
                        json.dumps(structure),
                        json.dumps(pages),
                    ),
                )
                conn.commit()

            # Retrieve without symbol_filter (global FTS5) on legacy DB -> triggers auto-migration + BM25 page drilldown
            reasoner = PageIndexTreeReasoner(wiki_dir=str(kb_dir))
            res = reasoner.retrieve("Pinaka rocket contract", symbol_filter=None, top_k=3, use_llm=False)
            self.assertEqual(res.mode, "heuristic_tree")
            self.assertIn("FTS5 BM25", res.thinking)
            self.assertEqual(res.chunks[0].symbol, "SOLARINDS")
            self.assertEqual(res.chunks[0].page_start, 3)

    def test_multi_sector_synonym_routing_across_sectors(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            kb_dir = Path(tmp) / "kb"
            (kb_dir / "wiki" / "summaries").mkdir(parents=True)

            build_and_store_pageindex(
                doc_name="HDFCBANK_FY26_Q1_Concall",
                symbol="HDFCBANK",
                doc_type="concall",
                pages=[
                    {"page": 1, "content": "Asset Quality & Margin\nGNPA improved and net interest margin stayed resilient with strong CASA growth."}
                ],
                wiki_dir=str(kb_dir),
            )
            build_and_store_pageindex(
                doc_name="SUNPHARMA_2026_Annual_Report",
                symbol="SUNPHARMA",
                doc_type="annual_report",
                pages=[
                    {"page": 1, "content": "Inside the Report\n02 Regulatory Approvals"},
                    {"page": 2, "content": "Regulatory Approvals\nReceived USFDA ANDA approvals for specialty dermatology products."},
                ],
                wiki_dir=str(kb_dir),
            )
            build_and_store_pageindex(
                doc_name="COALINDIA_2026_Annual_Report",
                symbol="COALINDIA",
                doc_type="annual_report",
                pages=[
                    {"page": 1, "content": "Inside the Report\n02 Mining Operations"},
                    {"page": 2, "content": "Mining Operations\nOpen-cast coal mining and mineral reserves expansion."},
                ],
                wiki_dir=str(kb_dir),
            )

            reasoner = PageIndexTreeReasoner(wiki_dir=str(kb_dir))
            # BFSI: NIM / NPA synonym expansion
            bank_hits = reasoner.retrieve("How did nim and npa trend?", symbol_filter=["HDFCBANK"], use_llm=False).chunks
            self.assertEqual(bank_hits[0].symbol, "HDFCBANK")
            self.assertIn("net interest margin", bank_hits[0].text)

            # Pharma: USFDA / ANDA synonym expansion
            pharma_hits = reasoner.retrieve("usfda regulatory approvals", symbol_filter=["SUNPHARMA"], use_llm=False).chunks
            self.assertEqual(pharma_hits[0].symbol, "SUNPHARMA")
            self.assertEqual(pharma_hits[0].page_start, 2)

            # Metals/Mining: "mine" routes to mining/mineral reserves (not naval weapons)
            mine_hits = reasoner.retrieve("mine expansion", symbol_filter=["COALINDIA"], use_llm=False).chunks
            self.assertEqual(mine_hits[0].symbol, "COALINDIA")
            self.assertIn("Mining Operations", mine_hits[0].heading)

    def test_concall_with_empty_summaries_indexes_page_text_and_runs_llm_reasoning(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            kb_dir = Path(tmp) / "kb"
            (kb_dir / "wiki" / "sources").mkdir(parents=True)
            (kb_dir / ".openkb").mkdir(parents=True)

            pages = [
                {"page": 1, "content": "Disclosure under Regulation 30 - Transcript of M&M Q2 FY27 Analyst Meet"},
                {"page": 2, "content": "Management Participants: Divya Gulati, Anish Shah, Rajesh Jejurikar"},
                {"page": 3, "content": "Anish Shah opening remarks on overall Mahindra group momentum."},
                {"page": 4, "content": "Q&A session: Question on hospitality."},
                {"page": 5, "content": "Q&A session: Tractor demand surged 22% YoY with strong FES EBITDA margin."},
            ]
            # Simulate fast-ingested speaker-only concall tree with summary="" on every node
            structure = [
                {"node_id": "0000", "title": "Disclosure under Regulation 30", "start_index": 1, "end_index": 1, "summary": "", "nodes": []},
                {"node_id": "0001", "title": "Management Participants", "start_index": 2, "end_index": 2, "summary": "", "nodes": []},
                {"node_id": "0002", "title": "Anish Shah", "start_index": 3, "end_index": 3, "summary": "", "nodes": []},
                {"node_id": "0003", "title": "Q&A session", "start_index": 4, "end_index": 5, "summary": "", "nodes": []},
            ]
            upsert_pageindex_document(
                wiki_root=kb_dir,
                doc_id="mm-concall-01",
                doc_name="M&M_Nov_2026_Transcript",
                doc_description="[SYMBOL: M&M] Q2 FY27 Concall",
                structure=structure,
                pages=pages,
                file_hash="h-mm-1",
                symbol="M&M",
                filing_type="concall",
                fiscal_year=2027,
                quarter="Q2",
            )

            reasoner = PageIndexTreeReasoner(wiki_dir=str(kb_dir))

            # 1. Even with summary="" and use_llm=False, FTS5 now matches Q&A page-text topics ("tractor margin")
            res_fts = reasoner.retrieve(
                "How did tractor demand and FES margin perform?",
                symbol_filter=["M&M"],
                doc_type="concall",
                use_llm=False,
            )
            self.assertEqual(res_fts.chunks[0].heading, "Q&A session")
            self.assertEqual(res_fts.chunks[0].page_start, 5)

            # 2. With use_llm=True on multi-node concalls, _llm_select runs and outline includes page preview text
            reasoner.groq_api_key = "dummy-key"
            captured_prompts: list[str] = []

            def _fake_create(**kwargs):
                captured_prompts.append(kwargs["messages"][1]["content"])
                resp = MagicMock()
                resp.choices = [
                    MagicMock(
                        message=MagicMock(
                            content=json.dumps({
                                "thinking": "Node 0003 Q&A covers tractor demand and FES margin.",
                                "node_keys": ["D0:0003"],
                            })
                        )
                    )
                ]
                return resp

            mock_client = MagicMock()
            mock_client.chat.completions.create.side_effect = _fake_create
            with patch("groq.Groq", return_value=mock_client):
                res_llm = reasoner.retrieve(
                    "give me the highlights and tractor margin commentary",
                    symbol_filter=["M&M"],
                    doc_type="concall",
                    use_llm=True,
                )

            self.assertEqual(res_llm.mode, "llm_tree")
            self.assertEqual(res_llm.chunks[0].page_start, 5)
            # Confirm node outline gave the LLM page-level previews instead of blank summaries
            self.assertTrue(captured_prompts and "Mahindra group momentum" in captured_prompts[0])

    def test_multi_company_comparison_balances_chunks_across_symbols(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            kb_dir = Path(tmp) / "kb"
            (kb_dir / "wiki" / "sources").mkdir(parents=True)
            (kb_dir / ".openkb").mkdir(parents=True)

            # Give M&M 8 slides heavily matching "EV margin growth", and TVSMOTOR 2 nodes matching "EV margin growth"
            mm_pages = [
                {"page": i, "content": f"M&M EV SUV growth and margin slide {i}"}
                for i in range(1, 9)
            ]
            mm_struct = [
                {"node_id": f"{i:04d}", "title": f"M&M EV Margin {i}", "start_index": i, "end_index": i, "summary": "", "nodes": []}
                for i in range(1, 9)
            ]
            upsert_pageindex_document(
                wiki_root=kb_dir,
                doc_id="mm-ppt",
                doc_name="M&M_PPT_FY27",
                doc_description="[SYMBOL: M&M] Q2 FY27 PPT",
                structure=mm_struct,
                pages=mm_pages,
                file_hash="h-mm",
                symbol="M&M",
                filing_type="concall",
                fiscal_year=2027,
                quarter="Q2",
            )

            tvs_pages = [
                {"page": 1, "content": "TVS Motor 2W EV sales grew 129% with improved EBITDA margin."},
                {"page": 2, "content": "TVS Motor export outlook and EV margin trajectory."},
            ]
            tvs_struct = [
                {"node_id": "0001", "title": "TVS EV Performance", "start_index": 1, "end_index": 2, "summary": "", "nodes": []}
            ]
            upsert_pageindex_document(
                wiki_root=kb_dir,
                doc_id="tvs-concall",
                doc_name="TVSMOTOR_Concall_FY27",
                doc_description="[SYMBOL: TVSMOTOR] Q2 FY27 Concall",
                structure=tvs_struct,
                pages=tvs_pages,
                file_hash="h-tvs",
                symbol="TVSMOTOR",
                filing_type="concall",
                fiscal_year=2027,
                quarter="Q2",
            )

            res = PageIndexTreeReasoner(wiki_dir=str(kb_dir)).retrieve(
                "Compare TVS Motor and M&M EV margin and growth",
                symbol_filter=["TVSMOTOR", "M&M"],
                doc_type="concall",
                top_k=6,
                use_llm=False,
            )
            syms = [c.symbol for c in res.chunks]
            self.assertIn("TVSMOTOR", syms)
            self.assertIn("M&M", syms)
            self.assertGreaterEqual(syms.count("TVSMOTOR"), 2)
            self.assertGreaterEqual(syms.count("M&M"), 2)

    def test_fts_indexes_later_pages_in_multipage_node(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            kb = Path(tmp) / "kb"
            pages = [
                {"page": p, "content": f"Page {p} routine corporate governance remarks and general compliance text. " * 20}
                for p in range(1, 12)
            ]
            pages[7]["content"] += " Special focus: software-defined radios and indigenous avionics."
            build_and_store_pageindex(
                doc_name="DATAPATTNS_Q2_Test_Concall",
                symbol="DATAPATTNS",
                doc_type="concall",
                pages=pages,
                wiki_dir=str(kb),
            )
            reasoner = PageIndexTreeReasoner(wiki_dir=str(kb))
            res = reasoner.retrieve(
                "software-defined radios",
                symbol_filter=["DATAPATTNS"],
                top_k=3,
                use_llm=False,
            )
            self.assertTrue(any(c.page_start == 8 for c in res.chunks), f"Expected page 8 in {[c.page_start for c in res.chunks]}")

    def test_expand_query_tokens_keeps_originals_without_hardcoded_synonyms(self) -> None:
        from rag.pageindex_tree import _expand_query_tokens, _extract_query_period_filters

        toks = _expand_query_tokens("O&M order book revenue margin fy25 presentation")
        self.assertIn("operation", toks)
        self.assertIn("maintenance", toks)
        self.assertIn("fy25", toks)
        self.assertIn("presentation", toks)
        # No hardcoded synonym expansion (e.g., "power" must not become electricity terms,
        # and banking terms must not be injected via static dicts).
        self.assertNotIn("nii", toks)
        self.assertNotIn("nim", toks)
        power_toks = _expand_query_tokens("pricing power and headwinds")
        self.assertNotIn("generation", power_toks)
        self.assertNotIn("solar", power_toks)
        self.assertIn("power", power_toks)

        # Bare calendar year spans two Indian FYs; explicit FY stays exact
        yrs_cal, _, _ = _extract_query_period_filters("2026 concalls or Annual Reports")
        self.assertEqual(yrs_cal, [2026, 2027])
        yrs_fy, _, _ = _extract_query_period_filters("FY2026 Annual Report")
        self.assertEqual(yrs_fy, [2026])

    def test_split_multipart_filings_not_dropped_by_recency_limit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            kb = Path(tmp) / "kb"
            build_and_store_pageindex(
                doc_name="TESTCO_FY25_AR_part1",
                symbol="TESTCO",
                doc_type="annual_report",
                pages=[{"page": 1, "content": "About Us. Founded in 1985 in Hyderabad."}],
                wiki_dir=str(kb),
            )
            build_and_store_pageindex(
                doc_name="TESTCO_FY25_AR_part2",
                symbol="TESTCO",
                doc_type="annual_report",
                pages=[{"page": 1, "content": "Dividend Distribution Policy and CSR."}],
                wiki_dir=str(kb),
            )
            reasoner = PageIndexTreeReasoner(wiki_dir=str(kb))
            res = reasoner.retrieve(
                "When was TESTCO founded?",
                symbol_filter=["TESTCO"],
                top_k=4,
                use_llm=False,
            )
            self.assertTrue(
                any(c.section == "TESTCO_FY25_AR_part1" for c in res.chunks),
                f"Expected part1 kept alongside part2, got {[c.section for c in res.chunks]}",
            )


if __name__ == "__main__":
    unittest.main()
