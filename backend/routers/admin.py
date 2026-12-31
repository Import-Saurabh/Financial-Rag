"""Admin WhatsApp quotas, corporate calendar, telemetry, and provider config endpoints."""

from __future__ import annotations

import asyncio
import glob
import os
from pathlib import Path
from typing import Dict, Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from user_data import get_all_web_watchlists
from whatsapp.credits import get_credit_manager

from .auth import require_admin
from .shared import (
    HEALTHY_PROVIDERS,
    get_backend_dir,
    validate_all_providers_async,
)

router = APIRouter(dependencies=[Depends(require_admin)])


class WhatsAppLimitRequest(BaseModel):
    phone: str
    limit: int
    whitelist: bool = False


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


@router.get("/api/admin/whatsapp/watchlists")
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
        "calendar": calendar,
    }


@router.get("/api/admin/corporate-calendar")
async def get_corporate_calendar():
    from whatsapp.watchlist import get_watchlist_manager

    wm = get_watchlist_manager()
    return {"events": wm.load_calendar_events()}


@router.post("/api/admin/corporate-calendar")
async def save_corporate_event(event: dict):
    from whatsapp.watchlist import get_watchlist_manager

    wm = get_watchlist_manager()
    wm.save_calendar_event(event)
    return {"status": "success", "event": event}


@router.post("/api/admin/whatsapp/broadcast-alert")
async def broadcast_concall_alert(payload: dict):
    """Broadcast a management concall alert to WhatsApp users tracking that stock."""
    from whatsapp.meta_api import MetaWhatsAppClient
    from whatsapp.watchlist import get_watchlist_manager

    symbol = payload.get("symbol", "").upper()
    event_title = payload.get("title", f"{symbol} Management Concall")
    details = payload.get("details", "")

    wm = get_watchlist_manager()
    watchlists = wm.list_all_watchlists()

    alert_msg = (
        f"🔔 *CORPORATE CONCALL ALERT: {symbol}*\n\n"
        f"📢 *{event_title}*\n"
        f"{details}\n\n"
        f"💡 _Reply to ask: 'Summarize {symbol}'s latest concall commentary'_"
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
        "notified_users": notified_users,
    }


@router.get("/api/admin/whatsapp/users")
async def list_whatsapp_users():
    """List all WhatsApp users and their daily token quota usage."""
    cm = get_credit_manager()
    users = cm.list_users()
    return {"users": users, "total_users": len(users)}


@router.post("/api/admin/whatsapp/limit")
async def update_whatsapp_limit(req: WhatsAppLimitRequest):
    """Adjust daily token limit or whitelist status for a phone number."""
    cm = get_credit_manager()
    cm.set_user_limit(phone=req.phone, limit=req.limit, whitelist=req.whitelist)
    return {
        "status": "success",
        "phone": req.phone,
        "new_limit": req.limit,
        "is_whitelisted": req.whitelist,
    }


@router.get("/api/admin/stats")
async def admin_stats():
    """Comprehensive system telemetry for the Admin Dashboard."""
    backend_dir = str(get_backend_dir())
    wiki_path = os.path.join(backend_dir, "data", "openkb_wiki", "wiki", "summaries")
    doc_count = len(glob.glob(os.path.join(wiki_path, "*.md"))) if os.path.exists(wiki_path) else 0

    cm = get_credit_manager()
    wa_users = cm.list_users()
    total_tokens_today = sum(u.get("tokens_used_today", 0) for u in wa_users)

    from rag.pageindex_pipeline import _build_subprocess_env

    wiki_root_path = Path(os.path.join(backend_dir, "data", "openkb_wiki"))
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
        "system_mode": "React + Vite RBAC Enabled",
    }


@router.get("/api/admin/providers/config")
async def get_admin_providers_config():
    """Return masked runtime LLM provider keys, active models, and primary selection."""
    from config.provider_settings import get_masked_provider_config

    healthy_ids = {p.get("id") for p in HEALTHY_PROVIDERS if p.get("id")}
    return get_masked_provider_config(healthy_ids=healthy_ids)


@router.post("/api/admin/providers/config")
async def update_admin_providers_config(req: ProviderConfigUpdateRequest):
    """Save admin provider keys/models/primary selection and revalidate live without restart."""
    from config.provider_settings import get_masked_provider_config, save_provider_settings

    raw_providers = {pid: entry.model_dump() for pid, entry in (req.providers or {}).items()}
    save_provider_settings(
        primary_provider=req.primary_provider,
        providers=raw_providers,
    )
    healthy = await validate_all_providers_async()
    healthy_ids = {p.get("id") for p in healthy if p.get("id")}
    cfg = get_masked_provider_config(healthy_ids=healthy_ids)
    cfg["healthy_providers"] = len(healthy)
    return cfg


@router.post("/api/admin/providers/test")
async def test_admin_provider(req: ProviderTestRequest):
    """Validate a single provider's configured key & model live."""
    from config.provider_settings import apply_provider_settings_to_env
    from rag.rag_engine import build_provider_catalogue, validate_provider

    apply_provider_settings_to_env()
    cat = build_provider_catalogue()
    target = req.provider_id.strip().lower()
    matches = [e for e in cat if e.provider == target or e.id == target]
    if not matches:
        raise HTTPException(
            status_code=400, detail=f"Provider '{req.provider_id}' is not configured yet."
        )

    loop = asyncio.get_running_loop()
    ok, err = await loop.run_in_executor(None, validate_provider, matches[0])
    return {
        "provider_id": req.provider_id,
        "entry_id": matches[0].id,
        "label": matches[0].label,
        "ok": ok,
        "error": err,
    }
