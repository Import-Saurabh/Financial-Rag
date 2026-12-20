"""
Automated Golden RAG Evaluation Suite.

- Offline CI mode (default):
    python -m unittest tests/test_rag.py -v
  Tests the real FastRAGPipeline + MCP data layer + PageIndexTreeReasoner end-to-end
  against golden Indian equity fixtures (APOLLO & HAL) with asserted numeric accuracy,
  citation formatting, doc_type/FY filtering, and negative-query safety.

- Live server mode (against running http://localhost:5000):
    python tests/test_rag.py --live
"""

from __future__ import annotations

import asyncio
import json
import re
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx

BACKEND_DIR = Path(__file__).resolve().parent.parent / "backend"
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

import mcp_server  # noqa: E402
from rag.fast_pipeline import FastRAGPipeline, _FAST_SYSTEM_PROMPT  # noqa: E402
from rag.pageindex_tree import PageIndexTreeReasoner, build_and_store_pageindex  # noqa: E402
from rag.rag_engine import ProviderEntry  # noqa: E402


def _mock_financial_api() -> httpx.MockTransport:
    """Deterministic HTTP mock mirroring live Lambda API schemas for APOLLO & HAL."""
    def handler(request: httpx.Request) -> httpx.Response:
        p = request.url.path
        if p == "/api/v1/stocks/APOLLO":
            return httpx.Response(200, json={"symbol": "APOLLO", "sector": "Capital Goods", "market_cap_cr": 15097.0})
        if p == "/api/v1/stocks/APOLLO/profit-loss":
            return httpx.Response(200, json={"data": [
                {
                    "id": 7, "symbol": "APOLLO", "period_end": "2026-03-31", "period_type": "annual",
                    "sales": 904.0, "operating_profit": 218.0, "other_income": 6.0,
                    "interest": 47.0, "depreciation": 22.0, "profit_before_tax": 155.0,
                    "net_profit": 107.0, "eps": 3.16,
                },
                {
                    "id": 6, "symbol": "APOLLO", "period_end": "2025-03-31", "period_type": "annual",
                    "sales": 562.0, "operating_profit": 132.0, "other_income": 4.0,
                    "interest": 35.0, "depreciation": 16.0, "profit_before_tax": 85.0,
                    "net_profit": 56.0, "eps": 1.82,
                },
            ]})
        if p == "/api/v1/stocks/APOLLO/balance-sheet":
            return httpx.Response(200, json={"data": [
                {"id": 7, "symbol": "APOLLO", "period_end": "2026-03-31", "equity_capital": 36.0, "reserves": 1277.0, "total_equity": None, "borrowings": 543.0},
                {"id": 6, "symbol": "APOLLO", "period_end": "2025-03-31", "equity_capital": 31.0, "reserves": 560.0, "total_equity": None, "borrowings": 280.0},
            ]})
        if p == "/api/v1/stocks/APOLLO/cash-flow":
            return httpx.Response(200, json={"data": [
                {"id": 7, "symbol": "APOLLO", "period_end": "2026-03-31", "cfo": -130.0, "capex": 228.0, "free_cash_flow": -357.0},
                {"id": 6, "symbol": "APOLLO", "period_end": "2025-03-31", "cfo": 10.0, "capex": 92.0, "free_cash_flow": -82.0},
            ]})
        if p == "/api/v1/stocks/APOLLO/growth":
            return httpx.Response(200, json={"data": [{"id": 1, "symbol": "APOLLO", "as_of_date": "2026-09-22", "sales_cagr_3y": 15.0, "profit_cagr_3y": 32.0}]})
        if p == "/api/v1/stocks/HAL":
            return httpx.Response(200, json={"symbol": "HAL", "sector": "Capital Goods", "market_cap_cr": 319948.0})
        if p == "/api/v1/stocks/HAL/profit-loss":
            return httpx.Response(200, json={"data": [
                {
                    "id": 10, "symbol": "HAL", "period_end": "2026-03-31", "period_type": "annual",
                    "sales": 33089.0, "operating_profit": 9788.0, "other_income": 3743.0,
                    "interest": 24.0, "depreciation": 1355.0, "profit_before_tax": 12152.0,
                    "net_profit": 9116.0, "eps": 136.3,
                },
            ]})
        if p == "/api/v1/stocks/HAL/balance-sheet":
            return httpx.Response(200, json={"data": [
                {"id": 10, "symbol": "HAL", "period_end": "2026-03-31", "equity_capital": 334.0, "reserves": 40707.0, "total_equity": None, "borrowings": 66.0},
            ]})
        if p == "/api/v1/stocks/HAL/cash-flow":
            return httpx.Response(200, json={"data": [
                {"id": 10, "symbol": "HAL", "period_end": "2026-03-31", "cfo": 10200.0, "free_cash_flow": 8438.0},
            ]})
        if p == "/api/v1/stocks/HAL/growth":
            return httpx.Response(200, json={"data": [{"id": 1, "symbol": "HAL", "as_of_date": "2026-09-22", "sales_cagr_5y": 21.0}]})
        return httpx.Response(404, json={"detail": "Not found"})

    return httpx.MockTransport(handler)


