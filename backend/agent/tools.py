"""
tools.py — LangChain toolbox backed directly by the Financial-RAG MCP tools.

Both external MCP clients (via `backend/mcp_server.py`) and the internal
LangGraph ReAct agent / FastRAGPipeline share the exact same HTTP pooling,
entity resolution, Indian FY filtering, derived-metric calculation, and
PageIndex document search logic without going through regex AtomicDecomposer.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import json
import logging
import re
from typing import Any, Callable, Coroutine, Dict, List, Optional

from langchain_core.tools import StructuredTool
from pydantic import BaseModel, Field

try:
    import mcp_server as _mcp
except ImportError:
    from backend import mcp_server as _mcp

log = logging.getLogger(__name__)


# ── Sync/Async Bridge Helpers ────────────────────────────────────────────────

def _run_sync(coro_factory: Callable[[], Coroutine[Any, Any, Any]]) -> Any:
    """Execute an async MCP tool safely from sync callers and close temp loop HTTP clients."""
    async def _runner() -> Any:
        try:
            return await coro_factory()
        finally:
            await _mcp._close_loop_clients()

    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(_runner())

    # If a loop is already running on the current thread, run in a dedicated thread
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(lambda: asyncio.run(_runner())).result()


def _wrap_mcp_tool(
    async_fn: Callable[..., Coroutine[Any, Any, str]],
    *,
    name: str,
    description: str,
    args_schema: type[BaseModel],
) -> StructuredTool:
    """Create a LangChain StructuredTool exposing both sync func and native async coroutine."""
    def _sync_call(**kwargs: Any) -> str:
        return _run_sync(lambda: async_fn(**kwargs))

    return StructuredTool.from_function(
        func=_sync_call,
        coroutine=async_fn,
        name=name,
        description=description,
        args_schema=args_schema,
    )


# ── Pydantic Tool Schemas ────────────────────────────────────────────────────

class _ResolveSymbolInput(BaseModel):
    query: str = Field(description="Company name, alias, BSE scrip, or ISIN (e.g. 'Apollo Micro Systems', 'HAL').")


class _FinancialSummaryInput(BaseModel):
    symbol: str = Field(description="NSE stock ticker or company name (e.g. 'APOLLO', 'HAL').")
    years: Optional[List[int]] = Field(
        default=None,
        description="Optional Indian fiscal years to filter (e.g. [2024, 2025, 2026] where FY2026 ends 2026-03-31).",
    )
    period_type: str = Field(default="annual", description="annual | quarterly | ttm")
    consolidated: bool = Field(default=True, description="True for consolidated statements.")


class _StatementInput(BaseModel):
    symbol: str = Field(description="NSE stock ticker or company name (e.g. 'APOLLO', 'HAL').")
    period_type: Optional[str] = Field(default="annual", description="annual | quarterly | ttm")
    consolidated: Optional[bool] = Field(default=True, description="True for consolidated statements.")
    years: Optional[List[int]] = Field(default=None, description="Optional Indian fiscal years filter.")
    limit: int = Field(default=10, description="Max rows to fetch (default 10).")


class _QuarterlyInput(BaseModel):
    symbol: str = Field(description="NSE stock ticker or company name.")
    consolidated: Optional[bool] = Field(default=True, description="True for consolidated results.")
    years: Optional[List[int]] = Field(default=None, description="Optional Indian fiscal years filter.")
    limit: int = Field(default=12, description="Max quarters to fetch (default 12).")


class _SymbolOnlyLimitInput(BaseModel):
    symbol: str = Field(description="NSE stock ticker or company name.")
    limit: int = Field(default=10, description="Max rows to fetch.")


class _CorporateActionsInput(BaseModel):
    symbol: str = Field(description="NSE stock ticker or company name.")
    action_type: Optional[str] = Field(default=None, description="Optional filter: dividend | split | bonus.")
    limit: int = Field(default=20, description="Max rows to fetch.")


class _DateRangeMarketInput(BaseModel):
    symbol: str = Field(description="NSE stock ticker or company name.")
    from_date: Optional[str] = Field(default=None, description="Start date YYYY-MM-DD.")
    to_date: Optional[str] = Field(default=None, description="End date YYYY-MM-DD.")
    limit: int = Field(default=60, description="Max trading days to return.")


class _LivePriceInput(BaseModel):
    symbols: List[str] = Field(description="List of stock symbols or indices (e.g. ['HAL', 'APOLLO', 'NIFTY50']).")


class _DocSearchInput(BaseModel):
    symbols: List[str] = Field(
        default_factory=list,
        description="List of stock symbols to filter by (e.g. ['HAL']). Pass [] if unknown.",
    )
    query: str = Field(description="Topic or question to search inside Annual Reports & Concalls.")
    doc_type: str = Field(default="both", description="annual_report | concall | both")


class _FinancialDataInput(BaseModel):
    symbols: List[str] = Field(description="List of stock symbols (e.g. ['HAL', 'APOLLO']).")
    metric_query: str = Field(description="The financial metrics or period requested (e.g. 'revenue and EBITDA FY24-26').")


# ── Granular MCP-backed Tools for the ReAct Agent ────────────────────────────

resolve_stock_symbol_tool = _wrap_mcp_tool(
    _mcp.resolve_stock_symbol,
    name="resolve_stock_symbol",
    description="Resolve a company name, alias, BSE scrip code, or ISIN to its canonical NSE ticker.",
    args_schema=_ResolveSymbolInput,
)

get_financial_summary_tool = _wrap_mcp_tool(
    _mcp.get_financial_summary,
    name="get_financial_summary",
    description=(
        "Get a unified financial summary (Profile, P&L, Balance Sheet, Cash Flow, Growth CAGRs, "
        "and Python-computed EBITDA, EBIT, ROE, ROCE, Operating Margin, Net Margin, Debt/Equity, FCF Margin) "
        "in one call. Prefer this first for quantitative financial questions."
    ),
    args_schema=_FinancialSummaryInput,
)

get_profit_loss_tool = _wrap_mcp_tool(
    _mcp.get_profit_loss,
    name="get_profit_loss",
    description="Fetch Profit & Loss statements for a stock with optional Indian fiscal year filtering.",
    args_schema=_StatementInput,
)

get_balance_sheet_tool = _wrap_mcp_tool(
    _mcp.get_balance_sheet,
    name="get_balance_sheet",
    description="Fetch Balance Sheet statements (equity, borrowings, assets, cash) with optional FY filtering.",
    args_schema=_StatementInput,
)

get_cash_flow_tool = _wrap_mcp_tool(
    _mcp.get_cash_flow,
    name="get_cash_flow",
    description="Fetch Cash Flow statements (CFO, CFI, CFF, capex, free cash flow) with optional FY filtering.",
    args_schema=_StatementInput,
)

get_quarterly_results_tool = _wrap_mcp_tool(
    _mcp.get_quarterly_results,
    name="get_quarterly_results",
    description="Fetch quarterly financial results for a stock with optional Indian FY filtering.",
    args_schema=_QuarterlyInput,
)

get_growth_metrics_tool = _wrap_mcp_tool(
    _mcp.get_growth_metrics,
    name="get_growth_metrics",
    description="Fetch 3Y/5Y/10Y Sales, Profit, Stock CAGRs and ROE averages.",
    args_schema=_SymbolOnlyLimitInput,
)

get_shareholding_tool = _wrap_mcp_tool(
    _mcp.get_shareholding,
    name="get_shareholding",
    description="Fetch Promoter, FII, DII, and Public shareholding pattern.",
    args_schema=_SymbolOnlyLimitInput,
)

get_corporate_actions_tool = _wrap_mcp_tool(
    _mcp.get_corporate_actions,
    name="get_corporate_actions",
    description="Fetch corporate actions (dividends, stock splits, bonus issues).",
    args_schema=_CorporateActionsInput,
)

get_price_tool = _wrap_mcp_tool(
    _mcp.get_price,
    name="get_price",
    description="Fetch historical daily OHLCV prices for a stock.",
    args_schema=_DateRangeMarketInput,
)

get_technicals_tool = _wrap_mcp_tool(
    _mcp.get_technicals,
    name="get_technicals",
    description="Fetch historical technical indicators (RSI, MACD, SMA, Bollinger Bands).",
    args_schema=_DateRangeMarketInput,
)


# ── Custom Formatted Tools (Live Price, Document Citations, FastRAG Adapter) ─

async def _aget_live_price(symbols: List[str]) -> str:
    log.info("[tools] get_live_price invoked for %s", symbols)
    if not symbols:
        return "Error fetching live prices: No symbols provided."
    raw = await _mcp.get_live_market_data(",".join(symbols))
    try:
        parsed = json.loads(raw)
    except Exception:
        return raw
    if "error" in parsed:
        return f"Error fetching live prices: {parsed['error']}"

    output = "Live Market Data Results:\n"
    for r in parsed.get("live_data", []):
        if "error" in r:
            output += f"- {r['symbol']}: Error fetching data ({r['error']})\n"
        else:
            output += (
                f"- {r['symbol']}: ₹{r.get('current_price')} "
                f"(Day Change: {r.get('day_change_pct')}%, "
                f"52W High: {r.get('52_week_high')}, "
                f"52W Low: {r.get('52_week_low')})\n"
            )
    return output


get_live_price = StructuredTool.from_function(
    func=lambda symbols: _run_sync(lambda: _aget_live_price(symbols)),
    coroutine=_aget_live_price,
    name="get_live_price",
    description=(
        "Fetches the live, real-time market price and 52-week statistics for one or more stock symbols or indices. "
        "Use this ONLY when the user asks for current price, live price, or today's market performance."
    ),
    args_schema=_LivePriceInput,
)


async def _asearch_company_documents(
    symbols: List[str],
    query: str,
    doc_type: str = "both",
) -> str:
    log.info("[tools] search_company_documents invoked for %s with query: %s", symbols, query)
    raw = await _mcp.search_company_documents(
        query=query,
        symbols=symbols or None,
        doc_type=doc_type,
        top_k=6,
        use_llm_tree=True,
    )
    try:
        parsed = json.loads(raw)
    except Exception:
        return raw

    results = parsed.get("results") or []
    if not results:
        return f"No relevant documents found for {symbols} matching your query."

    max_chars = 24000
    output = f"Document Search Results for {symbols or parsed.get('symbols_searched')}:\n\n"
    for i, item in enumerate(results, 1):
        chunk_text = (
            f"[SRC-{i}] ({item.get('doc_type', 'Unknown')} - {item.get('year', 'Unknown')} - "
            f"Page {item.get('page', 1)} - Section: {item.get('heading', 'Section')}) ---\n"
            f"{str(item.get('text', ''))[:2500]}\n\n"
        )
        if len(output) + len(chunk_text) > max_chars:
            output += f"\n... [Truncated {len(results) - i + 1} remaining chunks to fit token limits]\n"
            break
        output += chunk_text
    return output


search_company_documents = StructuredTool.from_function(
    func=lambda symbols, query, doc_type="both": _run_sync(
        lambda: _asearch_company_documents(symbols, query, doc_type)
    ),
    coroutine=_asearch_company_documents,
    name="search_company_documents",
    description=(
        "Searches Annual Reports and Concall Transcripts for qualitative insights, strategy, "
        "management commentary, order book, risks, and guidance."
    ),
    args_schema=_DocSearchInput,
)


def _extract_fy_years_from_query(query: str) -> Optional[List[int]]:
    """Lightweight Indian FY extractor for FastRAGPipeline (replaces full regex decomposer)."""
    q = (query or "").upper()
    years: set[int] = set()

    def _norm(s: str) -> Optional[int]:
        n = int(s)
        if n < 100:
            n += 2000
        return n if 2000 <= n <= 2099 else None

    for m in re.finditer(
        r"(?:BETWEEN|FROM)?\s*(?:FY|FINANCIAL\s+YEAR)?\s*(\d{2,4})\s*(?:TO|-|–|AND|THROUGH)\s*(?:FY|FINANCIAL\s+YEAR)?\s*(\d{2,4})",
        q,
    ):
        y1, y2 = _norm(m.group(1)), _norm(m.group(2))
        if y1 and y2 and y1 <= y2 and (y2 - y1) <= 15:
            years.update(range(y1, y2 + 1))

    for m in re.finditer(r"FY\s*(\d{2,4})", q):
        y = _norm(m.group(1))
        if y:
            years.add(y)

    # Calendar month + year (e.g. "September 2026" -> Indian FY2027, Apr-Dec belongs to YYYY+1)
    for m in re.finditer(
        r"\b(?:APR(?:IL)?|MAY|JUN(?:E)?|JUL(?:Y)?|AUG(?:UST)?|SEP(?:T(?:EMBER)?)?|OCT(?:OBER)?|NOV(?:EMBER)?|DEC(?:EMBER)?)\s+(20\d{2})\b",
        q,
    ):
        yr_cal = int(m.group(1))
        years.add(yr_cal + 1)
        years.add(yr_cal)

    for m in re.finditer(r"\b(20\d{2})\b", q):
        years.add(int(m.group(1)))

    return sorted(years) if years else None


def _format_dict_table(title: str, rows: List[Dict[str, Any]], max_cols: int = 20) -> str:
    if not rows:
        return ""
    keys: List[str] = []
    for priority_key in ("fiscal_year", "period_end", "as_of_date", "action_date"):
        if any(priority_key in r for r in rows):
            keys.append(priority_key)
    for r in rows:
        for k in r.keys():
            if k not in keys and k not in {"symbol", "is_consolidated", "period_type"}:
                keys.append(k)
    keys = keys[:max_cols]
    if not keys:
        return ""
    lines = [f"### {title}", "| " + " | ".join(keys) + " |", "| " + " | ".join(["---"] * len(keys)) + " |"]
    for r in rows:
        vals = [str(r.get(k, "—")) for k in keys]
        lines.append("| " + " | ".join(vals) + " |")
    return "\n".join(lines)


async def _afetch_symbol_markdown(sym: str, metric_query: str, years: Optional[List[int]]) -> str:
    q_low = (metric_query or "").lower()
    want_quarterly = any(w in q_low for w in ("quarter", "qtr", "qoq", "q1", "q2", "q3", "q4"))
    want_shareholding = any(w in q_low for w in ("shareholding", "promoter", "fii", "dii", "ownership"))
    want_actions = any(w in q_low for w in ("dividend", "bonus", "split", "buyback"))

    tasks: Dict[str, Any] = {
        "summary": _mcp.get_financial_summary(sym, years=years, period_type="annual", consolidated=True),
    }
    if want_quarterly:
        tasks["quarterly"] = _mcp.get_quarterly_results(sym, years=years, limit=8)
    if want_shareholding:
        tasks["shareholding"] = _mcp.get_shareholding(sym, limit=6)
    if want_actions:
        tasks["actions"] = _mcp.get_corporate_actions(sym, limit=10)

    raw_results = await asyncio.gather(*tasks.values())
    parsed = {name: json.loads(raw) for name, raw in zip(tasks.keys(), raw_results)}

    summary = parsed["summary"]
    if "error" in summary and not summary.get("profit_loss"):
        return ""

    parts: List[str] = []
    profile = summary.get("profile") or {}
    header = f"## {summary.get('symbol', sym)}"
    if profile.get("sector") or profile.get("market_cap_cr"):
        header += f" (Sector: {profile.get('sector', 'N/A')}, Market Cap: ₹{profile.get('market_cap_cr', 'N/A')} Cr)"
    parts.append(header)

    if summary.get("profit_loss"):
        parts.append(_format_dict_table("Annual Profit & Loss (₹ Cr, EPS in ₹)", summary["profit_loss"]))
    if summary.get("derived_ratios_by_period"):
        ratio_rows = [
            {"period_end": period, **vals}
            for period, vals in sorted(summary["derived_ratios_by_period"].items(), reverse=True)
            if vals
        ]
        if ratio_rows:
            parts.append(_format_dict_table("Computed Financial Ratios (Python-verified)", ratio_rows))
    if summary.get("balance_sheet"):
        parts.append(_format_dict_table("Annual Balance Sheet (₹ Cr)", summary["balance_sheet"]))
    if summary.get("cash_flow"):
        parts.append(_format_dict_table("Annual Cash Flow (₹ Cr)", summary["cash_flow"]))
    if summary.get("growth_metrics"):
        parts.append(_format_dict_table("Growth CAGRs & ROE Averages (%)", [summary["growth_metrics"]]))
    if want_quarterly and parsed.get("quarterly", {}).get("data"):
        parts.append(_format_dict_table("Quarterly Results (₹ Cr)", parsed["quarterly"]["data"][:6]))
    if want_shareholding and parsed.get("shareholding", {}).get("data"):
        parts.append(_format_dict_table("Shareholding Pattern (%)", parsed["shareholding"]["data"][:4]))
    if want_actions and parsed.get("actions", {}).get("data"):
        parts.append(_format_dict_table("Corporate Actions", parsed["actions"]["data"][:6]))

    return "\n\n".join(p for p in parts if p)


async def _aget_financial_data(symbols: List[str], metric_query: str) -> str:
    log.info("[tools] get_financial_data (MCP-backed) for %s | query=%r", symbols, metric_query)
    if not symbols:
        return "No structured financial data was found for this query."
    years = _extract_fy_years_from_query(metric_query)
    try:
        sections = await asyncio.gather(
            *(_afetch_symbol_markdown(sym, metric_query, years) for sym in symbols)
        )
        combined = "\n\n".join(s for s in sections if s.strip())
        if not combined.strip():
            return "No structured financial data was found for this query."
        return combined
    except Exception as exc:
        log.error("[tools] get_financial_data error: %s", exc)
        return f"Error retrieving financial data: {exc}"


get_financial_data = StructuredTool.from_function(
    func=lambda symbols, metric_query: _run_sync(lambda: _aget_financial_data(symbols, metric_query)),
    coroutine=_aget_financial_data,
    name="get_financial_data",
    description=(
        "Fetches structured audited financial data (P&L, Balance Sheet, Cash Flow, Growth CAGRs, "
        "and computed EBITDA/ROE/ROCE/Margins/Debt-Equity) directly via the MCP data layer."
    ),
    args_schema=_FinancialDataInput,
)


def get_agent_tools() -> List[StructuredTool]:
    """Return the granular MCP-backed toolset for the LangGraph ReAct agent."""
    return [
        resolve_stock_symbol_tool,
        get_financial_summary_tool,
        get_profit_loss_tool,
        get_balance_sheet_tool,
        get_cash_flow_tool,
        get_quarterly_results_tool,
        get_growth_metrics_tool,
        get_shareholding_tool,
        get_corporate_actions_tool,
        get_price_tool,
        get_technicals_tool,
        get_live_price,
        search_company_documents,
    ]
