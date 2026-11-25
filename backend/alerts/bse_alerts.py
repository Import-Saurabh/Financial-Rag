"""
backend/alerts/bse_alerts.py — BSE Regulatory Disclosures & Corporate Filings Feed Collector.
Fetches, parses, and normalizes live RSS feeds from the Bombay Stock Exchange (BSE)
using resilient HTTP transport and dynamic scrip-code / company-name resolution.
"""

from __future__ import annotations

import logging
import re
import xml.etree.ElementTree as ET
from typing import Any, Dict, List, Optional

from .rss_base import (
    BaseExchangeRSSCollector,
    load_feed_urls,
    make_stable_id,
    parse_rss_timestamp,
)

log = logging.getLogger(__name__)

_DEFAULT_BSE_FEEDS: Dict[str, str] = {
    "corporate_announcements": "https://www.bseindia.com/data/xml/announcements.aspx",
    "financial_results": "https://www.bseindia.com/Data/XML/FinancialResultsFeed.aspx",
    "annual_reports": "https://www.bseindia.com/Data/XML/AnnualReportFeed.aspx",
    "board_meetings": "https://beta.bseindia.com/Data/XML/BoardMeetingsFeed.xml",
    "corporate_actions": "https://www.bseindia.com/data/XML/CorpActionFeed.aspx",
    "notices": "https://www.bseindia.com/data/xml/notices.xml",
    "insider_trading": "https://www.bseindia.com/Data/XML/InsiderTradingFeed.aspx",
    "shareholding_patterns": "https://www.bseindia.com/Data/XML/ShareholdingPattern_Feed.aspx",
    "voting_results": "https://beta.bseindia.com/data/XML/VotingResultFeed.xml",
}

BSE_FEED_URLS: Dict[str, str] = load_feed_urls("BSE_FEED_URLS_JSON", _DEFAULT_BSE_FEEDS)

CATEGORY_LABELS: Dict[str, str] = {
    "corporate_announcements": "Corporate Announcements",
    "financial_results": "Financial Results",
    "annual_reports": "Annual Reports",
    "board_meetings": "Board Meetings",
    "corporate_actions": "Corporate Actions",
    "notices": "Exchange Notices",
    "insider_trading": "Insider Trading Disclosures",
    "shareholding_patterns": "Shareholding Patterns",
    "voting_results": "Voting Results",
}


class BSEAlertsCollector(BaseExchangeRSSCollector):
    """Collector for BSE corporate announcements and regulatory feeds."""

    def __init__(self, timeout: int = 10) -> None:
        super().__init__(
            exchange="BSE",
            feed_urls=BSE_FEED_URLS,
            category_labels=CATEGORY_LABELS,
            referer_url="https://www.bseindia.com/",
            warmup_url="https://www.bseindia.com/",
            timeout=timeout,
        )

    def _parse_item(self, item: ET.Element, category_key: str, idx: int) -> Dict[str, Any]:
        title = (item.findtext("title") or "").strip()
        link = (item.findtext("link") or "").strip()
        description = (item.findtext("description") or "").strip()
        pub_date = (item.findtext("pubDate") or "").strip()
        scrip_code = (item.findtext("scripcode") or "").strip()
        if not scrip_code:
            m_code = re.search(r"\((\d{5,6})\)", title)
            if m_code:
                scrip_code = m_code.group(1)

        guid = (item.findtext("guid") or f"bse-{category_key}-{idx}-{link or title}").strip()

        epoch_ts, clean_date = parse_rss_timestamp(pub_date)
        symbol = self.resolver.resolve_bse(title=title, scrip_code=scrip_code, link=link)
        company_name = re.sub(r"\s*\(\d{5,6}\)", "", title).strip() or title

        return {
            "id": make_stable_id("BSE", guid or f"{link}|{title}"),
            "exchange": "BSE",
            "category": self.category_labels.get(category_key, category_key.title()),
            "category_key": category_key,
            "symbol": symbol,
            "scrip_code": scrip_code,
            "company_name": company_name,
            "title": title,
            "description": description or f"BSE Corporate Filing for {company_name}",
            "pub_date": clean_date,
            "timestamp": epoch_ts,
            "link": link,
            "attachment_url": link if link.lower().endswith(".pdf") else "",
            "guid": guid,
        }


_collector_instance: Optional[BSEAlertsCollector] = None


def get_bse_collector() -> BSEAlertsCollector:
    global _collector_instance
    if _collector_instance is None:
        _collector_instance = BSEAlertsCollector()
    return _collector_instance


def fetch_all_bse_alerts(limit: int = 50) -> List[Dict[str, Any]]:
    """Convenience helper to retrieve latest BSE alerts."""
    return get_bse_collector().fetch_all()[:limit]
