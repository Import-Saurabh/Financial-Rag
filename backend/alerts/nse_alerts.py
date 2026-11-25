"""
backend/alerts/nse_alerts.py — NSE Regulatory Announcements & Disclosures Feed Collector.
Fetches, parses, and normalizes live RSS feeds from the National Stock Exchange of India (NSE)
using resilient HTTP transport and dynamic equity master symbol resolution.
"""

from __future__ import annotations

import logging
import xml.etree.ElementTree as ET
from typing import Any, Dict, List, Optional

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

CATEGORY_LABELS: Dict[str, str] = {
    "corporate_announcements": "Corporate Announcements",
    "financial_results": "Financial Results",
    "annual_reports": "Annual Reports",
    "board_meetings": "Board Meetings",
    "corporate_actions": "Corporate Actions",
    "shareholding_patterns": "Shareholding Patterns",
    "circulars": "Circulars & Notices",
}


class NSEAlertsCollector(BaseExchangeRSSCollector):
    """Collector for NSE regulatory and corporate RSS alerts."""

    def __init__(self, timeout: int = 10) -> None:
        super().__init__(
            exchange="NSE",
            feed_urls=NSE_FEED_URLS,
            category_labels=CATEGORY_LABELS,
            referer_url="https://www.nseindia.com/",
            warmup_url="https://www.nseindia.com/",
            timeout=timeout,
        )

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


_collector_instance: Optional[NSEAlertsCollector] = None


def get_nse_collector() -> NSEAlertsCollector:
    global _collector_instance
    if _collector_instance is None:
        _collector_instance = NSEAlertsCollector()
    return _collector_instance


def fetch_all_nse_alerts(limit: int = 50) -> List[Dict[str, Any]]:
    """Convenience helper to retrieve latest NSE alerts."""
    return get_nse_collector().fetch_all()[:limit]
