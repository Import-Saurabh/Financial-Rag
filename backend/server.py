"""FinRAG FastAPI application entrypoint and router composition root."""

from __future__ import annotations

import asyncio
import os
import sys
import time
from contextlib import asynccontextmanager
from typing import Optional

import uvicorn
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles

# Ensure backend and project root are importable when launched directly.
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from routers.admin import router as admin_router
from routers.alerts import router as alerts_router
from routers.auth import router as auth_router
from routers.documents import list_documents as list_documents  # re-exported for test patches
from routers.documents import router as documents_router
from routers.query import router as query_router
from routers.shared import log, revalidation_loop, validate_all_providers_async
from routers.user import router as user_router

_revalidation_task: Optional[asyncio.Task] = None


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

    try:
        from rag.pageindex_tree import PageIndexTreeReasoner, backfill_missing_pageindex_trees

        loop = asyncio.get_event_loop()
        await loop.run_in_executor(None, lambda: backfill_missing_pageindex_trees("data/openkb_wiki"))
        await loop.run_in_executor(None, lambda: PageIndexTreeReasoner("data/openkb_wiki"))
        log.info("[server] PageIndex Tree Reasoner pre-warmed OK (vectorless)")
    except Exception as e:
        log.warning(f"[server] PageIndex pre-warm failed: {e}")

    try:
        from agent.graph import get_agent_graph

        loop = asyncio.get_event_loop()
        await loop.run_in_executor(None, get_agent_graph)
        log.info("[server] LangGraph ReAct agent pre-warmed OK")
    except Exception as e:
        log.warning(f"[server] ReAct agent pre-warm skipped/failed: {e}")

    try:
        from rag.fast_pipeline import get_fast_rag_pipeline

        get_fast_rag_pipeline()
        log.info("[server] FastRAGPipeline (Parallel Scatter-Gather) pre-warmed OK")
    except Exception as e:
        log.warning(f"[server] FastRAGPipeline pre-warm failed: {e}")

    log.info(f"[server] All models warm in {time.perf_counter() - t0:.1f}s — ready for queries")

    log.info("[server] Validating LLM providers (non-blocking)...")
    asyncio.create_task(validate_all_providers_async())

    async def _prewarm_alerts_async():
        try:
            from alerts.unified_alerts import get_unified_alerts_manager

            loop = asyncio.get_running_loop()
            await loop.run_in_executor(
                None, lambda: get_unified_alerts_manager().get_live_alerts(limit=50)
            )
            log.info("[server] Exchange alerts (NSE + BSE) pre-warmed OK")
        except Exception as exc:
            log.debug(f"[server] Alert pre-warm skipped: {exc}")

    asyncio.create_task(_prewarm_alerts_async())

    _revalidation_task = asyncio.create_task(revalidation_loop())
    log.info("[server] Background provider revalidation task started (every 5 min)")

    yield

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
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Mount WhatsApp Cloud API webhook router
try:
    from whatsapp.webhook import router as whatsapp_router

    app.include_router(whatsapp_router)
    log.info("[server] WhatsApp webhook router mounted at /webhook/whatsapp")
except Exception as _wa_err:
    log.warning(f"[server] WhatsApp router could not be mounted: {_wa_err}")

# Mount domain routers
app.include_router(query_router)
app.include_router(auth_router)
app.include_router(user_router)
app.include_router(documents_router)
app.include_router(alerts_router)
app.include_router(admin_router)

# Mount built React Vite SPA when present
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
            host="0.0.0.0",
            port=port,
            workers=1,
            reload=False,
            log_level="warning",
        )
    except (KeyboardInterrupt, SystemExit):
        pass