class TestGoldenRAGEvaluation(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.kb_dir = Path(self._tmp.name) / "kb"
        (self.kb_dir / "wiki" / "summaries").mkdir(parents=True)

        build_and_store_pageindex(
            doc_name="APOLLO_2026_Annual_Report_2026",
            symbol="APOLLO",
            doc_type="annual_report",
            pages=[
                {"page": 1, "content": "Annual Report 2026 Cover"},
                {"page": 2, "content": "Inside the Report\n03 Defense Electronics & Naval Systems"},
                {"page": 3, "content": "Defense Electronics & Naval Systems\nApollo Micro Systems manufactures torpedo homing systems and naval underwater mines."},
            ],
            wiki_dir=str(self.kb_dir),
        )
        build_and_store_pageindex(
            doc_name="HAL_2026_Annual_Report_2026",
            symbol="HAL",
            doc_type="annual_report",
            pages=[
                {"page": 1, "content": "HAL Annual Report 2026"},
                {"page": 2, "content": "Inside the Report\n03 Management Discussion and Analysis"},
                {"page": 3, "content": "Management Discussion and Analysis\nOrder book backlog stood at Rs 94,000 Cr across indigenous aircraft platforms."},
            ],
            wiki_dir=str(self.kb_dir),
        )

        self.client = httpx.AsyncClient(base_url="http://test.local", transport=_mock_financial_api())
        mcp_server._LOOP_CLIENTS[asyncio.get_running_loop()] = self.client

        self.pipeline = FastRAGPipeline()
        self.pipeline.reasoner = PageIndexTreeReasoner(wiki_dir=str(self.kb_dir))
        self.pipeline.reasoner.groq_api_key = ""  # deterministic heuristic tree in CI

    async def asyncTearDown(self) -> None:
        await mcp_server._close_loop_clients()
        self._tmp.cleanup()

    async def test_golden_quantitative_ratios_and_fy_grounding(self) -> None:
        ctx = await self.pipeline._prepare_query_context(
            query="What was Apollo Micro Systems EBITDA, EBIT, ROE, and Debt/Equity in FY2026?",
            symbol="APOLLO",
            year=2026,
        )
        content = ctx["user_content"]
        self.assertEqual(ctx["ticker"], "APOLLO")
        self.assertIn("218.0", content)
        self.assertIn("196.0", content)
        self.assertIn("8.15", content)
        self.assertIn("0.41", content)
        self.assertIn("3.16", content)  # EPS must not be truncated
        self.assertEqual(ctx["sources"][0]["id"], "SQL-1")
        self.assertEqual(ctx["sources"][0]["year"], "FY2026")

    async def test_golden_alias_multiyear_comparison_and_citations(self) -> None:
        fake_entry = ProviderEntry(
            id="groq-test", label="Groq Test", provider="groq",
            model="openai/gpt-oss-120b", api_key="k", api_url="http://x",
        )

        async def fake_stream(system_prompt: str, user_prompt: str, provider_id: str | None = None):
            # Verify prompt context contains both FY2025 & FY2026 figures before yielding answer
            assert "562.0" in user_prompt and "904.0" in user_prompt
            assert "-82.0" in user_prompt and "-357.0" in user_prompt
            yield ("Revenue grew from ₹562 Cr to ₹904 Cr [SQL-1] while FCF fell to -₹357 Cr [SQL-1].", fake_entry)

        with patch("rag.fast_pipeline.stream_provider_tokens", side_effect=fake_stream), \
             patch("rag.fast_pipeline.get_live_price") as mock_live:
            res = await self.pipeline.execute_query(
                query="Compare Apollo Micro Systems revenue and free cash flow between FY2025 and FY2026",
                symbol=None,
            )

        mock_live.ainvoke.assert_not_called()
        self.assertIn("904", res["answer"])
        self.assertGreaterEqual(res["citations"], 1)
        self.assertEqual(res["sql_rows"], 1)

    async def test_golden_mixed_quant_and_qual_retrieval_with_doc_type_filter(self) -> None:
        ctx = await self.pipeline._prepare_query_context(
            query="Analyze HAL FY2026 operating profit and defense order book",
            symbol="HAL",
            doc_type="annual_report",
            year=2026,
        )
        content = ctx["user_content"]
        self.assertIn("9788.0", content)
        self.assertIn("8433.0", content)  # EBIT
        self.assertIn("22.21", content)   # ROE
        self.assertIn("94,000 Cr", content)
        doc_sources = [s for s in ctx["sources"] if s["id"].startswith("SRC-")]
        self.assertGreaterEqual(len(doc_sources), 1)
        self.assertTrue(all(s["doc_type"] == "annual_report" for s in doc_sources))

    async def test_golden_negative_future_year_does_not_fabricate_sql(self) -> None:
        ctx = await self.pipeline._prepare_query_context(
            query="What was Apollo Micro Systems revenue in FY2028?",
            symbol="APOLLO",
            year=2028,
        )
        # No FY2028 rows exist in mock API — ensure FY2026 data is not leaked as FY2028
        self.assertNotIn("2026-03-31", ctx["user_content"])
        self.assertIn("NEVER hallucinate", _FAST_SYSTEM_PROMPT)


def run_live_golden_eval(base_url: str = "http://127.0.0.1:5000") -> int:
    """Execute golden assertions against a running FinRAG FastAPI server."""
    cases = [
        {
            "name": "APOLLO FY2026 Ratios",
            "payload": {"query": "What was Apollo Micro Systems EBITDA, EBIT, ROE, and Debt/Equity in FY2026?", "symbol": "APOLLO", "year": 2026, "provider": "auto"},
            "must_contain_all": ["218", "196", "8.15", "0.41"],
        },
        {
            "name": "HAL FY2026 Operating Profit",
            "payload": {"query": "What was HAL revenue and operating profit in FY2026?", "symbol": "HAL", "year": 2026, "provider": "auto"},
            "must_contain_all": ["33,089", "9,788"],
        },
        {
            "name": "Negative Un-ingested FY2028",
            "payload": {"query": "What was Apollo Micro Systems revenue in FY2028?", "symbol": "APOLLO", "year": 2028, "provider": "auto"},
            "must_contain_any": ["not available", "no ", "missing", "unavailable"],
        },
    ]

    failures = 0
    for case in cases:
        resp = httpx.post(f"{base_url.rstrip('/')}/query", json=case["payload"], timeout=60.0)
        resp.raise_for_status()
        data = resp.json()
        ans = data.get("answer", "")
        ans_low = ans.lower()
        ok = True
        for needle in case.get("must_contain_all", []):
            if needle not in ans and needle.replace(",", "") not in ans.replace(",", ""):
                ok = False
        if "must_contain_any" in case:
            if not any(re.search(re.escape(w), ans_low) for w in case["must_contain_any"]):
                ok = False
        status = "PASS" if ok else "FAIL"
        print(f"[{status}] {case['name']} ({data.get('latency_sec')}s | {data.get('model_used')})")
        if not ok:
            failures += 1
            print("  Answer:", ans[:300])
    return failures


if __name__ == "__main__":
    if "--live" in sys.argv:
        sys.exit(run_live_golden_eval())
    unittest.main()
