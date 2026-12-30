"""
MCP Server for Financial-Rag
============================
Exposes quantitative financial statements, deterministic derived ratios,
entity resolution, live market data, macro indicators, and PageIndex
document tree-reasoning search via FastMCP (stdio, SSE, and streamable-http).

Run:
    python backend/mcp_server.py              # stdio (default)
    python backend/mcp_server.py --sse        # SSE on port 8100
    python backend/mcp_server.py --http       # Streamable HTTP on port 8100
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import sys
import weakref
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx
from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations

# Ensure `backend/` is importable regardless of the caller's working directory
_BACKEND_DIR = Path(__file__).resolve().parent
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))

# Configure logging strictly to stderr so stdio MCP JSON-RPC output stays clean
logger = logging.getLogger("mcp-financial-rag")
if not logger.handlers:
    _handler = logging.StreamHandler(sys.stderr)
    _handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s"))
    logger.addHandler(_handler)
    logger.setLevel(logging.INFO)
logger.propagate = False

# ── Configuration ────────────────────────────────────────────────────────────
try:
    from config.settings import FINRAG_API_BASE
    API_BASE = FINRAG_API_BASE
except ImportError:
    API_BASE = os.getenv(
        "FINRAG_API_BASE",
        "https://zhwbvtkibdyhjy42gubo3qbsxq0pifuv.lambda-url.ap-south-1.on.aws",
    )

MCP_PORT = 8100
_TRANSIENT_STATUS_CODES = frozenset({502, 503, 504})
_NOISE_FIELDS = frozenset({
    "id",
    "screener_id",
    "created_at",
    "updated_at",
    "completeness_pct",
    "data_source",
    "is_audited",
})
_RO_INTERNAL = ToolAnnotations(readOnlyHint=True, idempotentHint=True, openWorldHint=False)
_RO_EXTERNAL = ToolAnnotations(readOnlyHint=True, idempotentHint=True, openWorldHint=True)

_INSTRUCTIONS = (
    "Indian equity research tools backed by audited financial statements, computed ratios, "
    "live NSE/BSE market quotes, macro indicators, and PageIndex annual report / concall search. "
    "Workflow tips: (1) If the user gives a company name instead of an NSE ticker, call "
    "resolve_stock_symbol (or pass the name directly—stock tools auto-resolve aliases). "
    "(2) Use get_financial_summary for multi-statement overview + pre-computed EBITDA, EBIT, "
    "ROE, ROCE, margins, Debt/Equity, and growth CAGRs in one call. "
    "(3) Use search_company_documents for qualitative management commentary, guidance, order book, "
    "and risks from annual reports and concalls. "
    "(4) Indian fiscal years run April–March (e.g., period_end 2025-03-31 is FY2025)."
)


# ── Pooled HTTP Client (per-loop safe) ───────────────────────────────────────

_LOOP_CLIENTS: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, httpx.AsyncClient] = (
    weakref.WeakKeyDictionary()
)


def _create_async_client() -> httpx.AsyncClient:
    return httpx.AsyncClient(
        base_url=API_BASE.rstrip("/"),
        timeout=httpx.Timeout(30.0, connect=10.0),
        limits=httpx.Limits(max_connections=20, max_keepalive_connections=10),
    )


async def _get_client() -> httpx.AsyncClient:
    loop = asyncio.get_running_loop()
    client = _LOOP_CLIENTS.get(loop)
    if client is None or client.is_closed:
        client = _create_async_client()
        _LOOP_CLIENTS[loop] = client
    return client


async def _close_loop_clients() -> None:
    loop = asyncio.get_running_loop()
    client = _LOOP_CLIENTS.pop(loop, None)
    if client is not None and not client.is_closed:
        await client.aclose()


@asynccontextmanager
async def _lifespan(_app: FastMCP):
    await _get_client()
    try:
        yield
    finally:
        await _close_loop_clients()


# ── MCP App ──────────────────────────────────────────────────────────────────
mcp = FastMCP(
    "Financial-RAG",
    instructions=_INSTRUCTIONS,
    lifespan=_lifespan,
)


# ── Shared Helpers ───────────────────────────────────────────────────────────

def _dumps(payload: Any) -> str:
    """Compact JSON encoding to minimize LLM token overhead."""
    return json.dumps(payload, separators=(",", ":"), ensure_ascii=False)


def _extract_error_detail(resp: httpx.Response) -> str:
    try:
        body = resp.json()
        if isinstance(body, dict) and "detail" in body:
            return str(body["detail"])
        return _dumps(body)[:300]
    except Exception:
        return (resp.text or "")[:300]


_API_SYMBOL_ALIASES: dict[str, str] = {
    "TVSMOTOR": "TVS",
}


async def _get(path: str, params: dict[str, Any] | None = None) -> dict[str, Any] | list[Any]:
    """GET from the Financial-RAG REST backend using the pooled AsyncClient with 1 transient retry."""
    if path.startswith("/api/v1/stocks/"):
        parts = path.split("/")
        if len(parts) >= 5 and parts[4].upper() in _API_SYMBOL_ALIASES:
            parts[4] = _API_SYMBOL_ALIASES[parts[4].upper()]
            path = "/".join(parts)
    clean_params = {k: v for k, v in (params or {}).items() if v is not None}
    last_error: dict[str, Any] | None = None

    for attempt in range(2):
        try:
            client = await _get_client()
            resp = await client.get(path, params=clean_params)
            if resp.status_code == 200:
                try:
                    return resp.json()
                except ValueError as exc:
                    return {"error": "Invalid JSON response", "detail": str(exc)}

            detail = _extract_error_detail(resp)
            err: dict[str, Any] = {
                "error": f"API Error {resp.status_code}",
                "status_code": resp.status_code,
                "detail": detail,
            }
            if resp.status_code == 404 and "/api/v1/stocks/" in path:
                err["hint"] = "Ticker may be missing or misnamed; use resolve_stock_symbol or list_stocks."

            if resp.status_code in _TRANSIENT_STATUS_CODES and attempt == 0:
                last_error = err
                await asyncio.sleep(0.25)
                continue
            return err
        except (httpx.TimeoutException, httpx.RequestError) as exc:
            last_error = {
                "error": type(exc).__name__,
                "detail": str(exc),
                "path": path,
            }
            if attempt == 0:
                await asyncio.sleep(0.25)
                continue
            return last_error

    return last_error or {"error": "Unknown request failure", "path": path}


def _normalize_symbol(symbol: str) -> str:
    """Normalize NSE/BSE ticker or resolve company name/ISIN/scrip via EntityRegistry."""
    raw = (symbol or "").strip()
    if not raw:
        return ""

    stripped = re.sub(r"\.(NS|BO)$", "", raw, flags=re.IGNORECASE).strip()
    upper = stripped.upper()

    # Exact short ticker check against EntityRegistry before fuzzy company matching
    try:
        from agent.entity_registry import get_registry, resolve_entity

        reg = get_registry()
        if upper in reg.entities:
            return upper
        # Prefer explicit registry resolution for names, aliases, ISINs, or BSE scrips
        resolved = resolve_entity(stripped)
        if resolved:
            return resolved[0].upper()
    except Exception as exc:
        logger.debug("Entity resolution fallback for %r: %s", symbol, exc)

    return upper


def _date_to_indian_fy(raw_date: Any) -> int | None:
    """Convert YYYY-MM-DD to Indian fiscal year (Apr–Mar convention)."""
    if not raw_date:
        return None
    try:
        parts = str(raw_date)[:10].split("-")
        y, m = int(parts[0]), int(parts[1])
        return y + 1 if m >= 4 else y
    except (ValueError, IndexError):
        return None


def _clean_row(row: dict[str, Any], *, date_key: str | None = None) -> dict[str, Any]:
    """Strip DB housekeeping columns and null values; annotate Indian fiscal year."""
    cleaned: dict[str, Any] = {}
    for k, v in row.items():
        if k in _NOISE_FIELDS or v is None:
            continue
        cleaned[k] = v

    # Balance sheet rows often omit total_equity when equity_capital + reserves exist
    if "total_equity" not in cleaned and ("equity_capital" in cleaned or "reserves" in cleaned):
        eq_cap = cleaned.get("equity_capital") or 0
        reserves = cleaned.get("reserves") or 0
        if isinstance(eq_cap, (int, float)) and isinstance(reserves, (int, float)):
            cleaned["total_equity"] = round(float(eq_cap) + float(reserves), 2)

    if date_key and date_key in cleaned:
        fy = _date_to_indian_fy(cleaned[date_key])
        if fy is not None:
            cleaned["fiscal_year"] = f"FY{fy}"
    return cleaned


def _filter_and_clean_rows(
    rows: list[dict[str, Any]],
    *,
    years: list[int] | None = None,
    date_key: str = "period_end",
) -> list[dict[str, Any]]:
    year_set = {int(y) for y in years} if years else None
    out: list[dict[str, Any]] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        if year_set is not None:
            fy = _date_to_indian_fy(row.get(date_key))
            if fy is None or fy not in year_set:
                continue
        out.append(_clean_row(row, date_key=date_key))
    return out


def _extract_rows(payload: dict[str, Any] | list[Any]) -> list[dict[str, Any]]:
    if isinstance(payload, list):
        return [r for r in payload if isinstance(r, dict)]
    if isinstance(payload, dict):
        data = payload.get("data")
        if isinstance(data, list):
            return [r for r in data if isinstance(r, dict)]
        if isinstance(data, dict):
            return [data]
    return []


async def _fetch_statement(
    endpoint_suffix: str,
    symbol: str,
    *,
    years: list[int] | None = None,
    date_key: str = "period_end",
    params: dict[str, Any] | None = None,
    limit: int = 20,
    offset: int = 0,
) -> dict[str, Any]:
    sym = _normalize_symbol(symbol)
    if not sym:
        return {"error": "Invalid symbol", "detail": "A non-empty stock symbol is required."}

    req_limit = max(limit, 40) if years else limit
    query_params = dict(params or {})
    query_params["limit"] = req_limit
    query_params["offset"] = offset

    raw = await _get(f"/api/v1/stocks/{sym}/{endpoint_suffix}", query_params)
    if isinstance(raw, dict) and "error" in raw:
        return raw

    cleaned = _filter_and_clean_rows(_extract_rows(raw), years=years, date_key=date_key)
    res: dict[str, Any] = {
        "symbol": sym,
        "count": len(cleaned),
        "data": cleaned,
    }
    if years:
        res["filtered_fiscal_years"] = [f"FY{int(y)}" for y in sorted(set(years))]
    return res


def _fetch_yfinance_quote(ticker_str: str) -> dict[str, Any]:
    """Blocking yfinance quote fetch — run only via asyncio.to_thread."""
    import yfinance as yf

    try:
        info = yf.Ticker(ticker_str).info
        current = info.get("currentPrice") or info.get("regularMarketPrice")
        prev_close = info.get("previousClose") or info.get("regularMarketPreviousClose")
        day_change_pct = (
            round((current - prev_close) / prev_close * 100, 2)
            if current and prev_close
            else None
        )
        return {
            "symbol": ticker_str,
            "name": info.get("shortName") or info.get("longName", ticker_str),
            "current_price": current,
            "previous_close": prev_close,
            "day_change_pct": day_change_pct,
            "day_high": info.get("dayHigh") or info.get("regularMarketDayHigh"),
            "day_low": info.get("dayLow") or info.get("regularMarketDayLow"),
            "52_week_high": info.get("fiftyTwoWeekHigh"),
            "52_week_low": info.get("fiftyTwoWeekLow"),
            "market_cap": info.get("marketCap"),
            "volume": info.get("volume") or info.get("regularMarketVolume"),
            "currency": info.get("currency", "INR"),
        }
    except Exception as exc:
        return {"symbol": ticker_str, "error": str(exc)}


# ═══════════════════════════════════════════════════════════════════════════════
# ENTITY RESOLUTION & COMPOSITE FINANCIAL SUMMARY
# ═══════════════════════════════════════════════════════════════════════════════

@mcp.tool(annotations=_RO_INTERNAL)
async def resolve_stock_symbol(query: str) -> str:
    """
    Resolve a company name, alias, BSE scrip code, or ISIN to its canonical NSE ticker.

    Args:
        query: Company name, nickname, ISIN, BSE scrip, or query text
               (e.g. 'Apollo Micro Systems', 'Tata Consultancy', '532725', 'HAL')
    """
    raw = (query or "").strip()
    if not raw:
        return _dumps({"found": False, "error": "Empty query"})

    sym = _normalize_symbol(raw)
    company_name = sym
    try:
        from agent.entity_registry import get_registry, resolve_entity

        reg = get_registry()
        resolved = resolve_entity(raw)
        if resolved:
            sym, company_name = resolved
        elif sym in reg.entities:
            company_name = reg.entities[sym].get("name", sym)
        else:
            sym = ""
    except Exception as exc:
        logger.debug("resolve_stock_symbol registry check failed: %s", exc)

    if not sym:
        return _dumps({"found": False, "query": raw})

    stock_meta = await _get(f"/api/v1/stocks/{sym}")
    in_db = isinstance(stock_meta, dict) and "error" not in stock_meta
    out: dict[str, Any] = {
        "found": True,
        "symbol": sym,
        "company_name": company_name,
        "in_financial_db": in_db,
    }
    if in_db:
        out["sector"] = stock_meta.get("sector")
        out["industry"] = stock_meta.get("industry")
        out["market_cap_cr"] = stock_meta.get("market_cap_cr")
    return _dumps(out)


@mcp.tool(annotations=_RO_INTERNAL)
async def get_financial_summary(
    symbol: str,
    years: list[int] | None = None,
    period_type: str = "annual",
    consolidated: bool = True,
) -> str:
    """
    Get a unified financial summary for a stock in one call: profile, P&L, Balance Sheet,
    Cash Flow, Growth CAGRs, and Python-computed derived ratios (EBITDA, EBIT, ROE, ROCE,
    Operating Margin, Net Margin, Debt/Equity, FCF Margin).

    Args:
        symbol: Stock ticker or company name (e.g. APOLLO, HAL, 'Apollo Micro Systems')
        years: Optional Indian fiscal years to filter (e.g. [2024, 2025, 2026];
               FY2026 ends 2026-03-31). Defaults to the latest 4 periods when omitted.
        period_type: annual | quarterly | ttm (default annual)
        consolidated: True for consolidated statements (default True)
    """
    sym = _normalize_symbol(symbol)
    if not sym:
        return _dumps({"error": "Invalid symbol", "detail": "A stock symbol or company name is required."})

    req_limit = 40 if years else 6
    pl_path = "quarterly" if period_type == "quarterly" else "profit-loss"
    pl_params = {"consolidated": consolidated, "limit": req_limit}
    if period_type != "quarterly":
        pl_params["period_type"] = period_type

    profile_task = _get(f"/api/v1/stocks/{sym}")
    pl_task = _get(f"/api/v1/stocks/{sym}/{pl_path}", pl_params)
    bs_task = _get(f"/api/v1/stocks/{sym}/balance-sheet", {"period_type": "annual", "consolidated": consolidated, "limit": req_limit})
    cf_task = _get(f"/api/v1/stocks/{sym}/cash-flow", {"period_type": "annual", "consolidated": consolidated, "limit": req_limit})
    growth_task = _get(f"/api/v1/stocks/{sym}/growth", {"limit": 1})

    profile_raw, pl_raw, bs_raw, cf_raw, growth_raw = await asyncio.gather(
        profile_task, pl_task, bs_task, cf_task, growth_task
    )

    # Surface 404 early if stock does not exist in SQL DB
    if isinstance(pl_raw, dict) and "error" in pl_raw and pl_raw.get("status_code") == 404:
        return _dumps(pl_raw)

    errors: dict[str, Any] = {}
    for label, payload in (("profit_loss", pl_raw), ("balance_sheet", bs_raw), ("cash_flow", cf_raw), ("growth", growth_raw)):
        if isinstance(payload, dict) and "error" in payload:
            errors[label] = payload.get("detail") or payload.get("error")

    max_rows = None if years else 4
    pl_rows = _filter_and_clean_rows(_extract_rows(pl_raw), years=years, date_key="period_end")[:max_rows]
    bs_rows = _filter_and_clean_rows(_extract_rows(bs_raw), years=years, date_key="period_end")[:max_rows]
    cf_rows = _filter_and_clean_rows(_extract_rows(cf_raw), years=years, date_key="period_end")[:max_rows]
    growth_rows = _filter_and_clean_rows(_extract_rows(growth_raw), date_key="as_of_date")[:1]

    if errors and not (pl_rows or bs_rows or cf_rows):
        return _dumps({"error": "Upstream financial API failure", "symbol": sym, "details": errors})

    derived_ratios: dict[str, dict[str, float]] = {}
    try:
        from schema_bridge.metric_computer import compute_metrics
        derived_ratios = compute_metrics(pl_rows, bs_rows, cf_rows)
    except Exception as exc:
        logger.warning("compute_metrics failed for %s: %s", sym, exc)

    profile: dict[str, Any] = {}
    if isinstance(profile_raw, dict) and "error" not in profile_raw:
        profile = _clean_row(profile_raw)

    summary_payload: dict[str, Any] = {
        "symbol": sym,
        "period_type": period_type,
        "consolidated": consolidated,
        "profile": profile,
        "profit_loss": pl_rows,
        "balance_sheet": bs_rows,
        "cash_flow": cf_rows,
        "derived_ratios_by_period": derived_ratios,
        "growth_metrics": growth_rows[0] if growth_rows else {},
    }
    if errors:
        summary_payload["partial_errors"] = errors
    return _dumps(summary_payload)


# ═══════════════════════════════════════════════════════════════════════════════
# FINANCIALS
# ═══════════════════════════════════════════════════════════════════════════════

@mcp.tool(annotations=_RO_INTERNAL)
async def get_profit_loss(
    symbol: str,
    period_type: str | None = None,
    consolidated: bool | None = None,
    years: list[int] | None = None,
    limit: int = 20,
    offset: int = 0,
) -> str:
    """
    Profit & Loss statements for a stock.

    Args:
        symbol: Stock ticker or company name (e.g. APOLLO, HAL)
        period_type: annual | quarterly | ttm
        consolidated: True for consolidated statements
        years: Optional Indian fiscal years filter (e.g. [2024, 2025, 2026])
        limit: Max rows (1-100, default 20)
        offset: Pagination offset
    """
    res = await _fetch_statement(
        "profit-loss",
        symbol,
        years=years,
        params={"period_type": period_type, "consolidated": consolidated},
        limit=limit,
        offset=offset,
    )
    return _dumps(res)


@mcp.tool(annotations=_RO_INTERNAL)
async def get_profit_loss_items(
    symbol: str,
    period_type: str | None = None,
    period_end: str | None = None,
    parent_label: str | None = None,
    limit: int = 100,
    offset: int = 0,
) -> str:
    """
    Profit & Loss expandable sub-items (line-item detail).

    Args:
        symbol: Stock ticker or company name
        period_type: annual | quarterly | ttm
        period_end: Filter by period end date (YYYY-MM-DD)
        parent_label: Filter by parent line-item label
        limit: Max rows (1-500, default 100)
        offset: Pagination offset
    """
    sym = _normalize_symbol(symbol)
    data = await _get(
        f"/api/v1/stocks/{sym}/profit-loss/items",
        {"period_type": period_type, "period_end": period_end, "parent_label": parent_label, "limit": limit, "offset": offset},
    )
    return _dumps(data)


@mcp.tool(annotations=_RO_INTERNAL)
async def get_balance_sheet(
    symbol: str,
    period_type: str | None = None,
    consolidated: bool | None = None,
    years: list[int] | None = None,
    limit: int = 20,
    offset: int = 0,
) -> str:
    """
    Balance sheet statements for a stock.

    Args:
        symbol: Stock ticker or company name (e.g. APOLLO, HAL)
        period_type: annual | quarterly
        consolidated: True for consolidated statements
        years: Optional Indian fiscal years filter (e.g. [2024, 2025, 2026])
        limit: Max rows (1-100, default 20)
        offset: Pagination offset
    """
    res = await _fetch_statement(
        "balance-sheet",
        symbol,
        years=years,
        params={"period_type": period_type, "consolidated": consolidated},
        limit=limit,
        offset=offset,
    )
    return _dumps(res)


@mcp.tool(annotations=_RO_INTERNAL)
async def get_balance_sheet_items(
    symbol: str,
    period_type: str | None = None,
    period_end: str | None = None,
    parent_label: str | None = None,
    limit: int = 100,
    offset: int = 0,
) -> str:
    """
    Balance sheet expandable sub-items (line-item detail).

    Args:
        symbol: Stock ticker or company name
        period_type: annual | quarterly
        period_end: Filter by period end date (YYYY-MM-DD)
        parent_label: Filter by parent line-item label
        limit: Max rows (1-500, default 100)
        offset: Pagination offset
    """
    sym = _normalize_symbol(symbol)
    data = await _get(
        f"/api/v1/stocks/{sym}/balance-sheet/items",
        {"period_type": period_type, "period_end": period_end, "parent_label": parent_label, "limit": limit, "offset": offset},
    )
    return _dumps(data)


@mcp.tool(annotations=_RO_INTERNAL)
async def get_cash_flow(
    symbol: str,
    period_type: str | None = None,
    consolidated: bool | None = None,
    years: list[int] | None = None,
    limit: int = 20,
    offset: int = 0,
) -> str:
    """
    Cash flow statements for a stock (CFO, CFI, CFF, capex, FCF).

    Args:
        symbol: Stock ticker or company name (e.g. APOLLO, HAL)
        period_type: annual | quarterly | ttm
        consolidated: True for consolidated statements
        years: Optional Indian fiscal years filter (e.g. [2024, 2025, 2026])
        limit: Max rows (1-100, default 20)
        offset: Pagination offset
    """
    res = await _fetch_statement(
        "cash-flow",
        symbol,
        years=years,
        params={"period_type": period_type, "consolidated": consolidated},
        limit=limit,
        offset=offset,
    )
    return _dumps(res)


@mcp.tool(annotations=_RO_INTERNAL)
async def get_cash_flow_items(
    symbol: str,
    period_type: str | None = None,
    period_end: str | None = None,
    parent_label: str | None = None,
    limit: int = 100,
    offset: int = 0,
) -> str:
    """
    Cash flow expandable sub-items (line-item detail).

    Args:
        symbol: Stock ticker or company name
        period_type: annual | quarterly | ttm
        period_end: Filter by period end date (YYYY-MM-DD)
        parent_label: Filter by parent line-item label
        limit: Max rows (1-500, default 100)
        offset: Pagination offset
    """
    sym = _normalize_symbol(symbol)
    data = await _get(
        f"/api/v1/stocks/{sym}/cash-flow/items",
        {"period_type": period_type, "period_end": period_end, "parent_label": parent_label, "limit": limit, "offset": offset},
    )
    return _dumps(data)


@mcp.tool(annotations=_RO_INTERNAL)
async def get_quarterly_results(
    symbol: str,
    consolidated: bool | None = None,
    years: list[int] | None = None,
    limit: int = 20,
    offset: int = 0,
) -> str:
    """
    Quarterly results for a stock.

    Args:
        symbol: Stock ticker or company name (e.g. APOLLO, HAL)
        consolidated: True for consolidated statements
        years: Optional Indian fiscal years filter (e.g. [2025, 2026])
        limit: Max rows (1-100, default 20)
        offset: Pagination offset
    """
    res = await _fetch_statement(
        "quarterly",
        symbol,
        years=years,
        params={"consolidated": consolidated},
        limit=limit,
        offset=offset,
    )
    return _dumps(res)


@mcp.tool(annotations=_RO_INTERNAL)
async def get_quarterly_items(
    symbol: str,
    period_end: str | None = None,
    parent_label: str | None = None,
    limit: int = 100,
    offset: int = 0,
) -> str:
    """
    Quarterly results expandable sub-items (line-item detail).

    Args:
        symbol: Stock ticker or company name
        period_end: Filter by period end date (YYYY-MM-DD)
        parent_label: Filter by parent line-item label
        limit: Max rows (1-500, default 100)
        offset: Pagination offset
    """
    sym = _normalize_symbol(symbol)
    data = await _get(
        f"/api/v1/stocks/{sym}/quarterly/items",
        {"period_end": period_end, "parent_label": parent_label, "limit": limit, "offset": offset},
    )
    return _dumps(data)


# ═══════════════════════════════════════════════════════════════════════════════
# MARKET
# ═══════════════════════════════════════════════════════════════════════════════

@mcp.tool(annotations=_RO_INTERNAL)
async def get_price(
    symbol: str,
    from_date: str | None = None,
    to_date: str | None = None,
    limit: int = 252,
    offset: int = 0,
) -> str:
    """
    Daily OHLCV price data for a stock.

    Args:
        symbol: Stock ticker or company name
        from_date: Start date YYYY-MM-DD
        to_date: End date YYYY-MM-DD
        limit: Max rows (1-2000, default 252 ≈ 1 trading year)
        offset: Pagination offset
    """
    sym = _normalize_symbol(symbol)
    data = await _get(
        f"/api/v1/stocks/{sym}/price",
        {"from_date": from_date, "to_date": to_date, "limit": limit, "offset": offset},
    )
    return _dumps(data)


@mcp.tool(annotations=_RO_INTERNAL)
async def get_technicals(
    symbol: str,
    from_date: str | None = None,
    to_date: str | None = None,
    limit: int = 252,
    offset: int = 0,
) -> str:
    """
    Technical indicators for a stock (RSI, MACD, Bollinger Bands, etc.).

    Args:
        symbol: Stock ticker or company name
        from_date: Start date YYYY-MM-DD
        to_date: End date YYYY-MM-DD
        limit: Max rows (1-2000, default 252)
        offset: Pagination offset
    """
    sym = _normalize_symbol(symbol)
    data = await _get(
        f"/api/v1/stocks/{sym}/technicals",
        {"from_date": from_date, "to_date": to_date, "limit": limit, "offset": offset},
    )
    return _dumps(data)


# ═══════════════════════════════════════════════════════════════════════════════
# OWNERSHIP
# ═══════════════════════════════════════════════════════════════════════════════

@mcp.tool(annotations=_RO_INTERNAL)
async def get_shareholding(
    symbol: str,
    limit: int = 20,
    offset: int = 0,
) -> str:
    """
    Shareholding pattern for a stock (promoter / FII / DII / public breakdown).

    Args:
        symbol: Stock ticker or company name
        limit: Max rows (1-100, default 20)
        offset: Pagination offset
    """
    res = await _fetch_statement(
        "shareholding",
        symbol,
        date_key="period_end",
        limit=limit,
        offset=offset,
    )
    return _dumps(res)


@mcp.tool(annotations=_RO_INTERNAL)
async def get_corporate_actions(
    symbol: str,
    action_type: str | None = None,
    limit: int = 50,
    offset: int = 0,
) -> str:
    """
    Corporate actions for a stock — dividends, splits, bonuses, etc.

    Args:
        symbol: Stock ticker or company name
        action_type: Filter by type: dividend | split | bonus
        limit: Max rows (1-200, default 50)
        offset: Pagination offset
    """
    res = await _fetch_statement(
        "corporate-actions",
        symbol,
        date_key="action_date",
        params={"action_type": action_type},
        limit=limit,
        offset=offset,
    )
    return _dumps(res)


# ═══════════════════════════════════════════════════════════════════════════════
# STOCKS
# ═══════════════════════════════════════════════════════════════════════════════

@mcp.tool(annotations=_RO_INTERNAL)
async def list_stocks(
    sector: str | None = None,
    exchange: str | None = None,
    limit: int = 50,
    offset: int = 0,
) -> str:
    """
    List all available stocks in the SQL database.

    Args:
        sector: Filter by sector (e.g. IT, Banking, Capital Goods)
        exchange: Filter by exchange (NSE / BSE)
        limit: Max rows (1-500, default 50)
        offset: Pagination offset
    """
    data = await _get(
        "/api/v1/stocks",
        {"sector": sector, "exchange": exchange, "limit": limit, "offset": offset},
    )
    if isinstance(data, dict) and "data" in data:
        rows = _filter_and_clean_rows(_extract_rows(data), date_key="updated_at")
        return _dumps({"count": len(rows), "data": rows})
    return _dumps(data)


# ═══════════════════════════════════════════════════════════════════════════════
# GROWTH & MACRO
# ═══════════════════════════════════════════════════════════════════════════════

@mcp.tool(annotations=_RO_INTERNAL)
async def get_growth_metrics(symbol: str, limit: int = 5) -> str:
    """
    Fetch multi-year sales/profit/stock CAGR and ROE metrics for a stock.

    Args:
        symbol: Stock ticker or company name
        limit: Max snapshot rows (default 5)
    """
    res = await _fetch_statement(
        "growth",
        symbol,
        date_key="as_of_date",
        limit=limit,
    )
    return _dumps(res)


@mcp.tool(annotations=_RO_INTERNAL)
async def get_eps_trend(symbol: str, limit: int = 20) -> str:
    """
    Fetch EPS trends and consensus revisions for a stock.

    Args:
        symbol: Stock ticker or company name
        limit: Max rows (default 20)
    """
    res = await _fetch_statement(
        "eps-trend",
        symbol,
        date_key="snapshot_date",
        limit=limit,
    )
    return _dumps(res)


@mcp.tool(annotations=_RO_INTERNAL)
async def get_rbi_rates(limit: int = 20) -> str:
    """Fetch RBI repo rates and monetary policy rates."""
    data = await _get("/api/v1/macro/rbi-rates", {"limit": limit})
    return _dumps(data)


@mcp.tool(annotations=_RO_INTERNAL)
async def get_market_indices(index_name: str | None = None, limit: int = 20) -> str:
    """Fetch broad Indian market index data."""
    data = await _get("/api/v1/macro/indices", {"index_name": index_name, "limit": limit})
    return _dumps(data)


@mcp.tool(annotations=_RO_INTERNAL)
async def get_forex_commodities(instrument: str | None = None, limit: int = 20) -> str:
    """Fetch forex and commodity data (e.g. USD/INR, gold, crude)."""
    data = await _get("/api/v1/macro/forex", {"instrument": instrument, "limit": limit})
    return _dumps(data)


@mcp.tool(annotations=_RO_INTERNAL)
async def get_macro_indicators(indicator_name: str | None = None, limit: int = 20) -> str:
    """Fetch macroeconomic indicators (GDP, CPI inflation, IIP, etc.)."""
    data = await _get("/api/v1/macro/indicators", {"indicator_name": indicator_name, "limit": limit})
    return _dumps(data)


@mcp.tool(annotations=_RO_INTERNAL)
async def get_stock(symbol: str) -> str:
    """
    Get profile and metadata for a single stock.

    Args:
        symbol: Stock ticker or company name (e.g. APOLLO, HAL)
    """
    sym = _normalize_symbol(symbol)
    data = await _get(f"/api/v1/stocks/{sym}")
    if isinstance(data, dict) and "error" not in data:
        return _dumps(_clean_row(data))
    return _dumps(data)


# ═══════════════════════════════════════════════════════════════════════════════
# LIVE MARKET DATA (yfinance, non-blocking)
# ═══════════════════════════════════════════════════════════════════════════════

@mcp.tool(annotations=_RO_EXTERNAL)
async def get_live_market_data(
    symbols: str,
    include_indices: bool = False,
) -> str:
    """
    Fetch live/current market data for stocks and indices using Yahoo Finance.
    Returns current price, previous close, day change %, 52-week high/low,
    market cap, and volume for each symbol.

    Args:
        symbols: Comma-separated stock symbols or company names (e.g. 'HAL,RELIANCE,TCS').
                 For Indian NSE stocks, '.NS' suffix is added automatically.
                 For indices, use: NIFTY50, SENSEX, BANKNIFTY.
        include_indices: If True, also fetch Nifty 50 and Sensex data alongside the stocks.
    """
    index_map = {
        "NIFTY50": "^NSEI",
        "NIFTY": "^NSEI",
        "SENSEX": "^BSESN",
        "BANKNIFTY": "^NSEBANK",
    }

    raw_symbols = [s.strip() for s in (symbols or "").split(",") if s.strip()]
    yf_tickers: list[str] = []
    for raw in raw_symbols:
        up = raw.upper()
        if up in index_map:
            t = index_map[up]
        elif up.startswith("^") or up.endswith(".NS") or up.endswith(".BO"):
            t = up
        else:
            norm = _normalize_symbol(raw)
            t = index_map.get(norm, f"{norm}.NS")
        if t not in yf_tickers:
            yf_tickers.append(t)

    if include_indices:
        for idx_ticker in ("^NSEI", "^BSESN"):
            if idx_ticker not in yf_tickers:
                yf_tickers.append(idx_ticker)

    if not yf_tickers:
        return _dumps({"error": "No symbols provided"})

    results = await asyncio.gather(*(asyncio.to_thread(_fetch_yfinance_quote, t) for t in yf_tickers))
    return _dumps({
        "live_data": list(results),
        "timestamp": datetime.now(timezone.utc).isoformat(),
    })


# ═══════════════════════════════════════════════════════════════════════════════
# DOCUMENTS & VECTORLESS PAGEINDEX RAG SEARCH
# ═══════════════════════════════════════════════════════════════════════════════

def _run_pageindex_search(
    query: str,
    symbols: list[str] | None,
    doc_type: str,
    top_k: int,
    use_llm_tree: bool,
) -> dict[str, Any]:
    from rag.pageindex_tree import PageIndexTreeReasoner

    reasoner = PageIndexTreeReasoner()
    tree_res = reasoner.retrieve(
        query=query,
        symbol_filter=symbols or None,
        doc_type=doc_type,
        top_k=top_k,
        use_llm=use_llm_tree,
    )

    items = []
    for i, chunk in enumerate(tree_res.chunks, 1):
        items.append({
            "citation_id": f"SRC-{i}",
            "symbol": getattr(chunk, "symbol", "Unknown"),
            "year": getattr(chunk, "year", 0),
            "doc_type": getattr(chunk, "doc_type", "Unknown"),
            "document": getattr(chunk, "section", "Unknown"),
            "heading": getattr(chunk, "heading", "") or getattr(chunk, "section_type", "Section"),
            "section_type": getattr(chunk, "section_type", "general"),
            "page": chunk.page_start if getattr(chunk, "page_start", 0) > 0 else 1,
            "score": round(float(getattr(chunk, "importance_score", 0.0)), 3),
            "text": (chunk.text or "")[:2400],
        })

    return {
        "query": query,
        "symbols_searched": symbols or [],
        "doc_type": doc_type,
        "count": len(items),
        "tree_reasoning": {
            "mode": tree_res.mode,
            "thinking": tree_res.thinking,
            "selected_nodes": [
                {
                    "doc_name": n.get("doc_name"),
                    "node_id": n.get("node_id"),
                    "breadcrumb": n.get("breadcrumb"),
                    "pages": f"{n.get('start_index')}-{n.get('end_index')}",
                }
                for n in (tree_res.selected_nodes or [])
            ],
        },
        "results": items,
    }


@mcp.tool(annotations=_RO_INTERNAL)
async def search_company_documents(
    query: str,
    symbols: list[str] | None = None,
    doc_type: str = "both",
    top_k: int = 6,
    use_llm_tree: bool = False,
) -> str:
    """
    Search ingested Annual Reports and Concall Transcripts via PageIndex tree reasoning.
    Use this for qualitative insights: management guidance, order book, risks, strategy,
    business segments, and concall Q&A commentary.

    Args:
        query: Question or topic to search inside filings (e.g. 'defense order book outlook')
        symbols: Optional list of stock tickers or company names (e.g. ['APOLLO', 'HAL']).
                 Auto-inferred from query text if omitted.
        doc_type: annual_report | concall | both (default both)
        top_k: Maximum document excerpts to return (1-12, default 6)
        use_llm_tree: Use LLM TOC navigation when GROQ_API_KEY is available (default False
                      for deterministic zero-extra-LLM-cost retrieval)
    """
    q = (query or "").strip()
    if not q:
        return _dumps({"error": "Empty query", "results": []})

    norm_symbols: list[str] = []
    if symbols:
        for s in symbols:
            ns = _normalize_symbol(s)
            if ns and ns not in norm_symbols:
                norm_symbols.append(ns)
    else:
        try:
            from agent.entity_registry import resolve_entity
            resolved = resolve_entity(q)
            if resolved:
                norm_symbols.append(resolved[0].upper())
        except Exception:
            pass

    clamped_k = max(1, min(int(top_k), 12))
    safe_doc_type = doc_type if doc_type in {"annual_report", "concall", "both"} else "both"

    try:
        res = await asyncio.to_thread(
            _run_pageindex_search,
            q,
            norm_symbols or None,
            safe_doc_type,
            clamped_k,
            bool(use_llm_tree),
        )
        return _dumps(res)
    except Exception as exc:
        logger.error("search_company_documents failed: %s", exc)
        return _dumps({"error": "Document search failed", "detail": str(exc), "results": []})


@mcp.tool(annotations=_RO_INTERNAL)
async def get_documents(
    symbol: str,
    doc_type: str | None = None,
    limit: int = 50,
    offset: int = 0,
) -> str:
    """
    List Annual Reports & Concall Transcripts registered in MinIO for a stock.

    Args:
        symbol: Stock ticker or company name (e.g. APOLLO, HAL)
        doc_type: Filter by type: annual_report | concall
        limit: Max rows (1-200, default 50)
        offset: Pagination offset
    """
    sym = _normalize_symbol(symbol)
    data = await _get(
        f"/api/v1/stocks/{sym}/documents",
        {"doc_type": doc_type, "limit": limit, "offset": offset},
    )
    return _dumps(data)


# ═══════════════════════════════════════════════════════════════════════════════
# OPERATIONS & HEALTH
# ═══════════════════════════════════════════════════════════════════════════════

@mcp.tool(annotations=_RO_INTERNAL)
async def get_health() -> str:
    """Liveness probe / Financial-RAG backend API health check."""
    data = await _get("/api/v1/health")
    return _dumps(data)


@mcp.tool(annotations=_RO_INTERNAL)
async def get_etl_logs(
    symbol: str | None = None,
    status: str | None = None,
    limit: int = 50,
    offset: int = 0,
) -> str:
    """
    ETL run log — per-symbol pipeline execution history.

    Args:
        symbol: Filter by stock symbol
        status: Filter by status (success | failed | running)
        limit: Max rows (1-200, default 50)
        offset: Pagination offset
    """
    sym = _normalize_symbol(symbol) if symbol else None
    data = await _get(
        "/api/v1/ops/etl-logs",
        {"symbol": sym, "status": status, "limit": limit, "offset": offset},
    )
    return _dumps(data)


@mcp.tool(annotations=_RO_INTERNAL)
async def get_quality_logs(
    symbol: str | None = None,
    table_name: str | None = None,
    limit: int = 50,
    offset: int = 0,
) -> str:
    """
    Data quality log — completeness & null-heavy rows per ETL run.

    Args:
        symbol: Filter by stock symbol
        table_name: Filter by target table name
        limit: Max rows (1-200, default 50)
        offset: Pagination offset
    """
    sym = _normalize_symbol(symbol) if symbol else None
    data = await _get(
        "/api/v1/ops/quality-logs",
        {"symbol": sym, "table_name": table_name, "limit": limit, "offset": offset},
    )
    return _dumps(data)


# ── Entry point ──────────────────────────────────────────────────────────────
# Occupied ports (Docker): 8000, 8080, 8081, 3307, 9000
# MCP SSE / HTTP port:     8100 (does NOT clash)
if __name__ == "__main__":
    if "--sse" in sys.argv:
        mcp.settings.port = MCP_PORT
        mcp.run(transport="sse")
    elif "--http" in sys.argv or "--streamable-http" in sys.argv:
        mcp.settings.port = MCP_PORT
        mcp.run(transport="streamable-http")
    else:
        mcp.run(transport="stdio")
