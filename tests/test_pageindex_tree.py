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
    backfill_missing_pageindex_trees,
    build_and_store_pageindex,
    build_pageindex_structure,
)
from rag.retriever_openkb import RetrievedChunk  # noqa: E402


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


if __name__ == "__main__":
    unittest.main()
