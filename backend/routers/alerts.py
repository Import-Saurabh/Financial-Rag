"""Unified BSE & NSE regulatory alerts endpoints."""

from __future__ import annotations

import asyncio
import time
from typing import Any, Dict, Optional

from fastapi import APIRouter, Depends, Header, HTTPException, Query
from pydantic import BaseModel

from user_data import get_user_watchlist_symbols

from .auth import get_user_from_header, require_admin

router = APIRouter()


class AlertBroadcastRequest(BaseModel):
    alert: Dict[str, Any]
    target_symbol: Optional[str] = None


@router.get("/api/alerts/live")
async def api_get_live_alerts(
    exchange: str = Query("ALL", pattern="^(ALL|NSE|BSE)$"),
    category: Optional[str] = None,
    symbol: Optional[str] = None,
    limit: int = Query(50, ge=1, le=200),
    force_refresh: bool = False,
):
    """Return real-time deduplicated regulatory alerts across NSE and BSE feeds."""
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
        "timestamp": time.time(),
    }


@router.get("/api/alerts/watchlist")
async def api_get_watchlist_alerts(
    authorization: Optional[str] = Header(None),
    limit: int = Query(30, ge=1, le=100),
    force_refresh: bool = False,
):
    """Return real-time NSE & BSE alerts tailored to the user's tracked equities."""
    from alerts.unified_alerts import get_unified_alerts_manager

    user = get_user_from_header(authorization)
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


@router.post("/api/alerts/broadcast", dependencies=[Depends(require_admin)])
async def api_broadcast_regulatory_alert(req: AlertBroadcastRequest):
    """Broadcast an incoming regulatory disclosure to WhatsApp users tracking that stock."""
    from alerts.unified_alerts import get_unified_alerts_manager
    from whatsapp.meta_api import MetaWhatsAppClient
    from whatsapp.watchlist import get_watchlist_manager

    mgr = get_unified_alerts_manager()
    alert = req.alert
    symbol = (req.target_symbol or alert.get("symbol", "")).upper().strip()

    if not symbol or symbol in ("GENERAL", "UNKNOWN"):
        raise HTTPException(
            status_code=400, detail="Valid stock symbol is required to broadcast alert"
        )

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
        "message_preview": msg,
    }


@router.post("/api/alerts/sync-calendar", dependencies=[Depends(require_admin)])
async def api_sync_alert_to_calendar(payload: Dict[str, Any]):
    """Auto-sync an announcement or earnings filing into the Corporate Calendar."""
    from alerts.unified_alerts import get_unified_alerts_manager

    mgr = get_unified_alerts_manager()
    alert = payload.get("alert", payload)
    synced = mgr.sync_to_corporate_calendar(alert)
    return {"status": "ok", "synced": synced}
