"""Unit tests for ingestion cost optimizations (DeepSeek cache, batch JSONL export)."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from pypdf import PdfWriter

BACKEND_DIR = Path(__file__).resolve().parent.parent / "backend"
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from deepseek_cache_client import (  # noqa: E402
    CacheUsageStats,
    build_batch_requests_for_pdf,
    build_deepseek_cached_messages,
    extract_cache_usage,
    write_batch_jsonl,
)


def _make_blank_pdf(path: Path, num_pages: int) -> None:
    writer = PdfWriter()
    for _ in range(num_pages):
        writer.add_blank_page(width=612, height=792)
    with open(path, "wb") as fh:
        writer.write(fh)


class TestIngestionCostOptimizations(unittest.TestCase):
    def test_deepseek_cached_messages_share_exact_leading_prefix(self) -> None:
        doc = "HAL Q4 FY26 Revenue INR 12,000 crore."
        m1 = build_deepseek_cached_messages(doc, "Extract metrics.")
        m2 = build_deepseek_cached_messages(doc, "Extract risks.")

        self.assertEqual(m1[:2], m2[:2])
        self.assertNotEqual(m1[2], m2[2])

    def test_extract_cache_usage_and_aggregation(self) -> None:
        u1 = extract_cache_usage(
            {
                "prompt_tokens": 10000,
                "completion_tokens": 400,
                "prompt_cache_hit_tokens": 9000,
                "prompt_cache_miss_tokens": 1000,
            }
        )
        u2 = extract_cache_usage(
            {
                "prompt_tokens": 5000,
                "completion_tokens": 200,
                "prompt_tokens_details": {"cached_tokens": 4000},
            }
        )
        total = CacheUsageStats()
        total.add(u1)
        total.add(u2)
        self.assertEqual(total.cache_hit_tokens, 13000)
        self.assertEqual(total.cache_miss_tokens, 2000)
        self.assertEqual(total.cache_hit_rate, 86.7)

    def test_build_batch_requests_and_write_jsonl_keeps_all_pages(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            src = tmp_path / "doc.pdf"
            out = tmp_path / "batch.jsonl"
            _make_blank_pdf(src, 2)

            with patch("deepseek_cache_client.PdfReader") as mock_reader_cls:
                p1 = MagicMock()
                p1.extract_text.return_value = "Page 1 of 2\nCorporate overview and board notes."
                p2 = MagicMock()
                p2.extract_text.return_value = (
                    "Consolidated Revenue grew 22% YoY to INR 5,400 crore in FY26."
                )
                mock_reader = MagicMock()
                mock_reader.pages = [p1, p2]
                mock_reader_cls.return_value = mock_reader

                reqs = build_batch_requests_for_pdf(
                    src, symbol="HAL", doc_type="concall", year=2026
                )

            self.assertEqual(len(reqs), 2)
            self.assertIn("Corporate overview", reqs[0]["body"]["messages"][1]["content"])
            self.assertIn("Consolidated Revenue", reqs[0]["body"]["messages"][1]["content"])
            self.assertEqual(reqs[0]["custom_id"], "HAL__concall__2026__c1__t1")
            self.assertEqual(reqs[1]["custom_id"], "HAL__concall__2026__c1__t2")
            self.assertEqual(reqs[0]["body"]["messages"][:2], reqs[1]["body"]["messages"][:2])

            count = write_batch_jsonl(reqs, out)
            self.assertEqual(count, 2)
            lines = out.read_text(encoding="utf-8").splitlines()
            self.assertEqual(len(lines), 2)
            parsed = json.loads(lines[0])
            self.assertEqual(parsed["method"], "POST")


if __name__ == "__main__":
    unittest.main()
