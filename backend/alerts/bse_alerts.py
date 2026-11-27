"""
backend/alerts/bse_alerts.py — BSE Regulatory Disclosures & Corporate Filings Feed Collector.
Fetches, parses, and normalizes live RSS feeds and per-scrip announcements
from the Bombay Stock Exchange (BSE) using resilient HTTP transport and dynamic
scrip-code / company-name resolution.
"""

from __future__ import annotations

import json
import logging
import re
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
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
BSE_SCRIP_ANN_API = (
    "https://api.bseindia.com/BseIndiaAPI/api/AnnSubCategoryGetData/w"
    "?pageno=1&strCat=-1&strPrevDate={prev_date}&strScrip={scrip_code}"
    "&strSearch=P&strToDate={to_date}&strType=C&subcategory=-1"
)
BSE_ATTACH_BASE = "https://www.bseindia.com/xml-data/corpfiling/AttachLive/"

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


def _classify_bse_category(cat_name: str, subject: str) -> str:
    txt = f"{cat_name} {subject}".lower()
    if "result" in txt:
        return "financial_results"
    if "annual report" in txt:
        return "annual_reports"
    if "board meeting" in txt or "investor meet" in txt or "analyst" in txt or "concall" in txt:
        return "board_meetings"
    if "corp. action" in txt or "dividend" in txt or "agm" in txt:
        return "corporate_actions"
    if "insider trading" in txt:
        return "insider_trading"
    if "shareholding" in txt:
        return "shareholding_patterns"
    return "corporate_announcements"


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
        self._sym_cache: Dict[str, tuple[float, List[Dict[str, Any]]]] = {}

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

    def fetch_symbol_announcements(
        self,
        symbol: str,
        days_back: int = 90,
        limit: int = 15,
        force_refresh: bool = False,
    ) -> List[Dict[str, Any]]:
        """Fetch recent BSE regulatory filings for a tracked equity by dynamic scrip code."""
        sym = (symbol or "").upper().strip()
        if not sym:
            return []

        if not force_refresh:
            with self._cache_lock:
                cached = self._sym_cache.get(sym)
                if cached and (time.time() - cached[0]) < self.cache_ttl_sec:
                    return list(cached[1][:limit])

        scrip_code = self.resolver.get_scrip_code(sym)
        if not scrip_code:
            return []

        now_utc = datetime.now(timezone.utc)
        to_date = now_utc.strftime("%Y%m%d")
        prev_date = (now_utc - timedelta(days=days_back)).strftime("%Y%m%d")
        url = BSE_SCRIP_ANN_API.format(
            prev_date=prev_date,
            scrip_code=scrip_code,
            to_date=to_date,
        )

        res = self._http.get(url, extra_headers={"Accept": "application/json"})
        if not res.ok or not res.content:
            with self._cache_lock:
                cached = self._sym_cache.get(sym)
                return list(cached[1][:limit]) if cached else []

        try:
            payload = json.loads(res.content.decode("utf-8", errors="replace"))
            rows = payload.get("Table", []) if isinstance(payload, dict) else []
            if not isinstance(rows, list):
                return []

            parsed: List[Dict[str, Any]] = []
            for row in rows[: max(limit, 25)]:
                company_name = (row.get("SLONGNAME") or sym).strip()
                newssub = (row.get("NEWSSUB") or "").strip()
                headline = (row.get("HEADLINE") or "").strip()
                more = (row.get("MORE") or "").strip()
                cat_name = (row.get("CATEGORYNAME") or "").strip()
                subcat = (row.get("SUBCATNAME") or "").strip()
                dt_raw = (row.get("NEWS_DT") or row.get("DT_TM") or "").strip()
                att_file = (row.get("ATTACHMENTNAME") or "").strip()
                nsurl = (row.get("NSURL") or "").strip()
                news_id = str(row.get("NEWSID") or f"{scrip_code}-{dt_raw}-{newssub}")

                cat_key = _classify_bse_category(f"{cat_name} {subcat}", newssub)
                epoch_ts, clean_date = parse_rss_timestamp(dt_raw)
                att_url = f"{BSE_ATTACH_BASE}{att_file}" if att_file else ""
                link = att_url or nsurl

                title_text = headline if (headline and headline.lower() != "announcement is attached") else newssub
                if company_name and title_text and not title_text.lower().startswith(company_name.lower()):
                    display_title = f"{company_name}: {title_text}"
                else:
                    display_title = title_text or f"{company_name} ({scrip_code})"

                parsed.append({
                    "id": make_stable_id("BSE", news_id),
                    "exchange": "BSE",
                    "category": self.category_labels.get(cat_key, subcat or cat_name or "Corporate Announcements"),
                    "category_key": cat_key,
                    "symbol": sym,
                    "scrip_code": scrip_code,
                    "company_name": company_name,
                    "title": display_title,
                    "description": more or newssub or headline or f"BSE Filing for {company_name}",
                    "pub_date": clean_date,
                    "timestamp": epoch_ts,
                    "link": link,
                    "attachment_url": att_url,
                    "guid": f"bse-sym-{news_id}",
                })

            parsed.sort(key=lambda x: x.get("timestamp", 0), reverse=True)
            with self._cache_lock:
                self._sym_cache[sym] = (time.time(), parsed)
            return list(parsed[:limit])
        except Exception as exc:
            log.warning(f"[BSE] Failed parsing symbol announcements for {sym} ({scrip_code}): {exc}")
            return []


_collector_instance: Optional[BSEAlertsCollector] = None


def get_bse_collector() -> BSEAlertsCollector:
    global _collector_instance
    if _collector_instance is None:
        _collector_instance = BSEAlertsCollector()
    return _collector_instance


def fetch_all_bse_alerts(limit: int = 50) -> List[Dict[str, Any]]:
    """Convenience helper to retrieve latest BSE alerts."""
    return get_bse_collector().fetch_all()[:limit]
