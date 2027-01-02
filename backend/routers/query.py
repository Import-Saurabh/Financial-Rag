"""Query, streaming, provider catalogue, health, and OpenAI-compatible endpoints."""

from __future__ import annotations

import asyncio
import concurrent.futures as _cf
import glob
import json
import os
import re
import threading
import time
from collections import defaultdict
from datetime import date
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel

from routers.auth import require_user
from user_data import get_storage_backend

from .shared import (
    HEALTHY_PROVIDERS,
    get_backend_dir,
    log,
    validate_all_providers_async,
)

router = APIRouter()

_PROVIDER_REMAP: dict[str, str] = {
    "or-gemini-exp": "or-gemini",
    "or-qwen72b-old": "or-qwen72b",
    "or-gemini-free": "or-gemini",
}
_SLOW_PROVIDERS: set[str] = {"nvidia"}
_QUERY_TIMEOUT_SEC = 160
_QUERY_EXECUTOR = _cf.ThreadPoolExecutor(max_workers=4, thread_name_prefix="finrag-query")

_RATE_LIMIT_LOCK = threading.Lock()
_USER_QUERY_TIMESTAMPS: dict[str, list[float]] = defaultdict(list)
_IP_QUERY_TIMESTAMPS: dict[str, list[float]] = defaultdict(list)
_RATE_WINDOW_SEC = 60.0


def _get_rate_limit(env_name: str, default: int) -> int:
    try:
        val = int(os.getenv(env_name, str(default)))
        return max(1, val)
    except (TypeError, ValueError):
        return default


def _extract_client_ip(request: Request) -> str:
    """Resolve client IP from socket peer (or XFF only when TRUST_PROXY_HEADERS=true)."""
    if os.getenv("TRUST_PROXY_HEADERS", "").strip().lower() in ("1", "true", "yes"):
        xff = request.headers.get("x-forwarded-for", "").strip()
        if xff:
            return xff.split(",")[0].strip()
    if request.client and request.client.host:
        return request.client.host
    return "unknown"


def _enforce_llm_rate_limit(request: Request, user: Dict[str, Any]) -> None:
    """Enforce sliding-window per-user and per-IP rate limits on LLM endpoints."""
    now = time.monotonic()
    cutoff = now - _RATE_WINDOW_SEC
    user_limit = _get_rate_limit("LLM_RATE_LIMIT_USER_PER_MIN", 20)
    ip_limit = _get_rate_limit("LLM_RATE_LIMIT_IP_PER_MIN", 30)

    user_key = str(user.get("username") or user.get("email") or "anonymous").strip().lower()
    ip_key = _extract_client_ip(request)

    with _RATE_LIMIT_LOCK:
        u_hits = [ts for ts in _USER_QUERY_TIMESTAMPS[user_key] if ts > cutoff]
        i_hits = [ts for ts in _IP_QUERY_TIMESTAMPS[ip_key] if ts > cutoff]

        if len(u_hits) >= user_limit:
            _USER_QUERY_TIMESTAMPS[user_key] = u_hits
            retry_after = max(1, int(_RATE_WINDOW_SEC - (now - u_hits[0])) + 1)
            raise HTTPException(
                status_code=429,
                detail=f"User rate limit exceeded ({user_limit} requests/min). Please retry shortly.",
                headers={"Retry-After": str(retry_after)},
            )

        if len(i_hits) >= ip_limit:
            _IP_QUERY_TIMESTAMPS[ip_key] = i_hits
            retry_after = max(1, int(_RATE_WINDOW_SEC - (now - i_hits[0])) + 1)
            raise HTTPException(
                status_code=429,
                detail=f"IP rate limit exceeded ({ip_limit} requests/min). Please retry shortly.",
                headers={"Retry-After": str(retry_after)},
            )

        u_hits.append(now)
        i_hits.append(now)
        _USER_QUERY_TIMESTAMPS[user_key] = u_hits
        _IP_QUERY_TIMESTAMPS[ip_key] = i_hits


