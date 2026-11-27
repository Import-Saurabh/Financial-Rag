"""
backend/alerts/nse_alerts.py — NSE Regulatory Announcements & Disclosures Feed Collector.
Fetches, parses, and normalizes live RSS feeds and per-symbol announcements
from the National Stock Exchange of India (NSE) using resilient HTTP transport
and dynamic equity master symbol resolution.
"""

from __future__ import annotations

import json
import logging
import time
import xml.etree.ElementTree as ET
from typing import Any, Dict, List, Optional
from urllib.parse import quote

from .rss_base import (
    BaseExchangeRSSCollector,
    load_feed_urls,
    make_stable_id,
    parse_rss_timestamp,
)

log = logging.getLogger(__name__)

_DEFAULT_NSE_FEEDS: Dict[str, str] = {
    "corporate_announcements": "https://archives.nseindia.com/content/RSS/Online_announcements.xml",
    "financial_results": "https://archives.nseindia.com/content/RSS/Financial_Results.xml",
    "annual_reports": "https://archives.nseindia.com/content/RSS/Annual_Reports.xml",
    "board_meetings": "https://archives.nseindia.com/content/RSS/Board_Meetings.xml",
    "corporate_actions": "https://archives.nseindia.com/content/RSS/Corporate_action.xml",
    "shareholding_patterns": "https://archives.nseindia.com/content/RSS/Shareholding_Pattern.xml",
    "circulars": "https://archives.nseindia.com/content/RSS/Circulars.xml",
}

NSE_FEED_URLS: Dict[str, str] = load_feed_urls("NSE_FEED_URLS_JSON", _DEFAULT_NSE_FEEDS)
NSE_SYMBOL_ANN_API = "https://www.nseindia.com/api/corporate-announcements?index=equities&symbol={symbol}"

CATEGORY_LABELS: Dict[str, str] = {
    "corporate_announcements": "Corporate Announcements",
    "financial_results": "Financial Results",
    "annual_reports": "Annual Reports",
    "board_meetings": "Board Meetings",
    "corporate_actions": "Corporate Actions",
    "shareholding_patterns": "Shareholding Patterns",
    "circulars": "Circulars & Notices",
}


def _classify_nse_category(subject: str) -> str:
    s = (subject or "").lower()
    if "financial result" in s or "unaudited" in s or "audited" in s:
        return "financial_results"
    if "annual report" in s:
        return "annual_reports"
    if "board meeting" in s or "investor meet" in s or "analyst" in s or "conference call" in s:
        return "board_meetings"
    if "dividend" in s or "split" in s or "bonus" in s or "agm" in s:
        return "corporate_actions"
    if "shareholding" in s:
        return "shareholding_patterns"
    return "corporate_announcements"


class NSEAlertsCollector(BaseExchangeRSSCollector):
    """Collector for NSE regulatory and corporate RSS & symbol-level announcements."""

    def __init__(self, timeout: int = 10) -> None:
        super().__init__(
            exchange="NSE",
            feed_urls=NSE_FEED_URLS,
            category_labels=CATEGORY_LABELS,
            referer_url="https://www.nseindia.com/",
            warmup_url="https://www.nseindia.com/",
            timeout=timeout,
        )
        self._sym_cache: Dict[str, tuple[float, List[Dict[str, Any]]]] = {}

    def _parse_item(self, item: ET.Element, category_key: str, idx: int) -> Dict[str, Any]:
        title = (item.findtext("title") or "").strip()
        link = (item.findtext("link") or "").strip()
        description = (item.findtext("description") or "").strip()
        pub_date = (item.findtext("pubDate") or "").strip()
        guid = (item.findtext("guid") or f"nse-{category_key}-{idx}-{link or title}").strip()

        epoch_ts, clean_date = parse_rss_timestamp(pub_date)
        symbol = self.resolver.resolve_nse(title=title, link=link, description=description)
        company_name = title.split("has informed")[0].strip() if "has informed" in title else title

        return {
            "id": make_stable_id("NSE", guid or f"{link}|{title}"),
            "exchange": "NSE",
            "category": self.category_labels.get(category_key, category_key.title()),
            "category_key": category_key,
            "symbol": symbol,
            "company_name": company_name,
            "title": title,
            "description": description or f"NSE Regulatory Filing for {company_name}",
            "pub_date": clean_date,
            "timestamp": epoch_ts,
            "link": link,
            "attachment_url": link if link.lower().endswith(".pdf") else "",
            "guid": guid,
        }

    def fetch_symbol_announcements(
        self,
        symbol: str,
        limit: int = 15,
        force_refresh: bool = False,
    ) -> List[Dict[str, Any]]:
        """Fetch live NSE corporate announcements specifically for a tracked ticker."""
        sym = (symbol or "").upper().strip()
        if not sym:
            return []

        if not force_refresh:
            with self._cache_lock:
                cached = self._sym_cache.get(sym)
                if cached and (time.time() - cached[0]) < self.cache_ttl_sec:
                    return list(cached[1][:limit])

        url = NSE_SYMBOL_ANN_API.format(symbol=quote(sym))
        res = self._http.get(url, extra_headers={"Accept": "application/json, text/plain, */*"})
        if not res.ok or not res.content:
            with self._cache_lock:
                cached = self._sym_cache.get(sym)
                return list(cached[1][:limit]) if cached else []

        try:
            rows = json.loads(res.content.decode("utf-8", errors="replace"))
            if not isinstance(rows, list):
                return []

            parsed: List[Dict[str, Any]] = []
            for row in rows[: max(limit, 25)]:
                desc = (row.get("desc") or "").strip()
                details = (row.get("attchmntText") or "").strip()
                company_name = (row.get("sm_name") or sym).strip()
                dt_raw = (row.get("an_dt") or row.get("dt") or "").strip()
                link = (row.get("attchmntFile") or "").strip()
                seq_id = str(row.get("seq_id") or f"{sym}-{dt_raw}-{desc}")

                cat_key = _classify_nse_category(desc)
                epoch_ts, clean_date = parse_rss_timestamp(dt_raw)

                parsed.append({
                    "id": make_stable_id("NSE", seq_id),
                    "exchange": "NSE",
                    "category": self.category_labels.get(cat_key, "Corporate Announcements"),
                    "category_key": cat_key,
                    "symbol": sym,
                    "company_name": company_name,
                    "title": f"{company_name}: {desc}" if desc else company_name,
                    "description": details or desc or f"NSE Filing for {company_name}",
                    "pub_date": clean_date,
                    "timestamp": epoch_ts,
                    "link": link,
                    "attachment_url": link if link.lower().endswith(".pdf") else "",
                    "guid": f"nse-sym-{seq_id}",
                })

            parsed.sort(key=lambda x: x.get("timestamp", 0), reverse=True)
            with self._cache_lock:
                self._sym_cache[sym] = (time.time(), parsed)
            return list(parsed[:limit])
        except Exception as exc:
            log.warning(f"[NSE] Failed parsing symbol announcements for {sym}: {exc}")
            return []


_collector_instance: Optional[NSEAlertsCollector] = None


def get_nse_collector() -> NSEAlertsCollector:
    global _collector_instance
    if _collector_instance is None:
        _collector_instance = NSEAlertsCollector()
    return _collector_instance


def fetch_all_nse_alerts(limit: int = 50) -> List[Dict[str, Any]]:
    """Convenience helper to retrieve latest NSE alerts."""
    return get_nse_collector().fetch_all()[:limit]
