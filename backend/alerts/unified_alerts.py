"""
backend/alerts/unified_alerts.py — Unified NSE & BSE Regulatory Alerts Aggregator.
Merges live disclosure feeds from both exchanges, fetches company-specific filings
for tracked watchlists, performs cross-exchange deduplication, and formats
WhatsApp & Web intelligence notifications.
"""

from __future__ import annotations

import concurrent.futures
import json
import logging
import re
from pathlib import Path
from typing import Any, Dict, List, Optional

from .bse_alerts import get_bse_collector
from .nse_alerts import get_nse_collector

log = logging.getLogger(__name__)

DATA_DIR = Path(__file__).resolve().parent.parent / "data"
CALENDAR_FILE = DATA_DIR / "corporate_calendar.json"


def _clean_str(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "")).strip()


def merge_and_deduplicate(
    nse_alerts: List[Dict[str, Any]],
    bse_alerts: List[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """
    Merge alerts from NSE and BSE.
    If the same company files the same announcement on both exchanges within a 1-hour
    window, merge them into a single dual-exchange alert.
    """
    combined = list(nse_alerts) + list(bse_alerts)
    combined.sort(key=lambda x: x.get("timestamp", 0), reverse=True)

    merged: List[Dict[str, Any]] = []
    seen_fingerprints: Dict[str, Dict[str, Any]] = {}

    for alert in combined:
        sym = alert.get("symbol", "GENERAL").upper()
        ts = alert.get("timestamp", 0)
        hour_bucket = ts // 3600
        desc_snippet = _clean_str(alert.get("description", ""))[:30].lower()
        title_snippet = _clean_str(alert.get("title", ""))[:30].lower()

        fp = f"{sym}:{alert.get('category_key')}:{hour_bucket}:{desc_snippet or title_snippet}"

        if fp in seen_fingerprints and sym != "GENERAL":
            existing = seen_fingerprints[fp]
            if alert["exchange"] not in existing["exchanges"]:
                existing["exchanges"].append(alert["exchange"])

            if not existing.get("secondary_link") and alert.get("link") != existing.get("link"):
                existing["secondary_link"] = alert.get("link")
                existing["secondary_exchange"] = alert["exchange"]
            if not existing.get("attachment_url") and alert.get("attachment_url"):
                existing["attachment_url"] = alert["attachment_url"]
        else:
            alert_copy = dict(alert)
            alert_copy["exchanges"] = [alert["exchange"]]
            seen_fingerprints[fp] = alert_copy
            merged.append(alert_copy)

    merged.sort(key=lambda x: x.get("timestamp", 0), reverse=True)
    return merged


class UnifiedAlertsManager:
    """Manages multi-exchange alert polling, symbol lookups, filtering, and distribution."""

    def __init__(self) -> None:
        self.nse_collector = get_nse_collector()
        self.bse_collector = get_bse_collector()

    def get_live_alerts(
        self,
        exchange: str = "ALL",  # "ALL", "NSE", "BSE"
        category: Optional[str] = None,
        symbol: Optional[str] = None,
        limit: int = 50,
        force_refresh: bool = False,
    ) -> List[Dict[str, Any]]:
        """Fetch and return unified live alerts filtered by exchange, category, or symbol."""
        nse_items: List[Dict[str, Any]] = []
        bse_items: List[Dict[str, Any]] = []

        if symbol:
            sym_clean = symbol.upper().strip()
            sym_alerts = self.get_symbol_alerts(
                [sym_clean],
                exchange=exchange,
                limit_per_symbol=max(limit, 15),
                limit=limit,
                force_refresh=force_refresh,
            )
            if category:
                sym_alerts = [a for a in sym_alerts if a.get("category_key") == category]
            return sym_alerts[:limit]

        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
            fut_nse = None
            fut_bse = None
            if exchange in ("ALL", "NSE"):
                fut_nse = pool.submit(
                    self.nse_collector.fetch_category if category else self.nse_collector.fetch_all,
                    category if category else 15,
                    force_refresh,
                )
            if exchange in ("ALL", "BSE"):
                fut_bse = pool.submit(
                    self.bse_collector.fetch_category if category else self.bse_collector.fetch_all,
                    category if category else 15,
                    force_refresh,
                )
            if fut_nse is not None:
                nse_items = fut_nse.result()
            if fut_bse is not None:
                bse_items = fut_bse.result()

        merged = merge_and_deduplicate(nse_items, bse_items)
        return merged[:limit]

    def get_symbol_alerts(
        self,
        symbols: List[str],
        exchange: str = "ALL",
        limit_per_symbol: int = 12,
        limit: int = 40,
        force_refresh: bool = False,
    ) -> List[Dict[str, Any]]:
        """
        Fetch company-specific regulatory announcements concurrently across NSE & BSE
        for every symbol in the watchlist.
        """
        clean_syms = sorted({s.upper().strip() for s in symbols if s and s.strip()})
        if not clean_syms:
            return []

        nse_results: List[Dict[str, Any]] = []
        bse_results: List[Dict[str, Any]] = []

        with concurrent.futures.ThreadPoolExecutor(max_workers=min(8, max(2, len(clean_syms) * 2))) as pool:
            nse_futs = (
                [pool.submit(self.nse_collector.fetch_symbol_announcements, sym, limit_per_symbol, force_refresh) for sym in clean_syms]
                if exchange in ("ALL", "NSE")
                else []
            )
            bse_futs = (
                [pool.submit(self.bse_collector.fetch_symbol_announcements, sym, 90, limit_per_symbol, force_refresh) for sym in clean_syms]
                if exchange in ("ALL", "BSE")
                else []
            )

            for f in nse_futs:
                try:
                    nse_results.extend(f.result())
                except Exception as exc:
                    log.debug(f"[unified_alerts] NSE symbol fetch failed: {exc}")

            for f in bse_futs:
                try:
                    bse_results.extend(f.result())
                except Exception as exc:
                    log.debug(f"[unified_alerts] BSE symbol fetch failed: {exc}")

        merged = merge_and_deduplicate(nse_results, bse_results)
        return merged[:limit]

    def filter_by_watchlist(self, alerts: List[Dict[str, Any]], symbols: List[str]) -> List[Dict[str, Any]]:
        """Filter alerts list to only include equities in the provided watchlist."""
        if not symbols:
            return []
        sym_set = {s.upper().strip() for s in symbols}
        return [a for a in alerts if a.get("symbol", "").upper() in sym_set]

    def get_alerts_for_user(
        self,
        username: str,
        limit: int = 30,
        force_refresh: bool = False,
    ) -> List[Dict[str, Any]]:
        """Retrieve real-time alerts tailored to a web user's tracked equities."""
        from user_data import get_user_watchlist_symbols

        user_symbols = get_user_watchlist_symbols(username)
        if not user_symbols:
            return []

        return self.get_symbol_alerts(
            user_symbols,
            limit_per_symbol=12,
            limit=limit,
            force_refresh=force_refresh,
        )

    def get_alerts_for_whatsapp_phone(
        self,
        phone: str,
        limit: int = 20,
        force_refresh: bool = False,
    ) -> List[Dict[str, Any]]:
        """Retrieve real-time alerts tailored to a WhatsApp user's tracked symbols."""
        from whatsapp.watchlist import get_watchlist_manager

        user_symbols = get_watchlist_manager().get_user_symbols(phone)
        if not user_symbols:
            return []

        return self.get_symbol_alerts(
            user_symbols,
            limit_per_symbol=10,
            limit=limit,
            force_refresh=force_refresh,
        )

    def format_whatsapp_notification(self, alert: Dict[str, Any]) -> str:
        """Format an alert into a clean, professional WhatsApp broadcast notification."""
        sym = alert.get("symbol", "EQUITY")
        exchanges = "/".join(alert.get("exchanges", [alert.get("exchange", "BSE/NSE")]))
        category = alert.get("category", "Corporate Filing")
        title = alert.get("title", "")
        desc = alert.get("description", "")
        pub_date = alert.get("pub_date", "")
        attachment = alert.get("attachment_url") or alert.get("link", "")

        msg = (
            f"🔔 *REGULATORY ALERT: {sym}*\n"
            f"🏛 *Exchange:* {exchanges} | *Category:* {category}\n"
            f"📅 *Filed:* {pub_date}\n\n"
            f"📌 *Subject:* {title}\n"
        )
        if desc and desc != title:
            clean_d = desc[:300] + ("..." if len(desc) > 300 else "")
            msg += f"📝 *Details:* {clean_d}\n\n"

        if attachment:
            msg += f"📎 *Filing Document:* {attachment}\n\n"

        msg += "⚡ _Powered by Nifty Financial Rag Telemetry_"
        return msg

    def sync_to_corporate_calendar(self, alert: Dict[str, Any]) -> bool:
        """
        Auto-sync detected board meetings or earnings announcements into
        the central corporate calendar.
        """
        category_key = alert.get("category_key", "")
        if category_key not in ("board_meetings", "financial_results", "annual_reports"):
            return False

        sym = alert.get("symbol", "").upper()
        if sym in ("GENERAL", "UNKNOWN", ""):
            return False

        try:
            events: List[Dict[str, Any]] = []
            if CALENDAR_FILE.exists():
                with open(CALENDAR_FILE, "r", encoding="utf-8") as f:
                    events = json.load(f).get("events", [])

            event_id = f"EVT-AUTO-{sym}-{alert.get('id')}"
            if any(e.get("id") == event_id for e in events):
                return False

            new_event = {
                "id": event_id,
                "symbol": sym,
                "company_name": alert.get("company_name", sym),
                "event_type": alert.get("category", "Corporate Event"),
                "fiscal_period": "Upcoming",
                "scheduled_date": alert.get("pub_date", "").split(" ")[0],
                "scheduled_time": "Exchange Notification",
                "meeting_status": "Scheduled" if "meeting" in category_key else "Conducted",
                "announcement_date": alert.get("pub_date", "").split(" ")[0],
                "published_status": "Notice Filed" if "meeting" in category_key else "Results Filed",
                "report_type": "concall" if "results" in category_key else "annual_report",
                "dial_in_info": f"Filing URL: {alert.get('link', '')}",
                "notes": alert.get("description", alert.get("title", ""))[:250],
            }

            events.insert(0, new_event)
            CALENDAR_FILE.parent.mkdir(parents=True, exist_ok=True)
            with open(CALENDAR_FILE, "w", encoding="utf-8") as f:
                json.dump({"events": events}, f, indent=2)

            log.info(f"[unified_alerts] Synced alert to calendar: {sym} - {new_event['event_type']}")
            return True
        except Exception as exc:
            log.warning(f"[unified_alerts] Failed to sync alert to calendar: {exc}")
            return False


_manager_instance: Optional[UnifiedAlertsManager] = None


def get_unified_alerts_manager() -> UnifiedAlertsManager:
    global _manager_instance
    if _manager_instance is None:
        _manager_instance = UnifiedAlertsManager()
    return _manager_instance


def get_live_alerts(
    exchange: str = "ALL",
    category: Optional[str] = None,
    symbol: Optional[str] = None,
    limit: int = 50,
) -> List[Dict[str, Any]]:
    """Convenience helper to retrieve unified live alerts."""
    return get_unified_alerts_manager().get_live_alerts(
        exchange=exchange,
        category=category,
        symbol=symbol,
        limit=limit,
    )
