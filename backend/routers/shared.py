"""Shared state, paths, logging, and background provider validation for routers."""

from __future__ import annotations

import asyncio
import logging
import os
import sys
import time
from pathlib import Path
from typing import List

try:
    from config.settings import LOG_DIR
    from utils.logger import get_logger

    log = get_logger("server", LOG_DIR)
except Exception:
    log = logging.getLogger("server")

# Populated by validate_all_providers_async() at startup and refreshed every 5 min.
# Mutated in-place so all router modules importing it always observe current state.
HEALTHY_PROVIDERS: List[dict] = []
LAST_VALIDATION_TS: float = 0.0
REVALIDATION_INTERVAL: int = 300


def get_backend_dir() -> Path:
    """Resolve backend directory, respecting test patches to `server.__file__`."""
    server_mod = sys.modules.get("server")
    server_file = getattr(server_mod, "__file__", None) if server_mod is not None else None
    if server_file:
        return Path(server_file).resolve().parent
    return Path(__file__).resolve().parent.parent


def get_wiki_dir() -> str:
    return os.path.join(str(get_backend_dir()), "data", "openkb_wiki")


async def validate_all_providers_async() -> List[dict]:
    """
    Run provider validation in a thread (blocking I/O) without blocking the
    event loop. Updates HEALTHY_PROVIDERS in-place.
    """
    global LAST_VALIDATION_TS
    try:
        from rag.rag_engine import build_provider_catalogue, validate_all_providers

        loop = asyncio.get_running_loop()
        catalogue = await loop.run_in_executor(None, build_provider_catalogue)
        healthy = await loop.run_in_executor(None, validate_all_providers, catalogue)
        HEALTHY_PROVIDERS[:] = [
            {"id": e.id, "label": e.label, "note": e.context_note}
            for e in healthy
        ]
        LAST_VALIDATION_TS = time.time()
        log.info(
            f"[server] Provider validation complete: "
            f"{len(HEALTHY_PROVIDERS)} healthy providers cached"
        )
    except Exception as exc:
        log.warning(f"[server] Provider validation failed: {exc}")
    return HEALTHY_PROVIDERS


async def revalidation_loop() -> None:
    """Background task: re-validate providers every REVALIDATION_INTERVAL seconds."""
    while True:
        await asyncio.sleep(REVALIDATION_INTERVAL)
        log.info("[server] Background revalidation starting...")
        await validate_all_providers_async()
