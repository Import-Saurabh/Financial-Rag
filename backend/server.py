from __future__ import annotations

import os
import sys
import asyncio
import threading
import time
import uuid
import contextlib
from contextlib import asynccontextmanager
from datetime import date
from typing import Optional, List, Dict, Any, Sequence

import uvicorn
from fastapi import FastAPI, HTTPException, Header, Query
from fastapi.responses import JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from fastapi.middleware.cors import CORSMiddleware
import json
import re
from pydantic import BaseModel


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


# ── Make sure project root is on path ────────────────────────────────────────
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

try:
    from utils.logger import get_logger
    from config.settings import LOG_DIR
    log = get_logger("server", LOG_DIR)
except Exception:
    import logging
    log = logging.getLogger("server")

# ── In-memory healthy providers cache ────────────────────────────────────────
# Populated by validate_all_providers() at startup and refreshed every 5 min.
HEALTHY_PROVIDERS: list = []          # list[dict]  — JSON-serialisable
_LAST_VALIDATION_TS: float = 0.0
_REVALIDATION_INTERVAL: int = 300     # seconds (5 minutes)
_revalidation_task: Optional[asyncio.Task] = None


async def _validate_all_providers_async() -> list:
    """
    Run provider validation in a thread (blocking I/O) without blocking the
    event loop.  Returns a list of healthy provider dicts and updates the
    module-level HEALTHY_PROVIDERS cache.
    """
    global HEALTHY_PROVIDERS, _LAST_VALIDATION_TS
    try:
        from rag.rag_engine import build_provider_catalogue, validate_all_providers
        loop = asyncio.get_running_loop()
        catalogue = await loop.run_in_executor(None, build_provider_catalogue)
        healthy   = await loop.run_in_executor(None, validate_all_providers, catalogue)
        HEALTHY_PROVIDERS = [
            {"id": e.id, "label": e.label, "note": e.context_note}
            for e in healthy
        ]
        _LAST_VALIDATION_TS = time.time()
        log.info(
            f"[server] Provider validation complete: "
            f"{len(HEALTHY_PROVIDERS)} healthy providers cached"
        )
    except Exception as exc:
        log.warning(f"[server] Provider validation failed: {exc}")
    return HEALTHY_PROVIDERS


async def _revalidation_loop() -> None:
    """Background task: re-validate providers every _REVALIDATION_INTERVAL seconds."""
    while True:
        await asyncio.sleep(_REVALIDATION_INTERVAL)
        log.info("[server] Background revalidation starting...")
        await _validate_all_providers_async()

# ─────────────────────────────────────────────────────────────────────────────
# Warm ALL heavy models at startup so the first query is fast
# ─────────────────────────────────────────────────────────────────────────────

@asynccontextmanager
async def lifespan(app: FastAPI):
    """Pre-warm every heavy component before accepting requests."""
    global _revalidation_task
    log.info("[server] Warming models...")
    t0 = time.perf_counter()

    try:
        from config.provider_settings import apply_provider_settings_to_env
        apply_provider_settings_to_env()
    except Exception as e:
        log.warning(f"[server] Failed loading provider_settings.json: {e}")

    # Reranker removed (relies on OpenKB)

    # ── Pre-warm PageIndex Tree Reasoner (vectorless, zero embeddings) ──────────
    try:
        from rag.pageindex_tree import PageIndexTreeReasoner, backfill_missing_pageindex_trees
        loop = asyncio.get_event_loop()
        await loop.run_in_executor(None, lambda: backfill_missing_pageindex_trees("data/openkb_wiki"))
        await loop.run_in_executor(None, lambda: PageIndexTreeReasoner("data/openkb_wiki"))
        log.info("[server] PageIndex Tree Reasoner pre-warmed OK (vectorless)")
    except Exception as e:
        log.warning(f"[server] PageIndex pre-warm failed: {e}")

    # ── Pre-warm LangGraph ReAct agent ──────────────────────────────────────────
    try:
        from agent.graph import get_agent_graph
        loop = asyncio.get_event_loop()
        await loop.run_in_executor(None, get_agent_graph)
        log.info("[server] LangGraph ReAct agent pre-warmed OK")
    except Exception as e:
        log.warning(f"[server] ReAct agent pre-warm skipped/failed: {e}")

    # ── Pre-warm Fast Parallel RAG Pipeline ─────────────────────────────────────
    try:
        from rag.fast_pipeline import get_fast_rag_pipeline
        get_fast_rag_pipeline()
        log.info("[server] FastRAGPipeline (Parallel Scatter-Gather) pre-warmed OK")
    except Exception as e:
        log.warning(f"[server] FastRAGPipeline pre-warm failed: {e}")

    elapsed = time.perf_counter() - t0
    log.info(f"[server] All models warm in {elapsed:.1f}s — ready for queries")

    # ── Validate all LLM providers and pre-warm exchange alerts (non-blocking) ──
    log.info("[server] Validating LLM providers (non-blocking)...")
    asyncio.create_task(_validate_all_providers_async())

    async def _prewarm_alerts_async():
        try:
            from alerts.unified_alerts import get_unified_alerts_manager
            loop = asyncio.get_running_loop()
            await loop.run_in_executor(None, lambda: get_unified_alerts_manager().get_live_alerts(limit=50))
            log.info("[server] Exchange alerts (NSE + BSE) pre-warmed OK")
        except Exception as exc:
            log.debug(f"[server] Alert pre-warm skipped: {exc}")

    asyncio.create_task(_prewarm_alerts_async())

    # ── Start background revalidation every 5 minutes ────────────────────────
    _revalidation_task = asyncio.create_task(_revalidation_loop())
    log.info("[server] Background provider revalidation task started (every 5 min)")

    yield

    # ── Shutdown ──────────────────────────────────────────────────────────────
    # CancelledError is suppressed here so uvicorn's Windows signal re-raise
    # doesn't produce a noisy ERROR traceback on Ctrl+C.
    try:
        if _revalidation_task and not _revalidation_task.done():
            _revalidation_task.cancel()
            try:
                await _revalidation_task
            except asyncio.CancelledError:
                pass
        log.info("[server] Shutting down.")
    except asyncio.CancelledError:
        pass


app = FastAPI(title="FinRAG Server", lifespan=lifespan)
app.add_middleware(CORSMiddleware, allow_origins=['*'], allow_credentials=True, allow_methods=['*'], allow_headers=['*'])

# ── WhatsApp Cloud API Webhook Integration ──────────────────────────────────
try:
    from whatsapp.webhook import router as whatsapp_router
    app.include_router(whatsapp_router)
    log.info("[server] WhatsApp webhook router mounted at /webhook/whatsapp")
except Exception as _wa_err:
    log.warning(f"[server] WhatsApp router could not be mounted: {_wa_err}")



# ─────────────────────────────────────────────────────────────────────────────
# Provider safety: dead / unreliable provider IDs caught before they waste
# retrieval + reranking time (18-36s) only to fail at the LLM step.
# ─────────────────────────────────────────────────────────────────────────────

# BUG-FIX: these OpenRouter model slugs no longer exist; map them to working
#          replacements so old shell aliases / scripts don't hard-fail.
#          NOTE: the real slug fixes are in rag_engine.py build_provider_catalogue().
#          These remaps catch any provider IDs hard-coded in old scripts or .env files.
_PROVIDER_REMAP: dict[str, str] = {
    # or-gemini-exp was an old alias before the provider ID was normalised
    "or-gemini-exp": "or-gemini",
    # or-qwen72b-old was the ID used when the slug still had :free suffix
    "or-qwen72b-old": "or-qwen72b",
    # Direct old-slug provider IDs that users might have stored in aliases
    "or-gemini-free": "or-gemini",
}

# Providers whose real-world p50 latency exceeds the server timeout.
# Warn in logs so it's visible; don't block (user chose it deliberately).
_SLOW_PROVIDERS: set[str] = {"nvidia"}


# ─────────────────────────────────────────────────────────────────────────────
# Query text pre-processing
# ─────────────────────────────────────────────────────────────────────────────

def _current_completed_fy() -> int:
    today = date.today()
    return today.year if today.month >= 4 else today.year - 1