def reset_llm_rate_limits_for_tests() -> None:
    """Clear in-memory rate limit buckets (used by unit tests)."""
    with _RATE_LIMIT_LOCK:
        _USER_QUERY_TIMESTAMPS.clear()
        _IP_QUERY_TIMESTAMPS.clear()


def require_query_user(
    request: Request,
    user: Dict[str, Any] = Depends(require_user),
) -> Dict[str, Any]:
    """Authenticate the caller and enforce per-user + per-IP LLM rate limits."""
    _enforce_llm_rate_limit(request, user)
    return user


class ChatMessage(BaseModel):
    role: str
    content: str


class ChatCompletionRequest(BaseModel):
    model: str = "openkb"
    messages: list[ChatMessage]
    stream: bool = False
    symbol: Optional[str] = None
    doc_type: str = "both"
    year: Optional[int] = None


class QueryRequest(BaseModel):
    query: str
    symbol: Optional[str] = None
    doc_type: str = "both"
    year: Optional[int] = None
    provider: str = "auto"


class QueryResponse(BaseModel):
    answer: str
    model_used: str
    chunks_used: int
    sql_rows: int
    insights: int
    latency_sec: float
    pipeline_mode: str
    sources: list
    charts: Optional[List[Dict[str, Any]]] = []
    citations: int = 0


def _current_completed_fy() -> int:
    today = date.today()
    return today.year if today.month >= 4 else today.year - 1


def _expand_onward_years(query: str) -> str:
    """Rewrite 'from FY23 onward/to present/since FY23' to explicit FY list."""
    max_fy = _current_completed_fy()
    pattern = re.compile(
        r"\b(?:from\s+)?(?:FY|fy)?(\d{2,4})\s*"
        r"(?:onward(?:s)?|forward|to\s+(?:present|date|now)|onwards?)"
        r"|\bsince\s+(?:FY|fy)?(\d{2,4})\b",
        re.IGNORECASE,
    )

    def _replace(m: re.Match) -> str:
        raw = m.group(1) or m.group(2)
        yr = int(raw) if int(raw) > 100 else 2000 + int(raw)
        if yr > max_fy:
            return m.group(0)
        years = list(range(yr, max_fy + 1))
        fy_list = ", ".join(f"FY{y}" for y in years)
        log.info(f"[server] year-expand: '{m.group(0)}' → '{fy_list}'")
        return fy_list

    return pattern.sub(_replace, query)


def _normalize_query_request(req: QueryRequest) -> QueryRequest:
    """Apply provider remapping and onward-year expansion cleanly."""
    if req.provider in _PROVIDER_REMAP:
        new_id = _PROVIDER_REMAP[req.provider]
        log.warning(f"[server] Provider '{req.provider}' is dead -> remapped to '{new_id}'")
        req = req.model_copy(update={"provider": new_id})
    expanded = _expand_onward_years(req.query)
    if expanded != req.query:
        req = req.model_copy(update={"query": expanded})
    return req


