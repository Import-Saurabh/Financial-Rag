"""
agent/graph.py — Native Tool-Calling LLM Agent (ReAct)
"""

import asyncio
import logging
import weakref
from langgraph.prebuilt import create_react_agent
from langchain_groq import ChatGroq

from agent.tools import get_agent_tools
from agent.entity_registry import resolve_entity

log = logging.getLogger(__name__)

# System prompt that governs the agent's behavior
_SYSTEM_PROMPT = """\
You are an expert Indian Equity Research Assistant. Answer financial queries by calling the MCP-backed research tools directly.

Tool Selection Guide:
- `get_financial_summary`: Best first call for revenue, profit, EBITDA, EBIT, ROE, ROCE, margins, Debt/Equity, balance sheet, cash flow, and growth CAGRs (pass Indian `years` like `[2024, 2025, 2026]`, where FY2026 ends 2026-03-31).
- `get_profit_loss`, `get_balance_sheet`, `get_cash_flow`, `get_quarterly_results`: Use when deeper statement or quarterly history is needed.
- `get_growth_metrics`, `get_shareholding`, `get_corporate_actions`, `get_price`, `get_technicals`: Use for CAGRs, ownership patterns, dividends/splits/bonuses, or historical price/technicals.
- `search_company_documents`: Use for qualitative management commentary, guidance, order book, strategy, and risks from Annual Reports and Concalls. Cite returned sources as `[SRC-N]`.
- `get_live_price`: Use ONLY for real-time current share price, day change %, and 52-week high/low.
- `resolve_stock_symbol`: Use if a company name or ticker is ambiguous or missing from context.

Rules:
- ALWAYS pass canonical NSE tickers (e.g., `HAL`, `APOLLO`, `RELIANCE`).
- You can call multiple tools in parallel (e.g., `search_company_documents` + `get_financial_summary`) for comprehensive answers.
- Rely strictly on company documents & tool outputs; never invent numbers. Use markdown tables, bullet points, and clear headings.
- If a tool returns an error or no data, clearly note that the specific data is unavailable and answer using the verified data you do have.
"""

_cached_llm = None
_LOOP_LLMS: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, ChatGroq] = weakref.WeakKeyDictionary()


def _create_llm() -> ChatGroq:
    from config.settings import GROQ_API_KEY

    if not GROQ_API_KEY:
        raise ValueError("GROQ_API_KEY is not set. Cannot initialize Tool-Calling Agent.")

    # Using openai/gpt-oss-120b (larger TPM limit to avoid 413 errors)
    return ChatGroq(
        api_key=GROQ_API_KEY,
        model="openai/gpt-oss-120b",
        temperature=0.0,
        max_retries=0,
    )


def _get_llm() -> ChatGroq:
    """Return a loop-local ChatGroq instance when inside an asyncio loop, else _cached_llm."""
    global _cached_llm
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        if _cached_llm is None:
            _cached_llm = _create_llm()
        return _cached_llm

    llm = _LOOP_LLMS.get(loop)
    if llm is None:
        llm = _create_llm()
        _LOOP_LLMS[loop] = llm
    return llm


def get_agent_graph(user_query: str = ""):
    """Build and return the LangChain ReAct agent wired to MCP-backed tools."""
    llm = _get_llm()
    tools = get_agent_tools()
    
    # Pre-resolve entity to inject into system prompt
    prompt = _SYSTEM_PROMPT
    if user_query:
        resolved = resolve_entity(user_query)
        if resolved:
            ticker, company_name = resolved
            prompt += f"\n\nContext: The user query mentions '{company_name}'. Use the exact ticker '{ticker}' when calling tools."
            log.info(f"[agent] Injected context for {company_name} ({ticker})")
            
    # create_react_agent wires up the internal Thought->Action->Observation loop
    agent = create_react_agent(
        llm,
        tools=tools,
        prompt=prompt,
    )
    
    return agent
