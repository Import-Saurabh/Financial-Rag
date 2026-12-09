"""Unit tests for vectorless PageIndex OpenKB retriever & metadata parser."""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

BACKEND_DIR = Path(__file__).resolve().parent.parent / "backend"
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from rag.retriever_openkb import (  # noqa: E402
    FinancialRetriever,
    _extract_related_symbols,
    _parse_chunk_metadata,
    _parse_year,
    invalidate_openkb_cache,
)


class TestOpenKBRetriever(unittest.TestCase):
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

    def test_extract_related_symbols_no_substring_false_positives(self) -> None:
        syms = _extract_related_symbols(
            "We shall label all compliance notices clearly.",
            "general_compliance_note",
        )
        self.assertNotIn("HAL", syms)
        self.assertNotIn("BEL", syms)

        syms2 = _extract_related_symbols(
            "Solar Industries India expanded capacity alongside Bharti Airtel.",
            "sector_note",
        )
        self.assertIn("SOLARINDS", syms2)
        self.assertIn("BHARTIARTL", syms2)

    def test_vectorless_retriever_auto_backfills_and_filters_by_symbol(self) -> None:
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
            # Legacy vector .cache dir should be removed cleanly
            legacy_cache = kb_dir / ".cache"
            legacy_cache.mkdir(parents=True)
            (legacy_cache / "embeddings.npy").write_bytes(b"legacy")

            invalidate_openkb_cache(str(kb_dir))
            self.assertFalse(legacy_cache.exists())

            with patch("rag.pageindex_tree.PageIndexTreeReasoner._llm_select", return_value=None):
                r = FinancialRetriever(wiki_dir=str(kb_dir))
                self.assertEqual(len(r.index), 2)
                hits = r.retrieve("enterprise generative AI platform", top_k=2, symbol_filter=["INFY"])
                self.assertEqual(len(hits), 1)
                self.assertEqual(hits[0].symbol, "INFY")
                self.assertEqual(hits[0].page_start, 9)

    def test_vectorless_retriever_avoids_notice_and_picks_business_page(self) -> None:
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
            with patch("rag.pageindex_tree.PageIndexTreeReasoner._llm_select", return_value=None):
                r = FinancialRetriever(wiki_dir=str(kb_dir))
                hits = r.retrieve("SOLARINDS industrial explosives", top_k=2, symbol_filter=["SOLARINDS"])
                self.assertGreaterEqual(len(hits), 1)
                self.assertEqual(hits[0].page_start, 6)


if __name__ == "__main__":
    unittest.main()