async def _run_query(req: QueryRequest) -> dict:
    """Execute query via Fast Parallel RAG, falling back to ReAct agent, then legacy PageIndex."""
    try:
        from rag.fast_pipeline import get_fast_rag_pipeline

        fast_rag = get_fast_rag_pipeline()
        return await fast_rag.execute_query(
            query=req.query,
            symbol=req.symbol,
            doc_type=req.doc_type,
            year=req.year,
            provider=req.provider,
        )
    except Exception as e:
        log.warning(
            f"[server] Fast parallel pipeline error: {e}; falling back to ReAct agent",
            exc_info=True,
        )

    try:
        from agent.graph import get_agent_graph

        agent = get_agent_graph(user_query=req.query)
        user_message = req.query
        if req.symbol:
            user_message = f"[User explicitly selected symbol: {req.symbol}] {req.query}"

        result_state = await agent.ainvoke({"messages": [("user", user_message)]})
        final_message = result_state["messages"][-1].content

        from rag.rag_engine import _build_sources_list, _count_citations

        used_sql = any(
            getattr(m, "name", "")
            in {
                "get_financial_summary",
                "get_profit_loss",
                "get_balance_sheet",
                "get_cash_flow",
                "get_quarterly_results",
                "get_growth_metrics",
                "get_shareholding",
            }
            for m in result_state.get("messages", [])
        )
        eff_sym = req.symbol
        if not eff_sym:
            from agent.entity_registry import resolve_entity

            resolved = resolve_entity(req.query)
            eff_sym = resolved[0] if resolved else None
        sources = _build_sources_list([], symbol=eff_sym, has_sql=used_sql)
        citations = _count_citations(final_message, sources)

        return {
            "answer": final_message,
            "model_used": "openai/gpt-oss-120b (ReAct Agent)",
            "chunks_used": 0,
            "sql_rows": 1 if used_sql else 0,
            "insights": 0,
            "latency_sec": 0,
            "pipeline_mode": "react_agent",
            "sources": sources,
            "charts": [],
            "citations": citations,
        }
    except ImportError:
        log.warning(
            "[server] LangGraph agent not available (langgraph not installed?) "
            "— falling back to legacy pipeline"
        )
    except Exception as e:
        log.error(f"[server] ReAct agent failed: {e}", exc_info=True)
        log.warning("[server] Falling back to legacy pipeline")

    def _run_legacy():
        from rag.pageindex_tree import PageIndexTreeReasoner
        from rag.rag_engine import generate_answer

        symbol_list = [req.symbol] if req.symbol else None
        chunks = (
            PageIndexTreeReasoner()
            .retrieve(query=req.query, symbol_filter=symbol_list, doc_type=req.doc_type, top_k=12)
            .chunks
        )
        response = generate_answer(
            query=req.query,
            chunks=chunks,
            doc_type=req.doc_type,
            symbol=req.symbol,
            resolved_years=[req.year] if req.year else None,
            explicit_years=[req.year] if req.year else None,
            provider_id=req.provider if req.provider != "auto" else None,
            auto=req.provider == "auto",
        )
        return {
            "answer": response.answer,
            "model_used": response.model_used,
            "chunks_used": response.chunks_used,
            "sql_rows": getattr(response, "sql_rows", 0),
            "insights": getattr(response, "insights", 0),
            "latency_sec": 0,
            "pipeline_mode": getattr(response, "pipeline_mode", "full"),
            "sources": getattr(response, "sources", []),
            "charts": getattr(response, "charts", []),
            "citations": getattr(response, "citations", 0),
        }

    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(_QUERY_EXECUTOR, _run_legacy)


@router.post("/query", response_model=QueryResponse)
async def query_endpoint(req: QueryRequest, user: Dict[str, Any] = Depends(require_query_user)):
    t0 = time.perf_counter()

    req = _normalize_query_request(req)
    if req.provider in _SLOW_PROVIDERS:
        log.warning(
            f"[server] Provider '{req.provider}' has p50 latency ~80-100s and frequently "
            f"exceeds the {_QUERY_TIMEOUT_SEC}s server timeout. Consider groq-llama or or-qwen30b."
        )

    log.info(f"[server] Query: {req.query!r} | symbol={req.symbol} | provider={req.provider}")
    provider_timeout = 90 if req.provider in _SLOW_PROVIDERS else _QUERY_TIMEOUT_SEC

    try:
        result = await asyncio.wait_for(_run_query(req), timeout=provider_timeout)
        result["latency_sec"] = round(time.perf_counter() - t0, 2)
        log.info(f"[server] Done in {result['latency_sec']}s")
        return JSONResponse(content=result)
    except asyncio.TimeoutError:
        elapsed = round(time.perf_counter() - t0, 1)
        msg = (
            f"Query timed out after {elapsed}s (limit {provider_timeout}s for provider '{req.provider}'). "
            "Try groq-llama (fastest) or or-qwen30b (best free), or use --auto."
        )
        log.error(f"[server] {msg}")
        if req.provider in _SLOW_PROVIDERS:
            log.warning(
                "[server] NVIDIA NIM thread may still be running in background — "
                "this ties up a thread-pool slot. Restart server if latency degrades."
            )
        raise HTTPException(status_code=504, detail=msg)
    except Exception as e:
        log.error(f"[server] Query failed: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/query/stream")