def _expand_onward_years(query: str) -> str:
    """
    Rewrite 'from FY23 onward/onwards/forward/to present/to date/since FY23'
    to 'FY23, FY24, ...' up to the latest completed Indian FY.
    """
    max_fy = _current_completed_fy()
    pattern = re.compile(
        r'\b(?:from\s+)?(?:FY|fy)?(\d{2,4})\s*'
        r'(?:onward(?:s)?|forward|to\s+(?:present|date|now)|onwards?)'
        r'|\bsince\s+(?:FY|fy)?(\d{2,4})\b',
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


# ─────────────────────────────────────────────────────────────────────────────
# Request / Response models
# ─────────────────────────────────────────────────────────────────────────────

class QueryRequest(BaseModel):
    query:    str
    symbol:   Optional[str]  = None
    doc_type: str             = "both"
    year:     Optional[int]  = None
    provider: str             = "auto"   # groq | or-qwen30b | gemini | auto


class QueryResponse(BaseModel):
    answer:        str
    model_used:    str
    chunks_used:   int
    sql_rows:      int
    insights:      int
    latency_sec:   float
    pipeline_mode: str
    sources:       list
    charts:        Optional[List[Dict[str, Any]]] = []
    citations:     int = 0


# ─────────────────────────────────────────────────────────────────────────────
# Query endpoint
# ─────────────────────────────────────────────────────────────────────────────

# Hard timeout for the whole pipeline (retrieval + reranking + LLM).
# Must be shorter than the client's 180s so we return a clean 504 instead
# of the client seeing a raw connection reset.
_QUERY_TIMEOUT_SEC = 160

import concurrent.futures as _cf

# Bounded thread pool: prevents unbounded thread accumulation when slow providers
# (NVIDIA NIM, free-tier OpenRouter) stall and the asyncio timeout fires but the
# underlying thread cannot be killed. With an unbounded default executor, each
# stalled NVIDIA call holds a thread for up to 160s; under repeated queries the
# server can run out of threads entirely. A pool of 4 is enough for the single-
# worker server (retrieval + reranking is already serialised by the reranker lock).
_QUERY_EXECUTOR = _cf.ThreadPoolExecutor(max_workers=4, thread_name_prefix="finrag-query")

@app.post("/query", response_model=QueryResponse)
async def query_endpoint(req: QueryRequest):
    t0 = time.perf_counter()

    # ── Provider safety: remap dead slugs ────────────────────────────────────
    if req.provider in _PROVIDER_REMAP:
        new_id = _PROVIDER_REMAP[req.provider]
        log.warning(f"[server] Provider '{req.provider}' is dead → remapped to '{new_id}'")
        req = req.model_copy(update={"provider": new_id})

    if req.provider in _SLOW_PROVIDERS:
        log.warning(
            f"[server] Provider '{req.provider}' has p50 latency ~80-100s and frequently "
            f"exceeds the {_QUERY_TIMEOUT_SEC}s server timeout. Consider groq-llama or or-qwen30b."
        )

    # ── Year expansion: 'from FY23 onward' → 'FY23, FY24, FY25' ─────────────
    expanded = _expand_onward_years(req.query)
    if expanded != req.query:
        req = req.model_copy(update={"query": expanded})

    log.info(f"[server] Query: {req.query!r} | symbol={req.symbol} | provider={req.provider}")

    # BUG-FIX: NVIDIA NIM often completes AFTER the server's 504 has already been
    # sent (observed: 161s run after 160s timeout). The thread can't be truly
    # killed in Python, but we use a tighter per-provider timeout so the event
    # loop stops waiting sooner, freeing it for the next request.
    provider_timeout = 90 if req.provider in _SLOW_PROVIDERS else _QUERY_TIMEOUT_SEC

    try:
        # await directly since _run_query is now async and uses ainvoke
        future = _run_query(req)
        result = await asyncio.wait_for(future, timeout=provider_timeout)
        result["latency_sec"] = round(time.perf_counter() - t0, 2)
        log.info(f"[server] Done in {result['latency_sec']}s")
        return JSONResponse(content=result)
    except asyncio.TimeoutError:
        elapsed = round(time.perf_counter() - t0, 1)
        limit   = provider_timeout
        msg = (
            f"Query timed out after {elapsed}s (limit {limit}s for provider '{req.provider}'). "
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


@app.post("/query/stream")
async def query_stream_endpoint(req: QueryRequest):
    """
    Real-time SSE streaming query endpoint.
    Immediately streams retrieval metadata (sources) followed by live LLM tokens.
    """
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
                yield f"event: metadata\ndata: {json.dumps({'sources': result.get('sources', []), 'chunks_used': result.get('chunks_used', 0), 'sql_rows': result.get('sql_rows', 0), 'pipeline_mode': result.get('pipeline_mode', 'fallback')})}\n\n"
                yield f"event: token\ndata: {json.dumps({'delta': result.get('answer', ''), 'model_used': result.get('model_used', 'Fallback')})}\n\n"
                yield f"event: done\ndata: {json.dumps(result)}\n\n"
            except Exception as fallback_exc:
                yield f"event: error\ndata: {json.dumps({'detail': str(fallback_exc)})}\n\n"

    return StreamingResponse(
        sse_generator(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


async def _run_query(req: QueryRequest) -> dict:
    """
    Asynchronous query execution — runs ReAct agent asynchronously to free up
    FastAPI worker threads during long LLM generations.
    """

    # ── 1. Fast Parallel RAG (Sub-3s Latency) ─────────────────────────────────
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
        log.warning(f"[server] Fast parallel pipeline error: {e}; falling back to ReAct agent", exc_info=True)

    # ── 2. Fallback to Tool-Calling ReAct Agent ──────────────────────────────
    try:
        from agent.graph import get_agent_graph

        agent = get_agent_graph(user_query=req.query)
        
        # We pass the user's query and optionally the explicit symbol to the agent
        user_message = req.query
        if req.symbol:
            user_message = f"[User explicitly selected symbol: {req.symbol}] {req.query}"
            
        initial_state = {
            "messages": [("user", user_message)]
        }
        
        # Invoke the ReAct loop asynchronously
        result_state = await agent.ainvoke(initial_state)
        
        # The final answer is the last message generated by the AI
        final_message = result_state["messages"][-1].content

        from rag.rag_engine import _count_citations, _build_sources_list
        used_sql = any(
            getattr(m, "name", "") in {
                "get_financial_summary", "get_profit_loss", "get_balance_sheet",
                "get_cash_flow", "get_quarterly_results", "get_growth_metrics", "get_shareholding",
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
            "answer":        final_message,
            "model_used":    "openai/gpt-oss-120b (ReAct Agent)",
            "chunks_used":   0,
            "sql_rows":      1 if used_sql else 0,
            "insights":      0,
            "latency_sec":   0,
            "pipeline_mode": "react_agent",
            "sources":       sources,
            "charts":        [],
            "citations":     citations,
        }

    except ImportError:
        log.warning(
            "[server] LangGraph agent not available (langgraph not installed?) "
            "— falling back to legacy pipeline"
        )
    except Exception as e:
        log.error(f"[server] ReAct agent failed: {e}", exc_info=True)
        log.warning("[server] Falling back to legacy pipeline")

    # ── Legacy fallback (vectorless PageIndex tree pipeline) ───────────────────
    def _run_legacy():
        from rag.pageindex_tree import PageIndexTreeReasoner
        from rag.rag_engine import generate_answer

        symbol_list = [req.symbol] if req.symbol else None
        chunks = PageIndexTreeReasoner().retrieve(
            query=req.query, symbol_filter=symbol_list, doc_type=req.doc_type, top_k=12
        ).chunks

        response = generate_answer(
            query          = req.query,
            chunks         = chunks,
            doc_type       = req.doc_type,
            symbol         = req.symbol,
            resolved_years = [req.year] if req.year else None,
            explicit_years = [req.year] if req.year else None,
            provider_id    = req.provider if req.provider != "auto" else None,
            auto           = req.provider == "auto",
        )

        return {
            "answer":        response.answer,
            "model_used":    response.model_used,
            "chunks_used":   response.chunks_used,
            "sql_rows":      getattr(response, "sql_rows", 0),
            "insights":      getattr(response, "insights", 0),
            "latency_sec":   0,   # filled by caller
            "pipeline_mode": getattr(response, "pipeline_mode", "full"),
            "sources":       getattr(response, "sources", []),
            "charts":        getattr(response, "charts", []),
            "citations":     getattr(response, "citations", 0),
        }
        
    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(_QUERY_EXECUTOR, _run_legacy)


# ─────────────────────────────────────────────────────────────────────────────
# Health check
# ─────────────────────────────────────────────────────────────────────────────

@app.get("/providers")
async def providers_endpoint():
    """Return available provider list so query_client can show the menu."""
    try:
        from rag.rag_engine import build_provider_catalogue
        cat = build_provider_catalogue()
        return [{"id": e.id, "label": e.label, "note": e.context_note} for e in cat]
    except Exception as e:
        return []


@app.get("/providers/validate")
async def providers_validate():
    """Validate configured LLM providers live and refresh the server cache."""
    healthy = await _validate_all_providers_async()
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


@app.get("/health")
async def health():
    import os
    import glob
    
    status_details = {}
    
    # 1. Financial SQL API (MCP backend) reachability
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
    
    # 2. OpenKB wiki directory check
    wiki_path = os.path.join(os.path.dirname(__file__), "data", "openkb_wiki", "wiki", "summaries")
    wiki_ok = False
    if os.path.exists(wiki_path):
        md_files = glob.glob(os.path.join(wiki_path, "*.md"))
        if md_files:
            wiki_ok = True
    status_details["openkb_wiki"] = "ok" if wiki_ok else "missing_or_empty"
    
    # 3. LLM provider health
    llm_ok = len(HEALTHY_PROVIDERS) > 0
    status_details["llm_providers"] = "ok" if llm_ok else "no_healthy_providers"
    
    # 4. Overall status
    if bridge_ok and wiki_ok and llm_ok:
        overall_status = "healthy"
    elif not wiki_ok and not llm_ok:
        overall_status = "unhealthy"
    else:
        overall_status = "degraded"
        
    return {
        "status":             overall_status,
        "details":            status_details,
        "healthy_providers":  len(HEALTHY_PROVIDERS),
        "slow_providers":     list(_SLOW_PROVIDERS),
        "remapped_providers": _PROVIDER_REMAP,
        "mode":               "pageindex",
        "pageindex_mode":     "cloud" if os.getenv("PAGEINDEX_API_KEY", "").strip() else "local",
        "user_db_backend":    get_storage_backend(),
        "server_timeout_sec": _QUERY_TIMEOUT_SEC,
    }


# ─────────────────────────────────────────────────────────────────────────────
# Entry point
# ─────────────────────────────────────────────────────────────────────────────


# ---------------------------------------------------------
# OpenAI Compatible Endpoint
# ---------------------------------------------------------
@app.post("/v1/chat/completions")
async def openai_chat_completions(req: ChatCompletionRequest):
    # Extract the last user message
    user_msg = next((m.content for m in reversed(req.messages) if m.role == "user"), "")
    
    # Create the internal request object
    internal_req = QueryRequest(
        query=user_msg,
        doc_type=req.doc_type,
        symbol=req.symbol,
        provider=req.model,
        year=req.year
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
                                doc = "Structured DB" if dt in ("sql_data", "shareholding") else ("Annual Report" if dt == "annual_report" else "Concall")
                                trailer += f"- **[SRC-{i}]** {sym} {doc}{yr_str}\n"
                        if charts:
                            trailer += f"\n\n```json:financial-charts\n{json.dumps(charts)}\n```"
                        if trailer:
                            yield f"data: {json.dumps({'choices': [{'delta': {'content': trailer}}]})}\n\n"
            except Exception as exc:
                yield f"data: {json.dumps({'choices': [{'delta': {'content': f'Error: {exc}'}}]})}\n\n"
            yield "data: [DONE]\n\n"
        return StreamingResponse(event_generator(), media_type="text/event-stream")
    else:
        future = _run_query(internal_req)
        result = await asyncio.wait_for(future, timeout=_QUERY_TIMEOUT_SEC)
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
            "choices": [{
                "index": 0,
                "message": {
                    "role": "assistant",
                    "content": answer
                },
                "finish_reason": "stop"
            }]
        }

# ---------------------------------------------------------
# RBAC Authentication Models & Endpoints
# ---------------------------------------------------------
from auth import login_user, register_user, logout_token, verify_auth_token
from whatsapp.credits import get_credit_manager
from user_data import (
    get_user_chats,
    get_user_chat_detail,
    append_chat_messages,
    rename_user_chat,
    search_user_chats,
    save_user_chats,
    delete_user_chat,
    get_user_watchlist_enriched,
    get_user_watchlist_symbols,
    add_to_user_watchlist,
    remove_from_user_watchlist,
    get_all_web_watchlists,
    get_storage_backend,
)

class LoginRequest(BaseModel):
    username: str
    password: str

class RegisterRequest(BaseModel):
    username: str
    password: str
    name: Optional[str] = ""
    role: Optional[str] = "user"

class WhatsAppLimitRequest(BaseModel):
    phone: str
    limit: int
    whitelist: bool = False

def _get_user_from_header(authorization: Optional[str]) -> Optional[dict]:
    if not authorization:
        return None
    token = authorization.replace("Bearer ", "").strip()
    return verify_auth_token(token)

@app.post("/api/auth/login")
async def api_login(req: LoginRequest):
    res = login_user(req.username, req.password)
    if not res:
        raise HTTPException(status_code=401, detail="Invalid credentials. Default: admin / admin123 or user / user123")
    return res

@app.post("/api/auth/register")
async def api_register(req: RegisterRequest):
    res = register_user(req.username, req.password, name=req.name or "", role=req.role or "user")
    if not res:
        raise HTTPException(status_code=400, detail="Username already exists")
    return res

@app.get("/api/auth/me")
async def api_me(authorization: Optional[str] = Header(None)):
    user = _get_user_from_header(authorization)
    if not user:
        raise HTTPException(status_code=401, detail="Invalid or expired session token")
    return {"user": user, "storage_backend": get_storage_backend()}

@app.post("/api/auth/logout")
async def api_logout(authorization: Optional[str] = Header(None)):
    if authorization:
        token = authorization.replace("Bearer ", "").strip()
        logout_token(token)
    return {"status": "ok"}

# ---------------------------------------------------------
# User-Specific Chat History Endpoints (Incremental + Full Compat)
# ---------------------------------------------------------
class ChatSaveRequest(BaseModel):
    chats: List[Dict[str, Any]]

class ChatAppendMessagesRequest(BaseModel):
    title: Optional[str] = None
    provider_pref: str = "auto"
    messages: List[Dict[str, Any]]

class ChatPatchRequest(BaseModel):
    title: Optional[str] = None
    is_pinned: Optional[bool] = None

class WatchlistAddRequest(BaseModel):
    symbol: str

@app.get("/api/user/chats")
async def api_get_user_chats(
    authorization: Optional[str] = Header(None),
    summary: bool = False,
    limit: int = Query(50, ge=1, le=200),
):
    user = _get_user_from_header(authorization)
    username = user["username"] if user else "anonymous"
    return {
        "chats": get_user_chats(username, include_messages=not summary, limit=limit),
        "username": username,
        "storage_backend": get_storage_backend(),
    }

@app.get("/api/user/chats/search")
async def api_search_user_chats(
    q: str = Query(..., min_length=1),
    limit: int = Query(20, ge=1, le=100),
    authorization: Optional[str] = Header(None),
):
    user = _get_user_from_header(authorization)
    username = user["username"] if user else "anonymous"
    return {"results": search_user_chats(username, q, limit=limit), "username": username}

@app.get("/api/user/chats/{chat_id}")
async def api_get_user_chat_detail(chat_id: str, authorization: Optional[str] = Header(None)):
    user = _get_user_from_header(authorization)
    username = user["username"] if user else "anonymous"
    chat = get_user_chat_detail(username, chat_id)
    if not chat:
        raise HTTPException(status_code=404, detail="Chat session not found")
    return {"chat": chat, "username": username}

@app.post("/api/user/chats")
async def api_save_user_chats(req: ChatSaveRequest, authorization: Optional[str] = Header(None)):
    user = _get_user_from_header(authorization)
    username = user["username"] if user else "anonymous"
    ok = save_user_chats(username, req.chats)
    return {"status": "ok" if ok else "error", "username": username}

@app.post("/api/user/chats/{chat_id}/messages")
async def api_append_chat_messages(
    chat_id: str,
    req: ChatAppendMessagesRequest,
    authorization: Optional[str] = Header(None),
):
    user = _get_user_from_header(authorization)
    username = user["username"] if user else "anonymous"
    try:
        ok = append_chat_messages(
            username=username,
            chat_id=chat_id,
            messages=req.messages,
            title=req.title,
            provider_pref=req.provider_pref,
        )
        return {"status": "ok" if ok else "error", "chat_id": chat_id, "username": username}
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc))

@app.patch("/api/user/chats/{chat_id}")
async def api_patch_user_chat(
    chat_id: str,
    req: ChatPatchRequest,
    authorization: Optional[str] = Header(None),
):
    user = _get_user_from_header(authorization)
    username = user["username"] if user else "anonymous"
    ok = rename_user_chat(username, chat_id, title=req.title, is_pinned=req.is_pinned)
    return {"status": "ok" if ok else "not_found", "chat_id": chat_id}

@app.delete("/api/user/chats/{chat_id}")
async def api_delete_user_chat(chat_id: str, authorization: Optional[str] = Header(None)):
    user = _get_user_from_header(authorization)
    username = user["username"] if user else "anonymous"
    ok = delete_user_chat(username, chat_id)
    return {"status": "ok" if ok else "error"}

# ---------------------------------------------------------
# User-Specific Stock Watchlist Endpoints
# ---------------------------------------------------------
@app.get("/api/user/watchlist")
async def api_get_user_watchlist(authorization: Optional[str] = Header(None)):
    user = _get_user_from_header(authorization)
    username = user["username"] if user else "user"
    return {"watchlist": get_user_watchlist_enriched(username), "username": username}

@app.post("/api/user/watchlist")
async def api_add_user_watchlist(req: WatchlistAddRequest, authorization: Optional[str] = Header(None)):
    user = _get_user_from_header(authorization)
    username = user["username"] if user else "user"
    add_to_user_watchlist(username, req.symbol)
    return {"status": "ok", "watchlist": get_user_watchlist_enriched(username)}

@app.delete("/api/user/watchlist/{symbol}")
async def api_remove_user_watchlist(symbol: str, authorization: Optional[str] = Header(None)):
    user = _get_user_from_header(authorization)
    username = user["username"] if user else "user"
    remove_from_user_watchlist(username, symbol)
    return {"status": "ok", "watchlist": get_user_watchlist_enriched(username)}

# Backwards compatible /api/login for legacy clients
@app.post("/api/login")
async def admin_login(creds: dict):
    u = creds.get("username", "admin")
    p = creds.get("password", "")
    res = login_user(u, p)
    if res:
        return {"token": res["token"], "role": res["user"]["role"]}
    if p == "admin" or p == "admin123":
        res = login_user("admin", "admin123")
        if res:
            return {"token": res["token"], "role": "admin"}
    raise HTTPException(status_code=401, detail="Invalid password")

# ---------------------------------------------------------
# Admin Document Management & Ingestion Endpoints
# ---------------------------------------------------------
@app.get("/api/admin/documents")
@app.get("/api/documents")
def list_documents():
    """List all documents in knowledge base: master catalog, ingested, and pending raw files."""
    import glob
    wiki_path = os.path.join(os.path.dirname(__file__), "data", "openkb_wiki", "wiki", "summaries")
    sources_path = os.path.join(os.path.dirname(__file__), "data", "openkb_wiki", "wiki", "sources")
    raw_path = os.path.join(os.path.dirname(__file__), "data", "openkb_wiki", "raw")
    os.makedirs(wiki_path, exist_ok=True)
    os.makedirs(sources_path, exist_ok=True)
    os.makedirs(raw_path, exist_ok=True)
    
    # Helper to detect symbol from filename or content using OpenKB metadata + EntityRegistry
    def detect_sym(filename: str, fpath: str = "") -> str:
        head = ""
        if fpath and os.path.exists(fpath):
            try:
                with open(fpath, "r", encoding="utf-8", errors="ignore") as rf:
                    head = rf.read(1500)
            except Exception:
                head = ""
        try:
            from rag.pageindex_tree import _parse_chunk_metadata
            sym, _, _ = _parse_chunk_metadata(head, os.path.splitext(filename)[0])
            if sym and sym != "Unknown":
                return sym
        except Exception:
            pass
        if head:
            m = re.search(r'\[SYMBOL:\s*([A-Za-z0-9_-]+)\]', head)
            if m:
                return m.group(1).upper()
            m2 = re.search(r'(?mi)^symbol:\s*["\']?([A-Za-z0-9_&-]+)["\']?\s*$', head)
            if m2:
                return m2.group(1).upper()
        return "GENERAL"

    # 1. Ingested items in wiki/summaries
    files = glob.glob(os.path.join(wiki_path, "*.md"))
    ingested_list = []
    ingested_stems = set()
    ingested_sym_stems = set()
    
    for f in sorted(files, key=os.path.getmtime, reverse=True):
        basename = os.path.basename(f)
        stem = os.path.splitext(basename)[0]
        ingested_stems.add(stem.lower())
        size_kb = round(os.path.getsize(f) / 1024, 1)
        mtime = time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(os.path.getmtime(f)))
        is_concall = "transcript" in basename.lower() or "concall" in basename.lower()
        doc_type = "Concall Transcript" if is_concall else "Annual Report"
        sym = detect_sym(basename, f)
        ingested_sym_stems.add((sym.upper(), stem.lower()))
            
        ingested_list.append({
            "name": basename.replace(".md", ".pdf"),
            "file_name": basename,
            "symbol": sym,
            "doc_type": doc_type,
            "size_kb": size_kb,
            "last_modified": mtime,
            "status": "ingested",
            "ingested": True,
            "view_url": f"/api/documents/view?name={basename}"
        })

    # 2. Raw files in raw/
    raw_files = glob.glob(os.path.join(raw_path, "*.*"))
    pending_list = []
    raw_master_list = []
    
    for rf in sorted(raw_files, key=os.path.getmtime, reverse=True):
        raw_basename = os.path.basename(rf)
        raw_stem = os.path.splitext(raw_basename)[0]
        size_kb = round(os.path.getsize(rf) / 1024, 1)
        mtime = time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(os.path.getmtime(rf)))
        is_concall = "transcript" in raw_basename.lower() or "concall" in raw_basename.lower()
        doc_type = "Concall Transcript" if is_concall else "Annual Report"
        sym = detect_sym(raw_basename, rf)
        is_already_ingested = raw_stem.lower() in ingested_stems
        
        raw_item = {
            "name": raw_basename,
            "file_name": raw_basename,
            "symbol": sym,
            "doc_type": doc_type,
            "size_kb": size_kb,
            "last_modified": mtime,
            "status": "ingested" if is_already_ingested else "pending",
            "ingested": is_already_ingested,
            "view_url": f"/api/documents/view?name={raw_basename}"
        }
        raw_master_list.append(raw_item)
        if not is_already_ingested:
            pending_list.append(raw_item)

    # 2.5 MinIO bucket PDFs (pending unless already ingested in wiki/summaries)
    minio_items = []
    try:
        from compilation_bridge import _minio_client, list_minio_pdfs
        m_client = _minio_client()
        for mp in list_minio_pdfs(client=m_client):
            m_name = os.path.basename(mp["key"])
            m_stem = os.path.splitext(m_name)[0]
            m_sym = (mp.get("symbol") or "GENERAL").upper()
            sym_prefixed_stem = f"{m_sym.lower()}_{m_stem.lower()}"
            already = (
                sym_prefixed_stem in ingested_stems
                or (m_sym, m_stem.lower()) in ingested_sym_stems
            )
            import urllib.parse
            m_doc_type = "Concall Transcript" if mp.get("doc_type") == "concall" else "Annual Report"
            m_item = {
                "name": m_name,
                "file_name": m_name,
                "minio_key": mp["minio_key"],
                "source": "minio",
                "symbol": m_sym,
                "doc_type": m_doc_type,
                "size_kb": round((mp.get("size_bytes") or 0) / 1024, 1),
                "last_modified": str(mp.get("year") or ""),
                "status": "ingested" if already else "pending",
                "ingested": already,
                "view_url": (
                    f"/api/documents/view?name={urllib.parse.quote(m_name)}"
                    f"&minio_key={urllib.parse.quote(mp['minio_key'])}"
                ),
            }
            minio_items.append(m_item)
    except Exception as m_err:
        log.warning(f"[admin] Could not list MinIO PDFs: {m_err}")

    # 3. Complete master list of every document available across system
    all_docs = []
    seen_stems = set()
    # Add ingested first
    for item in ingested_list:
        st = os.path.splitext(item["file_name"])[0].lower()
        seen_stems.add(st)
        all_docs.append(item)
    # Add raw items not already in all_docs
    for item in raw_master_list:
        st = os.path.splitext(item["file_name"])[0].lower()
        if st not in seen_stems:
            seen_stems.add(st)
            all_docs.append(item)
    # Add MinIO items (keyed by minio_key so same-named reports across companies stay distinct)
    seen_minio_keys = set()
    for item in minio_items:
        mk = item["minio_key"]
        if mk not in seen_minio_keys:
            seen_minio_keys.add(mk)
            all_docs.append(item)
            if not item["ingested"]:
                pending_list.append(item)

    return {
        "all_documents": all_docs,
        "ingested": ingested_list,
        "pending": pending_list,
        "raw_files": raw_master_list,
        "documents": all_docs,
        "total_all": len(all_docs),
        "total_ingested": len(ingested_list),
        "total_pending": len(pending_list),
        "total": len(all_docs),
        "concalls": [d for d in all_docs if d["doc_type"] == "Concall Transcript"],
        "annual_reports": [d for d in all_docs if d["doc_type"] == "Annual Report"]
    }

class IngestItemRequest(BaseModel):
    filename: str
    symbol: Optional[str] = "HAL"
    doc_type: Optional[str] = "annual_report"
    minio_key: Optional[str] = None
    ingest_engine: Optional[str] = "auto"


_INGEST_JOBS: Dict[str, Dict[str, Any]] = {}
_INGEST_JOBS_LOCK = threading.Lock()


def _create_ingest_job(
    filename: str,
    symbol: str,
    doc_type: str,
    ingest_engine: str = "auto",
) -> Dict[str, Any]:
    job_id = str(uuid.uuid4())
    job = {
        "job_id": job_id,
        "filename": filename,
        "file_name": f"{os.path.splitext(filename)[0]}.md",
        "symbol": (symbol or "GENERAL").upper(),
        "doc_type": doc_type or "annual_report",
        "ingest_engine": (ingest_engine or "auto").strip().lower(),
        "ingest_model": "",
        "status": "queued",
        "stage": "Queued for ingestion...",
        "progress_pct": 0,
        "pages_processed": 0,
        "total_pages": 0,
        "chars_indexed": 0,
        "error": None,
        "started_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "finished_at": None,
    }
    with _INGEST_JOBS_LOCK:
        _INGEST_JOBS[job_id] = job
        # Keep bounded history (most recent 50 jobs)
        if len(_INGEST_JOBS) > 50:
            oldest_key = next(iter(_INGEST_JOBS))
            _INGEST_JOBS.pop(oldest_key, None)
    return dict(job)


def _update_ingest_job(job_id: str, **fields: Any) -> None:
    with _INGEST_JOBS_LOCK:
        if job_id in _INGEST_JOBS:
            _INGEST_JOBS[job_id].update(fields)


def _execute_ingest_job(
    job_id: str,
    filename: str,
    symbol: str,
    doc_type: str,
    content_bytes: Optional[bytes] = None,
    minio_key: Optional[str] = None,
    ingest_engine: str = "auto",
) -> Dict[str, Any]:
    """Run direct PageIndex ingestion and incremental retriever refresh."""
    wiki_root = os.path.join(os.path.dirname(__file__), "data", "openkb_wiki")

    def _on_progress(pct: int, stage: str, pages_done: int, total_pages: int) -> None:
        status = "indexing" if pct >= 90 else "extracting"
        _update_ingest_job(
            job_id,
            status=status,
            progress_pct=pct,
            stage=stage,
            pages_processed=pages_done,
            total_pages=total_pages,
        )

    try:
        from rag.pageindex_pipeline import ingest_via_pageindex

        res = ingest_via_pageindex(
            filename=filename,
            symbol=symbol or "GENERAL",
            doc_type=doc_type or "annual_report",
            wiki_dir=wiki_root,
            content_bytes=content_bytes,
            minio_key=minio_key,
            ingest_engine=ingest_engine,
            progress_cb=_on_progress,
        )
        log.info(
            f"[admin] PageIndex ingested {filename} ({res.mode}, model={res.ingest_model}) -> {res.summary_path}"
        )
        _update_ingest_job(
            job_id,
            status="completed",
            progress_pct=100,
            stage=f"Completed & indexed ({res.mode} • {res.ingest_model})",
            pages_processed=res.pages_processed,
            total_pages=res.total_pages,
            chars_indexed=res.chars_indexed,
            file_name=os.path.basename(res.summary_path),
            ingest_engine=res.mode,
            ingest_model=res.ingest_model,
            finished_at=time.strftime("%Y-%m-%d %H:%M:%S"),
        )
    except Exception as exc:
        log.exception(f"[admin] Ingestion job {job_id} failed: {exc}")
        _update_ingest_job(
            job_id,
            status="failed",
            error=str(exc),
            stage=f"Failed: {exc}",
            finished_at=time.strftime("%Y-%m-%d %H:%M:%S"),
        )

    with _INGEST_JOBS_LOCK:
        return dict(_INGEST_JOBS[job_id])


@app.post("/api/admin/documents/ingest/start")
async def start_ingest_document_item(req: IngestItemRequest):
    """Start pending document ingestion in background and return a trackable job_id."""
    engine = req.ingest_engine or "auto"
    job = _create_ingest_job(req.filename, req.symbol or "HAL", req.doc_type or "annual_report", engine)
    loop = asyncio.get_running_loop()
    loop.run_in_executor(
        None,
        _execute_ingest_job,
        job["job_id"],
        req.filename,
        req.symbol or "HAL",
        req.doc_type or "annual_report",
        None,
        req.minio_key,
        engine,
    )
    return job


@app.get("/api/admin/ingest/status/{job_id}")
async def get_ingest_job_status(job_id: str):
    """Return live progress (0-100%, pages_processed/total_pages, stage) for an ingestion job."""
    with _INGEST_JOBS_LOCK:
        job = _INGEST_JOBS.get(job_id)
        if not job:
            raise HTTPException(status_code=404, detail=f"Ingestion job '{job_id}' not found")
        return dict(job)


@app.get("/api/admin/ingest/jobs")
async def list_ingest_jobs():
    """Return recent admin ingestion jobs (newest first)."""
    with _INGEST_JOBS_LOCK:
        jobs = list(reversed(list(_INGEST_JOBS.values())))
    return {"jobs": jobs}


@app.post("/api/admin/documents/ingest")
@app.post("/api/ingest")
async def ingest_document_item(req: IngestItemRequest):
    """Ingest a pending document via PageIndex and reindex live."""
    engine = req.ingest_engine or "auto"
    job = _create_ingest_job(req.filename, req.symbol or "HAL", req.doc_type or "annual_report", engine)
    loop = asyncio.get_running_loop()
    result = await loop.run_in_executor(
        None,
        _execute_ingest_job,
        job["job_id"],
        req.filename,
        req.symbol or "HAL",
        req.doc_type or "annual_report",
        None,
        req.minio_key,
        engine,
    )
    if result["status"] == "failed":
        raise HTTPException(status_code=400, detail=result.get("error") or "Ingestion failed")
    return {
        "status": "success",
        "job_id": result["job_id"],
        "message": f"Successfully ingested {req.filename} via PageIndex",
        "file_name": result["file_name"],
        "symbol": result["symbol"],
        "ingest_engine": result.get("ingest_engine", engine),
        "ingest_model": result.get("ingest_model", ""),
        "pages_processed": result["pages_processed"],
        "total_pages": result["total_pages"],
        "chars_indexed": result["chars_indexed"],
    }


class ScreenerIngestRequest(BaseModel):
    url: str
    filename: str
    symbol: str
    doc_type: str = "annual_report"
    title: Optional[str] = ""
    year: Optional[int] = 0
    period_label: Optional[str] = ""
    ingest_engine: Optional[str] = "auto"


def _execute_screener_ingest_job(job_id: str, req: ScreenerIngestRequest) -> Dict[str, Any]:
    wiki_root = os.path.join(os.path.dirname(__file__), "data", "openkb_wiki")
    engine = req.ingest_engine or "auto"

    def _on_progress(pct: int, stage: str, pages_done: int, total_pages: int) -> None:
        status = "indexing" if pct >= 90 else "extracting"
        _update_ingest_job(
            job_id,
            status=status,
            progress_pct=pct,
            stage=stage,
            pages_processed=pages_done,
            total_pages=total_pages,
        )

    try:
        from rag.screener_scraper import download_screener_pdf, record_screener_ingested
        from rag.pageindex_pipeline import ingest_via_pageindex

        _update_ingest_job(
            job_id,
            status="extracting",
            progress_pct=3,
            stage="Downloading PDF from Screener.in source...",
        )
        pdf_bytes = download_screener_pdf(req.url)

        res = ingest_via_pageindex(
            filename=req.filename,
            symbol=(req.symbol or "GENERAL").upper(),
            doc_type=req.doc_type or "annual_report",
            wiki_dir=wiki_root,
            content_bytes=pdf_bytes,
            minio_key=None,
            ingest_engine=engine,
            progress_cb=_on_progress,
        )
        record_screener_ingested(
            url=req.url,
            symbol=res.symbol,
            doc_name=res.doc_name,
            doc_type=res.doc_type,
            title=req.title or req.filename,
            year=req.year or 0,
            period_label=req.period_label or "",
            pages_processed=res.pages_processed,
            ingest_mode=res.mode,
            ingest_model=res.ingest_model,
            wiki_dir=wiki_root,
        )
        log.info(
            f"[admin] Screener ingested {req.filename} for {res.symbol} "
            f"({res.mode}, model={res.ingest_model}, pages={res.pages_processed}) -> {res.summary_path}"
        )
        _update_ingest_job(
            job_id,
            status="completed",
            progress_pct=100,
            stage=f"Completed & tracked ({res.mode} • {res.ingest_model})",
            pages_processed=res.pages_processed,
            total_pages=res.total_pages,
            chars_indexed=res.chars_indexed,
            file_name=os.path.basename(res.summary_path),
            ingest_engine=res.mode,
            ingest_model=res.ingest_model,
            finished_at=time.strftime("%Y-%m-%d %H:%M:%S"),
        )
    except Exception as exc:
        log.exception(f"[admin] Screener ingestion job {job_id} failed: {exc}")
        _update_ingest_job(
            job_id,
            status="failed",
            error=str(exc),
            stage=f"Failed: {exc}",
            finished_at=time.strftime("%Y-%m-%d %H:%M:%S"),
        )

    with _INGEST_JOBS_LOCK:
        return dict(_INGEST_JOBS[job_id])


@app.get("/api/admin/screener/search")
async def search_screener_documents(
    symbol: str = Query(..., min_length=1),
    include_ppts: bool = Query(True),
    mode: str = Query("screener"),
):
    """
    Search Screener.in for a stock symbol (direct mode, or 'auto' fallback when
    Lambda/MinIO fails to return documents for that symbol).
    """
    wiki_root = os.path.join(os.path.dirname(__file__), "data", "openkb_wiki")
    loop = asyncio.get_running_loop()

    def _run_search() -> Dict[str, Any]:
        from rag.screener_scraper import fetch_documents_with_fallback, scrape_screener_documents

        if mode.strip().lower() == "auto":
            def _primary_lambda_minio(sym: str) -> List[Dict[str, Any]]:
                catalog = list_documents()
                target = sym.strip().upper()
                return [
                    d for d in catalog.get("all_documents", [])
                    if (d.get("symbol") or "").upper() == target
                ]

            return fetch_documents_with_fallback(
                symbol,
                primary_loader=_primary_lambda_minio,
                include_ppts=include_ppts,
                wiki_dir=wiki_root,
            )

        res = scrape_screener_documents(
            symbol,
            include_ppts=include_ppts,
            wiki_dir=wiki_root,
        )
        res["fallback_triggered"] = False
        res["primary_error"] = None
        return res

    try:
        return await loop.run_in_executor(None, _run_search)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except Exception as exc:
        log.warning(f"[admin] Screener search failed for '{symbol}': {exc}")
        raise HTTPException(status_code=502, detail=f"Screener.in lookup failed: {exc}")


@app.get("/api/admin/screener/ingested")
async def get_screener_ingested_docs(symbol: Optional[str] = Query(None)):
    """Return all Screener.in documents that have been ingested and tracked."""
    from rag.screener_scraper import list_screener_ingested

    wiki_root = os.path.join(os.path.dirname(__file__), "data", "openkb_wiki")
    items = list_screener_ingested(symbol=symbol, wiki_dir=wiki_root)
    return {"ingested": items, "total": len(items)}


@app.post("/api/admin/screener/ingest/start")
async def start_screener_ingest(req: ScreenerIngestRequest):
    """Download a Screener.in document PDF and ingest it via PageIndex in the background."""
    engine = req.ingest_engine or "auto"
    job = _create_ingest_job(req.filename, req.symbol or "GENERAL", req.doc_type or "annual_report", engine)
    loop = asyncio.get_running_loop()
    loop.run_in_executor(None, _execute_screener_ingest_job, job["job_id"], req)
    return job

# ---------------------------------------------------------
# ---------------------------------------------------------
def _resolve_wiki_document_assets(
    wiki_dir: str,
    ref: str = "",
    doc_id: str = "",
    symbol: str = "",
) -> Dict[str, Any]:
    """
    Resolve a document's PDF path, pageindex DB metadata, JSON pages, and markdown/source path.
    Shared by /api/documents/view, /api/documents/content, and /api/documents/page-image.
    """
    import glob
    import sqlite3
    from pathlib import Path

    wiki_root = Path(wiki_dir)
    db_path = wiki_root / ".openkb" / "pageindex.db"
    files_default_dir = wiki_root / ".openkb" / "files" / "default"
    sources_dir = wiki_root / "wiki" / "sources"
    summaries_dir = wiki_root / "wiki" / "summaries"
    raw_dir = wiki_root / "raw"

    clean_ref = os.path.basename((ref or "").strip())
    stem = os.path.splitext(clean_ref)[0]

    resolved_doc_id = (doc_id or "").strip()
    doc_name = stem
    db_file_path = ""
    structure_nodes: List[Dict[str, Any]] = []

    if db_path.exists():
        try:
            with contextlib.closing(sqlite3.connect(str(db_path))) as conn:
                conn.row_factory = sqlite3.Row
                row = None
                if resolved_doc_id:
                    row = conn.execute(
                        "SELECT doc_id, doc_name, file_path, structure FROM documents WHERE doc_id = ? LIMIT 1",
                        (resolved_doc_id,),
                    ).fetchone()
                if row is None and stem:
                    row = conn.execute(
                        "SELECT doc_id, doc_name, file_path, structure FROM documents WHERE doc_name = ? LIMIT 1",
                        (stem,),
                    ).fetchone()
                if row is None and stem:
                    row = conn.execute(
                        "SELECT doc_id, doc_name, file_path, structure FROM documents WHERE lower(doc_name) LIKE ? ORDER BY fiscal_year DESC, created_at DESC LIMIT 1",
                        (f"%{stem.lower()}%",),
                    ).fetchone()
                if row is None and symbol and not stem:
                    row = conn.execute(
                        "SELECT doc_id, doc_name, file_path, structure FROM documents WHERE upper(symbol) = ? ORDER BY fiscal_year DESC, created_at DESC LIMIT 1",
                        (symbol.upper(),),
                    ).fetchone()
                if row is not None:
                    resolved_doc_id = str(row["doc_id"] or resolved_doc_id)
                    doc_name = str(row["doc_name"] or doc_name)
                    db_file_path = str(row["file_path"] or "")
                    try:
                        structure_nodes = json.loads(row["structure"] or "[]") or []
                    except Exception:
                        structure_nodes = []
        except Exception:
            pass

    # Locate PDF on disk
    pdf_candidates: List[Path] = []
    if resolved_doc_id:
        pdf_candidates.append(files_default_dir / f"{resolved_doc_id}.pdf")
    if db_file_path and db_file_path.lower().endswith(".pdf"):
        pdf_candidates.append(Path(db_file_path))
    if clean_ref and clean_ref.lower().endswith(".pdf"):
        pdf_candidates.append(raw_dir / clean_ref)
    if stem:
        pdf_candidates.append(raw_dir / f"{stem}.pdf")
    if doc_name:
        pdf_candidates.append(raw_dir / f"{doc_name}.pdf")

    pdf_path: Optional[Path] = next((p for p in pdf_candidates if p.exists() and p.is_file()), None)
    if pdf_path is None and stem and raw_dir.exists():
        for match in raw_dir.glob(f"*{stem}*.pdf"):
            if match.is_file():
                pdf_path = match
                break

    # Locate pages JSON (wiki/sources/<doc_name>.json or DB fallback)
    pages_list: List[Dict[str, Any]] = []
    json_candidates = []
    for cand_name in filter(None, dict.fromkeys([doc_name, stem])):
        json_candidates.append(sources_dir / f"{cand_name}.json")
    json_path = next((p for p in json_candidates if p.exists() and p.is_file()), None)
    if json_path is not None:
        try:
            loaded = json.loads(json_path.read_text(encoding="utf-8"))
            if isinstance(loaded, list):
                pages_list = loaded
        except Exception:
            pages_list = []
    elif db_path.exists() and (resolved_doc_id or doc_name):
        try:
            with contextlib.closing(sqlite3.connect(str(db_path))) as conn:
                if resolved_doc_id:
                    prow = conn.execute("SELECT pages FROM documents WHERE doc_id = ?", (resolved_doc_id,)).fetchone()
                else:
                    prow = conn.execute("SELECT pages FROM documents WHERE doc_name = ?", (doc_name,)).fetchone()
                if prow and prow[0]:
                    loaded = json.loads(prow[0])
                    if isinstance(loaded, list):
                        pages_list = loaded
        except Exception:
            pages_list = []

    # Locate markdown/text fallback
    text_path: Optional[Path] = None
    for cand_name in filter(None, dict.fromkeys([doc_name, stem])):
        for folder in (summaries_dir, sources_dir, raw_dir):
            for ext in (".md", ".txt", ".json"):
                p = folder / f"{cand_name}{ext}"
                if p.exists() and p.is_file():
                    text_path = p
                    break
            if text_path:
                break
        if text_path:
            break

    if text_path is None and stem:
        for folder in (summaries_dir, sources_dir):
            for f in glob.glob(str(folder / "*.*")):
                bn = os.path.splitext(os.path.basename(f))[0].lower()
                if stem.lower() in bn or bn in stem.lower():
                    text_path = Path(f)
                    break
            if text_path:
                break

    if text_path is None and symbol and not stem:
        sym_upper = symbol.upper()
        for folder in (summaries_dir, sources_dir):
            for f in glob.glob(str(folder / "*.md")):
                if sym_upper in os.path.basename(f).upper():
                    text_path = Path(f)
                    break
            if text_path:
                break

    return {
        "doc_id": resolved_doc_id,
        "doc_name": doc_name or stem,
        "pdf_path": str(pdf_path) if pdf_path else None,
        "pages": pages_list,
        "structure": structure_nodes,
        "text_path": str(text_path) if text_path else None,
        "files_default_dir": str(files_default_dir),
    }


def _list_extracted_images_for_page(
    wiki_dir: str,
    doc_id: str,
    page_num: int,
    pages_list: Sequence[Dict[str, Any]] = (),
) -> List[Dict[str, Any]]:
    """Return sorted extracted image metadata + API URLs for a given doc_id and 1-based page."""
    from pathlib import Path
    from urllib.parse import quote

    if not doc_id or not re.fullmatch(r"[A-Za-z0-9_-]+", doc_id):
        return []

    img_dir = Path(wiki_dir) / ".openkb" / "files" / "default" / doc_id / "images"
    meta_by_name: Dict[str, Dict[str, Any]] = {}
    for p in pages_list:
        if int(p.get("page") or 0) == page_num:
            for im in p.get("images") or []:
                raw_p = str(im.get("path") or "")
                if raw_p:
                    meta_by_name[os.path.basename(raw_p)] = im
            break

    found_files: Dict[str, Path] = {}
    if img_dir.exists() and img_dir.is_dir():
        for ext in ("png", "jpg", "jpeg", "webp"):
            for fp in img_dir.glob(f"p{page_num}_img*.{ext}"):
                if fp.is_file():
                    found_files[fp.name] = fp

    results: List[Dict[str, Any]] = []
    for fname, fp in found_files.items():
        m = meta_by_name.get(fname, {})
        w = int(m.get("width") or 0)
        h = int(m.get("height") or 0)
        results.append({
            "filename": fname,
            "width": w,
            "height": h,
            "area": w * h,
            "url": f"/api/documents/extracted-image?doc_id={quote(doc_id)}&filename={quote(fname)}",
        })

    non_tiny = [r for r in results if r["area"] == 0 or (r["width"] >= 48 and r["height"] >= 48)]
    chosen = non_tiny if non_tiny else results
    chosen.sort(key=lambda r: (r["area"], r["filename"]), reverse=True)
    return chosen


def _clean_page_markdown_text(text: str) -> str:
    """Strip broken local absolute-path image tags inserted by local PDF extractors."""
    if not text:
        return ""
    cleaned = re.sub(r"!\[[^\]]*\]\([^\)]*(?:images[\\/]|\\Users\\|/home/|[A-Za-z]:\\)[^\)]*\)", "", text)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned).strip()
    return cleaned


