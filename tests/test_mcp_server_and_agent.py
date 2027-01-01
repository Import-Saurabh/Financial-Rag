"""Unit tests for the polished FastMCP server, derived metrics, and MCP-wired agent tools."""

from __future__ import annotations

import asyncio
import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import httpx

BACKEND_DIR = Path(__file__).resolve().parent.parent / "backend"
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

import mcp_server  # noqa: E402
from agent import graph as agent_graph  # noqa: E402
from agent import tools as agent_tools  # noqa: E402
from rag.pageindex_tree import build_and_store_pageindex  # noqa: E402
from schema_bridge.metric_computer import compute_metrics  # noqa: E402


class TestMetricComputer(unittest.TestCase):
    def test_compute_metrics_handles_screener_convention_and_missing_totals(self) -> None:
        # Screener P&L: operating_profit + other_income - interest - depreciation == profit_before_tax
        pl_rows = [{
            "period_end": "2026-03-31",
            "sales": 904.0,
            "operating_profit": 218.0,
            "other_income": 6.0,
            "interest": 47.0,
            "depreciation": 22.0,
            "profit_before_tax": 155.0,
            "net_profit": 107.0,
        }]
        # Real API balance sheet omits total_equity and names field `borrowings`
        bs_rows = [{
            "period_end": "2026-03-31",
            "equity_capital": 36.0,
            "reserves": 1277.0,
            "total_equity": None,
            "borrowings": 543.0,
        }]
        cf_rows = [{
            "period_end": "2026-03-31",
            "free_cash_flow": -357.0,
        }]

        res = compute_metrics(pl_rows, bs_rows, cf_rows)
        m = res["2026-03-31"]
        self.assertEqual(m["EBITDA"], 218.0)
        self.assertEqual(m["EBIT"], 196.0)
        self.assertAlmostEqual(m["ROE"], round((107.0 / 1313.0) * 100.0, 2))
        self.assertAlmostEqual(m["ROCE"], round((196.0 / (1313.0 + 543.0)) * 100.0, 2))
        self.assertAlmostEqual(m["Debt/Equity"], round(543.0 / 1313.0, 2))
        self.assertAlmostEqual(m["Operating Profit Margin"], round((218.0 / 904.0) * 100.0, 2))
        self.assertAlmostEqual(m["Net Profit Margin"], round((107.0 / 904.0) * 100.0, 2))
        self.assertAlmostEqual(m["FCF Margin"], round((-357.0 / 904.0) * 100.0, 2))