async def query_stream_endpoint(req: QueryRequest, user: Dict[str, Any] = Depends(require_query_user)):
    """Real-time SSE streaming query endpoint."""
    req = _normalize_query_request(req)
    log.info(f"[server] Stream Query: {req.query!r} | symbol={req.symbol} | provider={req.provider}")

    async def sse_generator():
        try:
            from rag.fast_pipeline import get_fast_rag_pipeline

            fast_rag = get_fast_rag_pipeline()
            async for evt in fast_rag.execute_query_stream(
                query=req.query,
                symbol=req.symbol,
                doc_type=req.doc_type,
                year=req.year,
                provider=req.provider,
            ):
                yield f"event: {evt['event']}\ndata: {json.dumps(evt['data'])}\n\n"
        except Exception as exc:
            log.warning(f"[server] Stream failed ({exc}), attempting fallback query...")
            try:
                t0 = time.perf_counter()
                result = await asyncio.wait_for(_run_query(req), timeout=_QUERY_TIMEOUT_SEC)
                result["latency_sec"] = round(time.perf_counter() - t0, 2)
                yield (
                    f"event: metadata\ndata: {json.dumps({'sources': result.get('sources', []), 'chunks_used': result.get('chunks_used', 0), 'sql_rows': result.get('sql_rows', 0), 'pipeline_mode': result.get('pipeline_mode', 'fallback')})}\n\n"
                )
                yield (
                    f"event: token\ndata: {json.dumps({'delta': result.get('answer', ''), 'model_used': result.get('model_used', 'Fallback')})}\n\n"
                )
                yield f"event: done\ndata: {json.dumps(result)}\n\n"
            except Exception as fallback_exc:
                yield f"event: error\ndata: {json.dumps({'detail': str(fallback_exc)})}\n\n"

    return StreamingResponse(
        sse_generator(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@router.get("/providers")
async def providers_endpoint():
    """Return available provider list so query_client can show the menu."""
    try:
        from rag.rag_engine import build_provider_catalogue

        cat = build_provider_catalogue()
        return [{"id": e.id, "label": e.label, "note": e.context_note} for e in cat]
    except Exception:
        return []


@router.get("/providers/validate")
async def providers_validate():
    """Validate configured LLM providers live and refresh the server cache."""
    healthy = await validate_all_providers_async()
    healthy_ids = {p["id"] for p in healthy}
    try:
        from rag.rag_engine import build_provider_catalogue

        cat = build_provider_catalogue()
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Cannot load catalogue: {e}")

    return {
        e.id: {
            "ok": None if e.id in _SLOW_PROVIDERS else (e.id in healthy_ids),
            "label": e.label,
        }
        for e in cat
    }


@router.get("/health")
async def health():
    status_details = {}

    bridge_ok = False
    try:
        import httpx
        from config.settings import FINRAG_API_BASE

        api_base = os.getenv("FINRAG_API_BASE", FINRAG_API_BASE).rstrip("/")
        async with httpx.AsyncClient(timeout=5.0) as client:
            resp = await client.get(f"{api_base}/api/v1/health")
            bridge_ok = resp.status_code == 200
    except Exception:
        bridge_ok = False
    status_details["financial_api"] = "ok" if bridge_ok else "unreachable"

    wiki_path = os.path.join(str(get_backend_dir()), "data", "openkb_wiki", "wiki", "summaries")
    wiki_ok = bool(os.path.exists(wiki_path) and glob.glob(os.path.join(wiki_path, "*.md")))
    status_details["openkb_wiki"] = "ok" if wiki_ok else "missing_or_empty"

    llm_ok = len(HEALTHY_PROVIDERS) > 0
    status_details["llm_providers"] = "ok" if llm_ok else "no_healthy_providers"

    if bridge_ok and wiki_ok and llm_ok:
        overall_status = "healthy"
    elif not wiki_ok and not llm_ok:
        overall_status = "unhealthy"
    else:
        overall_status = "degraded"

    return {
        "status": overall_status,
        "details": status_details,
        "healthy_providers": len(HEALTHY_PROVIDERS),
        "slow_providers": list(_SLOW_PROVIDERS),
        "remapped_providers": _PROVIDER_REMAP,
        "mode": "pageindex",
        "pageindex_mode": "cloud" if os.getenv("PAGEINDEX_API_KEY", "").strip() else "local",
        "user_db_backend": get_storage_backend(),
        "server_timeout_sec": _QUERY_TIMEOUT_SEC,
    }


@router.post("/v1/chat/completions")
async def openai_chat_completions(
    req: ChatCompletionRequest,
    user: Dict[str, Any] = Depends(require_query_user),
):
    user_msg = next((m.content for m in reversed(req.messages) if m.role == "user"), "")
    internal_req = QueryRequest(
        query=user_msg,
        doc_type=req.doc_type,
        symbol=req.symbol,
        provider=req.model,
        year=req.year,
    )

    if req.stream:
        async def event_generator():
            try:
                from rag.fast_pipeline import get_fast_rag_pipeline

                fast_rag = get_fast_rag_pipeline()
                sources = []
                charts = []
                async for evt in fast_rag.execute_query_stream(
                    query=internal_req.query,
                    symbol=internal_req.symbol,
                    doc_type=internal_req.doc_type,
                    year=internal_req.year,
                    provider=internal_req.provider,
                ):
                    if evt["event"] == "metadata":
                        sources = evt["data"].get("sources", [])
                    elif evt["event"] == "token":
                        delta = evt["data"].get("delta", "")
                        if delta:
                            yield f"data: {json.dumps({'choices': [{'delta': {'content': delta}}]})}\n\n"
                    elif evt["event"] == "done":
                        charts = evt["data"].get("charts", [])
                        trailer = ""
                        if sources:
                            trailer += "\n\n### Sources\n"
                            for i, src in enumerate(sources, 1):
                                dt = src.get("doc_type", "")
                                sym = src.get("symbol", "Unknown")
                                yr = src.get("year", "")
                                yr_str = f" FY{yr}" if yr else ""
                                doc = (
                                    "Structured DB"
                                    if dt in ("sql_data", "shareholding")
                                    else ("Annual Report" if dt == "annual_report" else "Concall")
                                )
                                trailer += f"- **[SRC-{i}]** {sym} {doc}{yr_str}\n"
                        if charts:
                            trailer += f"\n\n```json:financial-charts\n{json.dumps(charts)}\n```"
                        if trailer:
                            yield f"data: {json.dumps({'choices': [{'delta': {'content': trailer}}]})}\n\n"
            except Exception as exc:
                yield f"data: {json.dumps({'choices': [{'delta': {'content': f'Error: {exc}'}}]})}\n\n"
            yield "data: [DONE]\n\n"

        return StreamingResponse(event_generator(), media_type="text/event-stream")

    result = await asyncio.wait_for(_run_query(internal_req), timeout=_QUERY_TIMEOUT_SEC)
    answer = result["answer"]
    sources = result.get("sources", [])
    charts = result.get("charts", [])
    if sources:
        answer += "\n\n### Sources\n"
        for i, src in enumerate(sources, 1):
            dt = src.get("doc_type", "")
            sym = src.get("symbol", "Unknown")
            yr = src.get("year", "")
            yr_str = f" FY{yr}" if yr else ""
            if dt in ("sql_data", "shareholding"):
                doc_label = "Structured Database" if dt == "sql_data" else "Shareholding Data"
                section = src.get("section", "")
                answer += f"- **[SRC-{i}]** {sym}{yr_str} — {doc_label} ({section})\n"
            else:
                doc = "Annual Report" if dt == "annual_report" else "Concall"
                page = src.get("page", "")
                page_str = f" (Page {page})" if page not in ("", -1, "-1") else ""
                answer += f"- **[SRC-{i}]** {sym} {doc}{yr_str}{page_str}\n"
    if charts:
        answer += f"\n\n```json:financial-charts\n{json.dumps(charts)}\n```"
    return {
        "id": "chatcmpl-openkb",
        "object": "chat.completion",
        "created": int(time.time()),
        "model": req.model,
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": answer},
                "finish_reason": "stop",
            }
        ],
    }