def _find_heading_for_page(structure: Sequence[Dict[str, Any]], page_num: int) -> str:
    """Find deepest section title covering page_num in a PageIndex tree."""
    best = ""
    best_span = 10**9

    def _walk(nodes: Sequence[Dict[str, Any]], trail: List[str]) -> None:
        nonlocal best, best_span
        for n in nodes or []:
            title = str(n.get("title") or "").strip()
            s_idx = int(n.get("start_index") or 0)
            e_idx = int(n.get("end_index") or s_idx or 0)
            next_trail = [*trail, title] if title else trail
            if s_idx and s_idx <= page_num <= max(s_idx, e_idx):
                span = max(1, e_idx - s_idx + 1)
                if span <= best_span and next_trail:
                    best_span = span
                    best = " > ".join(next_trail[-2:])
            if n.get("nodes"):
                _walk(n["nodes"], next_trail)

    _walk(structure, [])
    return best


# Standalone Document Viewer in New Tab
# ---------------------------------------------------------
@app.get("/api/documents/view")
def view_document_in_tab(name: str = "", doc_id: Optional[str] = None, minio_key: Optional[str] = None):
    """
    Renders or serves any document available in the knowledge base, PageIndex PDF store,
    summaries, raw folders, or MinIO directly in a clean browser tab.
    If PDF, returns inline FileResponse / PDF stream (supporting browser #page=N).
    If Markdown / Text / JSON, renders a modern dark-themed HTML viewer.
    """
    from fastapi.responses import HTMLResponse, FileResponse, Response
    import glob
    import html

    if minio_key:
        try:
            from compilation_bridge import _minio_client
            bucket, key = minio_key.split("/", 1)
            m_client = _minio_client()
            resp = m_client.get_object(bucket, key)
            try:
                pdf_bytes = resp.read()
            finally:
                resp.close()
                resp.release_conn()
            return Response(
                content=pdf_bytes,
                media_type="application/pdf",
                headers={"Content-Disposition": f'inline; filename="{os.path.basename(key)}"'},
            )
        except Exception as m_err:
            raise HTTPException(status_code=404, detail=f"MinIO document '{minio_key}' could not be loaded: {m_err}")

    clean_name = os.path.basename(name.strip())
    wiki_dir = os.path.join(os.path.dirname(__file__), "data", "openkb_wiki")

    assets = _resolve_wiki_document_assets(wiki_dir, ref=clean_name, doc_id=doc_id or "")
    target_file = assets.get("pdf_path")

    if not target_file:
        search_paths = [
            os.path.join(wiki_dir, "raw", clean_name),
            os.path.join(wiki_dir, "wiki", "summaries", clean_name),
            os.path.join(wiki_dir, "wiki", "sources", clean_name),
        ]
        stem = os.path.splitext(clean_name)[0]
        if stem:
            search_paths.extend([
                os.path.join(wiki_dir, "raw", stem + ".pdf"),
                os.path.join(wiki_dir, "raw", stem + ".md"),
                os.path.join(wiki_dir, "wiki", "summaries", stem + ".md"),
                os.path.join(wiki_dir, "wiki", "sources", stem + ".md"),
                os.path.join(wiki_dir, "wiki", "sources", stem + ".json"),
            ])
        for p in search_paths:
            if os.path.exists(p) and os.path.isfile(p):
                target_file = p
                break

    if not target_file:
        target_file = assets.get("text_path")

    if not target_file:
        stem = os.path.splitext(clean_name)[0]
        if stem:
            for folder in ["raw", "wiki/summaries", "wiki/sources"]:
                candidates = glob.glob(os.path.join(wiki_dir, folder, f"*{stem}*"))
                if candidates:
                    target_file = candidates[0]
                    break

    if not target_file or not os.path.exists(target_file):
        raise HTTPException(status_code=404, detail=f"Document '{name or doc_id}' not found in OpenKB repository")

    ext = os.path.splitext(target_file)[1].lower()
    if ext == ".pdf":
        dl_name = f"{assets['doc_name']}.pdf" if assets.get("doc_name") else os.path.basename(target_file)
        return FileResponse(
            target_file,
            media_type="application/pdf",
            headers={"Content-Disposition": f'inline; filename="{dl_name}"'},
        )
        
    with open(target_file, "r", encoding="utf-8", errors="replace") as f:
        raw_content = f.read()
        
    escaped_content = html.escape(raw_content)
    file_title = os.path.basename(target_file)
    file_size_kb = round(os.path.getsize(target_file) / 1024, 1)
    
    html_page = f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8">
  <title>{file_title} &bull; Nifty Financial Rag Document Viewer</title>
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <link rel="icon" type="image/svg+xml" href="data:image/svg+xml,<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 24 24' fill='%23ff6600'><path d='M13 2L3 14h9l-1 8 10-12h-9l1-8z'/></svg>">
  <style>
    * {{ box-sizing: border-box; margin: 0; padding: 0; }}
    body {{
      background: #050508;
      color: #e2e8f0;
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, "Helvetica Neue", sans-serif;
      padding: 0;
      margin: 0;
      line-height: 1.6;
    }}
    .header {{
      position: sticky;
      top: 0;
      background: #08090e;
      border-bottom: 1px solid rgba(255, 102, 0, 0.25);
      padding: 14px 24px;
      display: flex;
      justify-content: space-between;
      align-items: center;
      z-index: 100;
      box-shadow: 0 4px 20px rgba(0, 0, 0, 0.5);
    }}
    .brand {{
      display: flex;
      align-items: center;
      gap: 12px;
    }}
    .badge {{
      background: rgba(255, 102, 0, 0.15);
      border: 1px solid rgba(255, 102, 0, 0.4);
      color: #ff6600;
      font-size: 11px;
      font-weight: 700;
      padding: 4px 10px;
      border-radius: 6px;
      font-family: monospace;
      text-transform: uppercase;
    }}
    .title {{
      font-size: 15px;
      font-weight: 700;
      color: #ffffff;
      font-family: monospace;
    }}
    .meta {{
      font-size: 11px;
      color: #94a3b8;
      margin-top: 2px;
    }}
    .btn {{
      background: #ff6600;
      color: #ffffff;
      border: none;
      padding: 8px 16px;
      border-radius: 8px;
      font-size: 12px;
      font-weight: 600;
      cursor: pointer;
      text-decoration: none;
      transition: background 0.2s;
    }}
    .btn:hover {{
      background: #e65c00;
    }}
    .container {{
      max-width: 1100px;
      margin: 28px auto;
      padding: 0 20px 64px 20px;
    }}
    .doc-box {{
      background: #0c0d14;
      border: 1px solid rgba(255, 255, 255, 0.08);
      border-radius: 14px;
      padding: 28px;
      box-shadow: 0 8px 30px rgba(0, 0, 0, 0.4);
    }}
    pre {{
      white-space: pre-wrap;
      word-wrap: break-word;
      font-family: "JetBrains Mono", Consolas, Menlo, Monaco, monospace;
      font-size: 13px;
      color: #f1f5f9;
      line-height: 1.7;
    }}
  </style>