class TestMCPServer(unittest.IsolatedAsyncioTestCase):
    async def asyncTearDown(self) -> None:
        await mcp_server._close_loop_clients()

    async def test_tool_registry_and_annotations(self) -> None:
        tools = await mcp_server.mcp.list_tools()
        names = {t.name for t in tools}
        expected = {
            "resolve_stock_symbol",
            "get_financial_summary",
            "get_profit_loss",
            "get_balance_sheet",
            "get_cash_flow",
            "get_quarterly_results",
            "get_growth_metrics",
            "get_shareholding",
            "get_corporate_actions",
            "get_price",
            "get_technicals",
            "get_live_market_data",
            "search_company_documents",
            "get_documents",
            "get_health",
        }
        self.assertTrue(expected.issubset(names), f"Missing MCP tools: {expected - names}")
        for t in tools:
            self.assertIsNotNone(t.annotations, f"Missing ToolAnnotations on {t.name}")
            self.assertTrue(t.annotations.readOnlyHint, f"{t.name} must be readOnlyHint=True")

    async def test_symbol_normalization_and_indian_fy_helpers(self) -> None:
        self.assertEqual(mcp_server._normalize_symbol("Apollo Micro Systems"), "APOLLO")
        self.assertEqual(mcp_server._normalize_symbol("  tcs.NS "), "TCS")
        self.assertEqual(mcp_server._normalize_symbol("532725"), "SOLARINDS")
        self.assertEqual(mcp_server._date_to_indian_fy("2025-03-31"), 2025)
        self.assertEqual(mcp_server._date_to_indian_fy("2025-06-30"), 2026)

    async def test_pooled_http_retry_and_404_hint(self) -> None:
        calls = {"count": 0}

        def handler(request: httpx.Request) -> httpx.Response:
            calls["count"] += 1
            if request.url.path == "/api/v1/stocks/MISSING/profit-loss":
                return httpx.Response(404, json={"detail": "Stock 'MISSING' not found."})
            if calls["count"] == 1:
                return httpx.Response(503, text="Service Temporarily Unavailable")
            return httpx.Response(200, json={"status": "healthy"})

        client = httpx.AsyncClient(base_url="http://test.local", transport=httpx.MockTransport(handler))
        loop = asyncio.get_running_loop()
        mcp_server._LOOP_CLIENTS[loop] = client

        health = await mcp_server._get("/api/v1/health")
        self.assertEqual(health, {"status": "healthy"})
        self.assertEqual(calls["count"], 2)

        missing = json.loads(await mcp_server.get_profit_loss("MISSING"))
        self.assertEqual(missing["status_code"], 404)
        self.assertIn("resolve_stock_symbol", missing["hint"])

    async def test_get_financial_summary_filters_fy_and_computes_ratios(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            p = request.url.path
            if p == "/api/v1/stocks/APOLLO":
                return httpx.Response(200, json={
                    "symbol": "APOLLO", "sector": "Capital Goods", "market_cap_cr": 15097.0, "screener_id": 123
                })
            if p == "/api/v1/stocks/APOLLO/profit-loss":
                return httpx.Response(200, json={"data": [
                    {
                        "id": 7, "symbol": "APOLLO", "period_end": "2026-03-31", "period_type": "annual",
                        "sales": 904.0, "operating_profit": 218.0, "other_income": 6.0,
                        "interest": 47.0, "depreciation": 22.0, "profit_before_tax": 155.0, "net_profit": 107.0,
                    },
                    {
                        "id": 6, "symbol": "APOLLO", "period_end": "2025-03-31", "period_type": "annual",
                        "sales": 562.0, "operating_profit": 132.0, "other_income": 4.0,
                        "interest": 35.0, "depreciation": 16.0, "profit_before_tax": 85.0, "net_profit": 56.0,
                    },
                ]})
            if p == "/api/v1/stocks/APOLLO/balance-sheet":
                return httpx.Response(200, json={"data": [
                    {"id": 7, "symbol": "APOLLO", "period_end": "2026-03-31", "equity_capital": 36.0, "reserves": 1277.0, "total_equity": None, "borrowings": 543.0},
                    {"id": 6, "symbol": "APOLLO", "period_end": "2025-03-31", "equity_capital": 31.0, "reserves": 560.0, "total_equity": None, "borrowings": 280.0},
                ]})
            if p == "/api/v1/stocks/APOLLO/cash-flow":
                return httpx.Response(200, json={"data": [
                    {"id": 7, "symbol": "APOLLO", "period_end": "2026-03-31", "cfo": -130.0, "free_cash_flow": -357.0},
                    {"id": 6, "symbol": "APOLLO", "period_end": "2025-03-31", "cfo": 10.0, "free_cash_flow": -82.0},
                ]})
            if p == "/api/v1/stocks/APOLLO/growth":
                return httpx.Response(200, json={"data": [
                    {"id": 1, "symbol": "APOLLO", "as_of_date": "2026-09-22", "sales_cagr_3y": 15.0, "profit_cagr_3y": 32.0}
                ]})
            return httpx.Response(404, json={"detail": "not found"})

        client = httpx.AsyncClient(base_url="http://test.local", transport=httpx.MockTransport(handler))
        mcp_server._LOOP_CLIENTS[asyncio.get_running_loop()] = client

        raw = await mcp_server.get_financial_summary("Apollo Micro Systems", years=[2026])
        summary = json.loads(raw)
        self.assertEqual(summary["symbol"], "APOLLO")
        self.assertEqual(len(summary["profit_loss"]), 1)
        self.assertEqual(summary["profit_loss"][0]["fiscal_year"], "FY2026")
        self.assertNotIn("id", summary["profit_loss"][0])
        self.assertEqual(summary["balance_sheet"][0]["total_equity"], 1313.0)
        ratios = summary["derived_ratios_by_period"]["2026-03-31"]
        self.assertEqual(ratios["EBITDA"], 218.0)
        self.assertEqual(ratios["EBIT"], 196.0)
        self.assertEqual(summary["growth_metrics"]["sales_cagr_3y"], 15.0)

    async def test_search_company_documents_pageindex_and_live_market_data(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            kb_dir = Path(tmpdir) / "kb"
            (kb_dir / "wiki" / "summaries").mkdir(parents=True)
            pages = [
                {"page": 1, "content": "Annual Report 2026 Overview"},
                {"page": 2, "content": "Inside the Report\n03 Defense Order Book & Strategy"},
                {"page": 3, "content": "Defense Order Book & Strategy\nNaval torpedo and underwater mine systems reached Rs 1200 Cr backlog."},
            ]
            build_and_store_pageindex(
                doc_name="APOLLO_2026_Annual_Report_2026",
                symbol="APOLLO",
                doc_type="annual_report",
                pages=pages,
                wiki_dir=str(kb_dir),
            )

            from rag.pageindex_tree import PageIndexTreeReasoner
            real_reasoner = PageIndexTreeReasoner(wiki_dir=str(kb_dir))
            with patch("rag.pageindex_tree.PageIndexTreeReasoner", return_value=real_reasoner):
                out = json.loads(await mcp_server.search_company_documents(
                    query="Apollo Micro Systems naval order book",
                    top_k=3,
                ))

            self.assertEqual(out["symbols_searched"], ["APOLLO"])
            self.assertGreaterEqual(out["count"], 1)
            self.assertEqual(out["results"][0]["citation_id"], "SRC-1")
            self.assertIn("torpedo", out["results"][0]["text"].lower())

        fake_ticker = MagicMock()
        fake_ticker.info = {
            "shortName": "Nifty 50",
            "regularMarketPrice": 25000.0,
            "regularMarketPreviousClose": 24800.0,
            "fiftyTwoWeekHigh": 26200.0,
            "fiftyTwoWeekLow": 21800.0,
            "currency": "INR",
        }
        with patch("yfinance.Ticker", return_value=fake_ticker):
            live = json.loads(await mcp_server.get_live_market_data("NIFTY50"))
        self.assertEqual(live["live_data"][0]["symbol"], "^NSEI")
        self.assertEqual(live["live_data"][0]["current_price"], 25000.0)


class TestAgentWiredToMCP(unittest.TestCase):
    def test_agent_graph_uses_granular_mcp_tools_without_atomic_decomposer(self) -> None:
        tools = agent_tools.get_agent_tools()
        tool_names = {t.name for t in tools}
        self.assertIn("get_financial_summary", tool_names)
        self.assertIn("search_company_documents", tool_names)
        self.assertIn("resolve_stock_symbol", tool_names)
        self.assertNotIn("get_financial_data", tool_names)

        # Ensure graph builds cleanly with MCP tools (mocking ChatGroq + create_react_agent)
        fake_agent = MagicMock()
        with patch.dict("os.environ", {"GROQ_API_KEY": "test-key"}), \
             patch("config.settings.GROQ_API_KEY", "test-key"), \
             patch.object(agent_graph, "_cached_llm", None), \
             patch("agent.graph.ChatGroq", return_value=MagicMock()), \
             patch("agent.graph.create_react_agent", return_value=fake_agent) as mock_create:
            built = agent_graph.get_agent_graph("Compare HAL and Apollo Micro Systems revenue")

        self.assertIs(built, fake_agent)
        passed_tools = mock_create.call_args.kwargs["tools"]
        self.assertEqual({t.name for t in passed_tools}, tool_names)

    def test_fast_pipeline_financial_data_adapter_uses_mcp_only(self) -> None:
        mock_summary = json.dumps({
            "symbol": "HAL",
            "profile": {"sector": "Capital Goods", "market_cap_cr": 300000.0},
            "profit_loss": [{"period_end": "2026-03-31", "fiscal_year": "FY2026", "sales": 33089.0, "net_profit": 8000.0}],
            "balance_sheet": [{"period_end": "2026-03-31", "total_equity": 30000.0, "borrowings": 0.0}],
            "cash_flow": [{"period_end": "2026-03-31", "cfo": 9000.0, "free_cash_flow": 7000.0}],
            "derived_ratios_by_period": {"2026-03-31": {"EBITDA": 9788.0, "ROE": 26.67}},
            "growth_metrics": {"sales_cagr_3y": 11.0},
        })

        with patch.object(mcp_server, "get_financial_summary", return_value=mock_summary) as mock_fn:
            res = agent_tools.get_financial_data.invoke({
                "symbols": ["HAL"],
                "metric_query": "HAL EBITDA and ROE for FY2026",
            })

        mock_fn.assert_called_once_with("HAL", years=[2026], period_type="annual", consolidated=True)
        self.assertIn("33089.0", res)
        self.assertIn("9788.0", res)
        self.assertIn("Computed Financial Ratios", res)

    def test_legacy_atomic_decomposer_removed_and_rag_engine_fallback_works(self) -> None:
        import importlib
        for legacy_pkg in ("decomposer", "synthesis", "fusion", "rag.agentic_retriever", "rag.section_router", "rag.retriever_openkb", "utils.query_metrics"):
            with self.assertRaises(ModuleNotFoundError):
                importlib.import_module(legacy_pkg)

        from rag import rag_engine
        self.assertFalse(hasattr(rag_engine, "_get_synthesis_pipeline"))

        mock_summary = json.dumps({
            "symbol": "APOLLO",
            "profile": {"sector": "Capital Goods", "market_cap_cr": 15097.0},
            "profit_loss": [{"period_end": "2026-03-31", "fiscal_year": "FY2026", "sales": 904.0}],
            "balance_sheet": [],
            "cash_flow": [],
            "derived_ratios_by_period": {"2026-03-31": {"EBITDA": 218.0, "ROE": 8.15}},
            "growth_metrics": {},
        })
        fake_entry = SimpleNamespace(
            id="groq-test", label="Groq Test", provider="groq",
            model="openai/gpt-oss-120b", api_key="k", api_url="http://x", max_context_chars=18000,
        )
        fake_llm_resp = {"choices": [{"message": {"content": "EBITDA was ₹218.0 Cr [SQL-1]."}}], "usage": {"total_tokens": 50}}
        with patch.object(mcp_server, "get_financial_summary", return_value=mock_summary), \
             patch.object(rag_engine, "build_provider_catalogue", return_value=[fake_entry]), \
             patch.object(rag_engine, "get_provider", return_value=[fake_entry]), \
             patch.object(rag_engine, "_call_with_retry", return_value=fake_llm_resp):
            resp = rag_engine.generate_answer(
                query="What was Apollo Micro Systems EBITDA in FY2026?",
                chunks=[],
                symbol="APOLLO",
                auto=True,
            )

        self.assertEqual(resp.pipeline_mode, "mcp_fallback")
        self.assertEqual(resp.sql_rows, 1)
        self.assertIn("218.0", resp.answer)

    def test_format_dict_table_keeps_eps_and_all_columns(self) -> None:
        row = {
            "period_end": "2026-03-31", "fiscal_year": "FY2026", "sales": 904, "expenses": 686,
            "operating_profit": 218, "opm_pct": 24, "other_income": 6, "interest": 47,
            "depreciation": 22, "profit_before_tax": 155, "tax_pct": 31, "net_profit": 107,
            "eps": 3.16, "dividend_payout_pct": 8,
        }
        md = agent_tools._format_dict_table("P&L", [row])
        self.assertIn("eps", md)
        self.assertIn("3.16", md)
        self.assertIn("dividend_payout_pct", md)


class TestFastPipelineWiring(unittest.IsolatedAsyncioTestCase):
    async def test_fast_pipeline_forwards_doc_type_and_year_async(self) -> None:
        from unittest.mock import AsyncMock
        from rag.fast_pipeline import FastRAGPipeline
        from rag.pageindex_tree import TreeReasoningResult

        pipe = FastRAGPipeline()
        fake_sql_tool = MagicMock()
        fake_sql_tool.ainvoke = AsyncMock(return_value="## APOLLO\nEBITDA: 218")
        with patch.object(pipe.reasoner, "retrieve", return_value=TreeReasoningResult()) as mock_ret, \
             patch("rag.fast_pipeline.get_financial_data", fake_sql_tool):
            ctx = await pipe._prepare_query_context(
                query="What was EBITDA and order book?",
                symbol="APOLLO",
                doc_type="concall",
                year=2026,
            )

        mock_ret.assert_called_once_with(query="What was EBITDA and order book?", symbol_filter=["APOLLO"], doc_type="concall", top_k=12, year=2026)
        fake_sql_tool.ainvoke.assert_awaited_once()
        sql_args = fake_sql_tool.ainvoke.await_args.args[0]
        self.assertIn("FY2026", sql_args["metric_query"])
        self.assertEqual(ctx["sources"][0]["year"], "FY2026")


if __name__ == "__main__":
    unittest.main()