</head>
<body>
  <div class="header">
    <div class="brand">
      <span class="badge">&bull; Verified Regulatory Document</span>
      <div>
        <div class="title">{file_title}</div>
        <div class="meta">{file_size_kb} KB &bull; Grounded OpenKB Filing Archive</div>
      </div>
    </div>
    <div style="display:flex; gap:10px;">
      <button class="btn" onclick="navigator.clipboard.writeText(document.querySelector('pre').innerText); this.innerText='Copied!'; setTimeout(()=>this.innerText='Copy Content', 2000);">Copy Content</button>
    </div>
  </div>
  <div class="container">
    <div class="doc-box">
      <pre>{escaped_content}</pre>
    </div>
  </div>
</body>
</html>"""
    return HTMLResponse(content=html_page)


# Admin WhatsApp Watchlists & Corporate Calendar Endpoints
# ---------------------------------------------------------
@app.get("/api/documents/extracted-image")
def get_extracted_document_image(doc_id: str, filename: str):
    """Serve an extracted PDF image stored under .openkb/files/default/<doc_id>/images/."""
    from fastapi.responses import FileResponse
    from pathlib import Path

    if not re.fullmatch(r"[A-Za-z0-9_-]+", doc_id or ""):
        raise HTTPException(status_code=400, detail="Invalid doc_id")
    safe_name = Path(filename or "").name
    if safe_name != filename or not re.fullmatch(r"[A-Za-z0-9_.-]+\.(?:png|jpg|jpeg|webp)", safe_name, re.I):
        raise HTTPException(status_code=400, detail="Invalid image filename")

    base_dir = (Path(__file__).resolve().parent / "data" / "openkb_wiki" / ".openkb" / "files" / "default" / doc_id / "images").resolve()
    target = (base_dir / safe_name).resolve()
    try:
        if not target.is_relative_to(base_dir):
            raise HTTPException(status_code=403, detail="Forbidden path")
    except AttributeError:
        if str(target).find(str(base_dir)) != 0:
            raise HTTPException(status_code=403, detail="Forbidden path")

    if not target.exists() or not target.is_file():
        raise HTTPException(status_code=404, detail="Extracted image not found")

    ext = target.suffix.lower()
    media = "image/png" if ext == ".png" else ("image/webp" if ext == ".webp" else "image/jpeg")
    return FileResponse(str(target), media_type=media, headers={"Cache-Control": "public, max-age=3600"})


@app.get("/api/documents/page-image")
def get_document_page_image(
    section: Optional[str] = None,
    file_name: Optional[str] = None,
    doc_id: Optional[str] = None,
    symbol: Optional[str] = None,
    page: int = 1,
    dpi: int = 144,
):
    """
    Render the exact requested PDF page as a cached PNG image (via PyMuPDF) or
    fall back to the primary extracted image for that page if no PDF binary exists.
    """
    from fastapi.responses import FileResponse
    from pathlib import Path
    import hashlib

    wiki_dir = os.path.join(os.path.dirname(__file__), "data", "openkb_wiki")
    ref = section or file_name or ""
    assets = _resolve_wiki_document_assets(wiki_dir, ref=ref, doc_id=doc_id or "", symbol=symbol or "")
    eff_doc_id = assets.get("doc_id") or ""
    pdf_path = assets.get("pdf_path")
    req_page = max(1, int(page or 1))
    eff_dpi = max(72, min(int(dpi or 144), 220))

    if pdf_path and os.path.exists(pdf_path):
        try:
            import pymupdf  # PyMuPDF
        except ImportError:
            import fitz as pymupdf  # type: ignore

        cache_dir = Path(wiki_dir) / ".openkb" / "cache" / "page_renders"
        cache_dir.mkdir(parents=True, exist_ok=True)
        cache_id = eff_doc_id or hashlib.sha1(pdf_path.encode("utf-8")).hexdigest()[:16]
        cache_file = cache_dir / f"{cache_id}_p{req_page}_d{eff_dpi}.png"

        try:
            pdf_mtime = os.path.getmtime(pdf_path)
            if cache_file.exists() and cache_file.stat().st_mtime >= pdf_mtime:
                return FileResponse(str(cache_file), media_type="image/png", headers={"Cache-Control": "public, max-age=3600"})

            with pymupdf.open(pdf_path) as doc:
                if len(doc) == 0:
                    raise HTTPException(status_code=404, detail="PDF has 0 pages")
                clamped_page = max(1, min(req_page, len(doc)))
                if clamped_page != req_page:
                    cache_file = cache_dir / f"{cache_id}_p{clamped_page}_d{eff_dpi}.png"
                    if cache_file.exists() and cache_file.stat().st_mtime >= pdf_mtime:
                        return FileResponse(str(cache_file), media_type="image/png", headers={"Cache-Control": "public, max-age=3600"})
                pix = doc[clamped_page - 1].get_pixmap(dpi=eff_dpi, alpha=False)
                pix.save(str(cache_file))
            return FileResponse(str(cache_file), media_type="image/png", headers={"Cache-Control": "public, max-age=3600"})
        except HTTPException:
            raise
        except Exception as render_err:
            log.warning(f"[page-image] PyMuPDF render failed for {pdf_path} p{req_page}: {render_err}")

    extracted = _list_extracted_images_for_page(wiki_dir, eff_doc_id, req_page, assets.get("pages") or ())
    if extracted:
        img_file = Path(wiki_dir) / ".openkb" / "files" / "default" / eff_doc_id / "images" / extracted[0]["filename"]
        if img_file.exists():
            return FileResponse(str(img_file), media_type="image/png", headers={"Cache-Control": "public, max-age=3600"})

    raise HTTPException(status_code=404, detail=f"No PDF or rendered page image found for '{ref or eff_doc_id}' page {req_page}")


# Side-Drawer Full Document Content Endpoint
# ---------------------------------------------------------
@app.get("/api/documents/content")
def get_document_content(
    section: Optional[str] = None,
    file_name: Optional[str] = None,
    doc_id: Optional[str] = None,
    page: Optional[int] = None,
    heading: Optional[str] = None,
    symbol: Optional[str] = None,
):
    """
    Fetch exact verbatim page and document content + PDF & page-image URLs for side drawer inspection.
    """
    from urllib.parse import quote

    wiki_dir = os.path.join(os.path.dirname(__file__), "data", "openkb_wiki")
    ref = section or file_name or ""
    clean_ref = os.path.splitext(os.path.basename(ref))[0]

    assets = _resolve_wiki_document_assets(wiki_dir, ref=ref, doc_id=doc_id or "", symbol=symbol or "")
    eff_doc_id = assets.get("doc_id") or ""
    doc_name = assets.get("doc_name") or clean_ref or "Regulatory Filing"
    pdf_path = assets.get("pdf_path")
    pages_list: List[Dict[str, Any]] = assets.get("pages") or []
    structure = assets.get("structure") or []
    text_path = assets.get("text_path")

    req_page = max(1, int(page or 1))
    total_pages = len(pages_list) if pages_list else 0
    if pdf_path and os.path.exists(pdf_path):
        try:
            import pymupdf
            with pymupdf.open(pdf_path) as pdf_doc:
                total_pages = max(total_pages, len(pdf_doc))
        except Exception:
            pass
    if total_pages > 0:
        req_page = min(req_page, total_pages)
    else:
        total_pages = req_page

    extracted_images = _list_extracted_images_for_page(wiki_dir, eff_doc_id, req_page, pages_list)
    has_pdf = bool(pdf_path and os.path.exists(pdf_path))
    has_visual = has_pdf or bool(extracted_images)

    display_file_name = f"{doc_name}.pdf" if (has_pdf or doc_name) else (os.path.basename(text_path) if text_path else (ref or "Regulatory Document.pdf"))
    pdf_url = None
    if has_pdf or text_path:
        view_name = display_file_name if has_pdf else os.path.basename(text_path)
        pdf_url = f"/api/documents/view?name={quote(view_name)}" + (f"&doc_id={quote(eff_doc_id)}" if eff_doc_id else "")

    page_image_url = None
    if has_visual:
        img_qs = f"section={quote(doc_name)}&page={req_page}"
        if eff_doc_id:
            img_qs += f"&doc_id={quote(eff_doc_id)}"
        page_image_url = f"/api/documents/page-image?{img_qs}"

    page_text = ""
    total_chars = 0
    if pages_list:
        for idx, p in enumerate(pages_list, 1):
            total_chars += len(str(p.get("content") or ""))
            if int(p.get("page") or idx) == req_page:
                page_text = _clean_page_markdown_text(str(p.get("content") or ""))

    actual_heading = heading or _find_heading_for_page(structure, req_page) or doc_name

    if not page_text and text_path and os.path.exists(text_path):
        try:
            with open(text_path, "r", encoding="utf-8", errors="replace") as rf:
                raw_txt = rf.read()
            total_chars = max(total_chars, len(raw_txt))
            if text_path.lower().endswith(".md"):
                page_text = _clean_page_markdown_text(raw_txt)
                if heading and heading.lower() in page_text.lower():
                    head_idx = page_text.lower().find(heading.lower())
                    if head_idx != -1:
                        page_text = page_text[head_idx:head_idx + 6000]
        except Exception as e:
            page_text = f"Error reading document: {e}"

    if not page_text and not has_pdf and not pages_list and not text_path:
        return {
            "found": False,
            "doc_id": eff_doc_id,
            "file_name": ref or "Regulatory Document.pdf",
            "title": clean_ref or "Regulatory Filing",
            "page": req_page,
            "total_pages": total_pages,
            "heading": heading or "General Disclosure",
            "has_pdf": False,
            "pdf_url": None,
            "page_image_url": None,
            "extracted_images": [],
            "content": f"Verbatim regulatory filing extract for {clean_ref or symbol or 'Company'}. Grounded against official BSE/NSE corporate disclosures in the Nifty Financial Rag PageIndex archive.",
            "source_type": "Regulatory Archive",
        }

    if len(page_text) > 8000:
        page_text = page_text[:8000] + "\n\n... [Continued in complete regulatory archive] ..."
    elif not page_text and has_pdf:
        page_text = f"[Visual slide / scanned figure on Page {req_page} of {total_pages} — see rendered PDF page image above.]"

    return {
        "found": True,
        "doc_id": eff_doc_id,
        "file_name": display_file_name,
        "title": doc_name,
        "page": req_page,
        "total_pages": total_pages,
        "heading": actual_heading,
        "has_pdf": has_pdf,
        "pdf_url": pdf_url,
        "page_image_url": page_image_url,
        "extracted_images": extracted_images,
        "content": page_text,
        "total_chars": total_chars or len(page_text),
        "source_type": "Official BSE/NSE Regulatory Filing",
    }


@app.get("/api/admin/whatsapp/watchlists")
async def get_admin_watchlists():
    """List all WhatsApp users, their tracked symbols, and corporate calendar events."""
    from whatsapp.watchlist import get_watchlist_manager
    wm = get_watchlist_manager()
    watchlists = wm.list_all_watchlists()
    calendar = wm.load_calendar_events()
    return {
        "watchlists": watchlists,
        "web_watchlists": get_all_web_watchlists(),
        "total_users": len(watchlists),
        "calendar": calendar
    }

@app.get("/api/admin/corporate-calendar")
async def get_corporate_calendar():
    from whatsapp.watchlist import get_watchlist_manager
    wm = get_watchlist_manager()
    return {"events": wm.load_calendar_events()}

@app.post("/api/admin/corporate-calendar")
async def save_corporate_event(event: dict):
    from whatsapp.watchlist import get_watchlist_manager
    wm = get_watchlist_manager()
    wm.save_calendar_event(event)
    return {"status": "success", "event": event}

@app.post("/api/admin/whatsapp/broadcast-alert")
async def broadcast_concall_alert(payload: dict):
    """
    Broadcasts a management concall conducted/scheduled alert to all
    WhatsApp users tracking that stock.
    """
    from whatsapp.watchlist import get_watchlist_manager
    from whatsapp.meta_api import MetaWhatsAppClient
    
    symbol = payload.get("symbol", "").upper()
    event_title = payload.get("title", f"{symbol} Management Concall")
    details = payload.get("details", "")
    
    wm = get_watchlist_manager()
    watchlists = wm.list_all_watchlists()
    
    alert_msg = (
        f"🔔 *CORPORATE CONCALL ALERT: {symbol}*\n\n"
        f"📢 *{event_title}*\n"
        f"{details}\n\n"
        f"💡 _Reply to ask: 'Summarize {symbol}\'s latest concall commentary'_"
    )
    
    client = MetaWhatsAppClient()
    notified_users = []
    
    for u in watchlists:
        phone = u.get("phone")
        symbols = u.get("symbols", [])
        if symbol in symbols and phone:
            await client.send_text_message(phone, alert_msg)
            notified_users.append(phone)
            
    return {
        "status": "success",
        "symbol": symbol,
        "notified_count": len(notified_users),
        "notified_users": notified_users
    }


# -----------------------------------------------------------------------------
# Unified BSE & NSE Regulatory Alerts API Endpoints
# -----------------------------------------------------------------------------
class AlertBroadcastRequest(BaseModel):
    alert: Dict[str, Any]
    target_symbol: Optional[str] = None


@app.get("/api/alerts/live")
async def api_get_live_alerts(
    exchange: str = Query("ALL", pattern="^(ALL|NSE|BSE)$"),
    category: Optional[str] = None,
    symbol: Optional[str] = None,
    limit: int = Query(50, ge=1, le=200),
    force_refresh: bool = False
):
    """
    Returns real-time deduplicated regulatory alerts aggregated across
    all official NSE and BSE feeds.
    """
    from alerts.unified_alerts import get_unified_alerts_manager
    mgr = get_unified_alerts_manager()
    loop = asyncio.get_running_loop()
    alerts = await loop.run_in_executor(
        None,
        lambda: mgr.get_live_alerts(
            exchange=exchange,
            category=category,
            symbol=symbol,
            limit=limit,
            force_refresh=force_refresh,
        ),
    )
    return {
        "status": "ok",
        "alerts": alerts,
        "total": len(alerts),
        "exchange": exchange,
        "category": category,
        "symbol": symbol,
        "timestamp": time.time()
    }


@app.get("/api/alerts/watchlist")
async def api_get_watchlist_alerts(
    authorization: Optional[str] = Header(None),
    limit: int = Query(30, ge=1, le=100),
    force_refresh: bool = False,
):
    """
    Returns real-time NSE & BSE regulatory alerts tailored to the authenticated
    user's tracked equities.
    """
    from alerts.unified_alerts import get_unified_alerts_manager
    user = _get_user_from_header(authorization)
    username = user["username"] if user else "user"
    tracked_symbols = get_user_watchlist_symbols(username)
    mgr = get_unified_alerts_manager()
    loop = asyncio.get_running_loop()
    alerts = await loop.run_in_executor(
        None,
        lambda: mgr.get_alerts_for_user(
            username,
            limit=limit,
            force_refresh=force_refresh,
        ),
    )
    return {
        "status": "ok",
        "username": username,
        "symbols": tracked_symbols,
        "alerts": alerts,
        "total": len(alerts),
    }


@app.post("/api/alerts/broadcast")
async def api_broadcast_regulatory_alert(req: AlertBroadcastRequest):
    """
    Broadcasts an incoming regulatory disclosure directly to WhatsApp users
    tracking that stock.
    """
    from alerts.unified_alerts import get_unified_alerts_manager
    from whatsapp.watchlist import get_watchlist_manager
    from whatsapp.meta_api import MetaWhatsAppClient

    mgr = get_unified_alerts_manager()
    alert = req.alert
    symbol = (req.target_symbol or alert.get("symbol", "")).upper().strip()

    if not symbol or symbol in ("GENERAL", "UNKNOWN"):
        raise HTTPException(status_code=400, detail="Valid stock symbol is required to broadcast alert")

    wm = get_watchlist_manager()
    watchlists = wm.list_all_watchlists()
    msg = mgr.format_whatsapp_notification(alert)

    client = MetaWhatsAppClient()
    notified_users = []

    for u in watchlists:
        phone = u.get("phone")
        symbols = u.get("symbols", [])
        if symbol in symbols and phone:
            await client.send_text_message(phone, msg)
            notified_users.append(phone)

    return {
        "status": "success",
        "symbol": symbol,
        "notified_count": len(notified_users),
        "notified_users": notified_users,
        "message_preview": msg
    }


@app.post("/api/alerts/sync-calendar")
async def api_sync_alert_to_calendar(payload: Dict[str, Any]):
    """
    Auto-syncs an announcement or earnings filing into the Corporate Calendar.
    """
    from alerts.unified_alerts import get_unified_alerts_manager
    mgr = get_unified_alerts_manager()
    alert = payload.get("alert", payload)
    synced = mgr.sync_to_corporate_calendar(alert)
    return {"status": "ok", "synced": synced}


from fastapi import UploadFile, File, Form

@app.post("/api/admin/upload/start")
async def start_upload_document(
    file: UploadFile = File(...),
    symbol: str = Form(""),
    doc_type: str = Form("annual_report"),
    ingest_engine: str = Form("auto"),
):
    """Start uploaded document ingestion in background and return trackable job_id."""
    filename = file.filename or "uploaded_document.pdf"
    content_bytes = await file.read()
    if not content_bytes:
        raise HTTPException(status_code=400, detail=f"Uploaded file '{filename}' is empty (0 bytes).")

    engine = ingest_engine or "auto"
    job = _create_ingest_job(filename, symbol or "GENERAL", doc_type or "annual_report", engine)
    loop = asyncio.get_running_loop()
    loop.run_in_executor(
        None,
        _execute_ingest_job,
        job["job_id"],
        filename,
        symbol or "GENERAL",
        doc_type or "annual_report",
        content_bytes,
        None,
        engine,
    )
    return job


@app.post("/api/admin/upload")
async def upload_document(
    file: UploadFile = File(...),
    symbol: str = Form(""),
    doc_type: str = Form("annual_report"),
    ingest_engine: str = Form("auto"),
):
    """
    Ingest a new document (PDF or Markdown) via PageIndex,
    parse pages, and automatically reindex.
    """
    filename = file.filename or "uploaded_document.pdf"
    content_bytes = await file.read()
    if not content_bytes:
        raise HTTPException(status_code=400, detail=f"Uploaded file '{filename}' is empty (0 bytes).")

    engine = ingest_engine or "auto"
    job = _create_ingest_job(filename, symbol or "GENERAL", doc_type or "annual_report", engine)
    loop = asyncio.get_running_loop()
    result = await loop.run_in_executor(
        None,
        _execute_ingest_job,
        job["job_id"],
        filename,
        symbol or "GENERAL",
        doc_type or "annual_report",
        content_bytes,
        None,
        engine,
    )
    if result["status"] == "failed":
        raise HTTPException(status_code=400, detail=result.get("error") or "Upload ingestion failed")

    return {
        "status": "success",
        "job_id": result["job_id"],
        "file_name": result["file_name"],
        "message": f"Successfully ingested and indexed {filename} for {symbol or 'General'}",
        "ingest_engine": result.get("ingest_engine", engine),
        "ingest_model": result.get("ingest_model", ""),
        "pages_processed": result["pages_processed"],
        "total_pages": result["total_pages"],
        "chars_indexed": result["chars_indexed"],
    }

@app.post("/api/admin/reindex")
async def trigger_reindex():
    """Backfill and verify PageIndex trees (vectorless, no embeddings)."""
    try:
        from rag.pageindex_tree import PageIndexTreeReasoner, backfill_missing_pageindex_trees
        wiki_root = os.path.join(os.path.dirname(__file__), "data", "openkb_wiki")
        loop = asyncio.get_running_loop()
        created = await loop.run_in_executor(None, lambda: backfill_missing_pageindex_trees(wiki_root))
        docs = await loop.run_in_executor(
            None, lambda: PageIndexTreeReasoner(wiki_dir=wiki_root)._load_matching_docs(None)
        )
        return {
            "status": "success",
            "message": f"PageIndex tree sync complete (backfilled={created}, total_trees={len(docs)}).",
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Reindex failed: {e}")

# ---------------------------------------------------------
# Admin WhatsApp Quota & Telemetry Endpoints
# ---------------------------------------------------------
@app.get("/api/admin/whatsapp/users")
async def list_whatsapp_users():
    """List all WhatsApp users and their daily token quota usage."""
    cm = get_credit_manager()
    users = cm.list_users()
    return {"users": users, "total_users": len(users)}

@app.post("/api/admin/whatsapp/limit")
async def update_whatsapp_limit(req: WhatsAppLimitRequest):
    """Adjust daily token limit or whitelist status for a phone number."""
    cm = get_credit_manager()
    cm.set_user_limit(phone=req.phone, limit=req.limit, whitelist=req.whitelist)
    return {"status": "success", "phone": req.phone, "new_limit": req.limit, "is_whitelisted": req.whitelist}

@app.get("/api/admin/stats")
async def admin_stats():
    """Comprehensive system telemetry for the Admin Dashboard."""
    import glob
    wiki_path = os.path.join(os.path.dirname(__file__), "data", "openkb_wiki", "wiki", "summaries")
    doc_count = len(glob.glob(os.path.join(wiki_path, "*.md"))) if os.path.exists(wiki_path) else 0
    
    cm = get_credit_manager()
    wa_users = cm.list_users()
    total_tokens_today = sum(u.get("tokens_used_today", 0) for u in wa_users)
    
    from pathlib import Path
    from rag.pageindex_pipeline import _build_subprocess_env
    wiki_root_path = Path(os.path.join(os.path.dirname(__file__), "data", "openkb_wiki"))
    ingest_env = _build_subprocess_env(wiki_root_path, "deepseek/deepseek-flash")

    return {
        "documents_indexed": doc_count,
        "whatsapp_users": len(wa_users),
        "whatsapp_tokens_used_today": total_tokens_today,
        "healthy_providers": len(HEALTHY_PROVIDERS),
        "providers_list": [p.get("id") for p in HEALTHY_PROVIDERS],
        "pageindex_api_configured": bool(ingest_env.get("PAGEINDEX_API_KEY", "").strip()),
        "deepseek_api_configured": bool(ingest_env.get("DEEPSEEK_API_KEY", "").strip()),
        "primary_provider": os.getenv("PRIMARY_LLM_PROVIDER", "deepseek"),
        "server_uptime": "online",
        "system_mode": "React + Vite RBAC Enabled"
    }


class ProviderUpdateEntry(BaseModel):
    api_key: Optional[str] = None
    model: Optional[str] = None
    base_url: Optional[str] = None
    clear: bool = False


class ProviderConfigUpdateRequest(BaseModel):
    primary_provider: Optional[str] = None
    providers: Dict[str, ProviderUpdateEntry] = {}


class ProviderTestRequest(BaseModel):
    provider_id: str


@app.get("/api/admin/providers/config")
async def get_admin_providers_config():
    """Return masked runtime LLM provider keys, active models, and primary selection."""
    from config.provider_settings import get_masked_provider_config

    healthy_ids = {p.get("id") for p in HEALTHY_PROVIDERS if p.get("id")}
    return get_masked_provider_config(healthy_ids=healthy_ids)


@app.post("/api/admin/providers/config")
async def update_admin_providers_config(req: ProviderConfigUpdateRequest):
    """Save admin provider keys/models/primary selection and revalidate live without restart."""
    from config.provider_settings import get_masked_provider_config, save_provider_settings

    raw_providers = {pid: entry.model_dump() for pid, entry in (req.providers or {}).items()}
    save_provider_settings(
        primary_provider=req.primary_provider,
        providers=raw_providers,
    )
    healthy = await _validate_all_providers_async()
    healthy_ids = {p.get("id") for p in healthy if p.get("id")}
    cfg = get_masked_provider_config(healthy_ids=healthy_ids)
    cfg["healthy_providers"] = len(healthy)
    return cfg


@app.post("/api/admin/providers/test")
async def test_admin_provider(req: ProviderTestRequest):
    """Validate a single provider's configured key & model live."""
    from config.provider_settings import apply_provider_settings_to_env
    from rag.rag_engine import build_provider_catalogue, validate_provider

    apply_provider_settings_to_env()
    cat = build_provider_catalogue()
    target = req.provider_id.strip().lower()
    matches = [e for e in cat if e.provider == target or e.id == target]
    if not matches:
        raise HTTPException(status_code=400, detail=f"Provider '{req.provider_id}' is not configured yet.")

    loop = asyncio.get_running_loop()
    ok, err = await loop.run_in_executor(None, validate_provider, matches[0])
    return {
        "provider_id": req.provider_id,
        "entry_id": matches[0].id,
        "label": matches[0].label,
        "ok": ok,
        "error": err,
    }

# ---------------------------------------------------------
# Static Frontend Serving (React Vite SPA Mount)
# ---------------------------------------------------------
project_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
frontend_app_dist = os.path.join(project_root, "frontend-app", "dist")
if os.path.exists(frontend_app_dist):
    app.mount("/", StaticFiles(directory=frontend_app_dist, html=True), name="frontend-app")
    log.info(f"[server] Serving modern React frontend from {frontend_app_dist}")


if __name__ == "__main__":
    port = int(os.getenv("FINRAG_PORT", "5000"))
    log.info(f"[server] Starting FinRAG server on port {port}")
    try:
        uvicorn.run(
            "server:app",
            host    = "0.0.0.0",
            port    = port,
            workers = 1,        # single worker: models are process-level singletons
            reload  = False,    # never reload in production — would kill warm models
            log_level = "warning",
        )
    except (KeyboardInterrupt, SystemExit):
        # Normal Ctrl+C shutdown — uvicorn on Windows re-raises these during
        # signal cleanup, producing a noisy but harmless traceback.  Catching
        # them here keeps the terminal output clean.
        pass
