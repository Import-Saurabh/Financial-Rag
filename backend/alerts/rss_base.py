"""
backend/alerts/rss_base.py — Shared RSS Feed Collector Base Class & Helpers.

Eliminates duplicated timestamp parsing, XML <channel>/<item> traversal,
stable ID generation, and TTL caching across exchange alert collectors.
"""

from __future__ import annotations

import concurrent.futures
import hashlib
import json
import logging
import os
import threading
import time
import xml.etree.ElementTree as ET
from datetime import datetime
from typing import Any, Callable, Dict, List, Optional, Tuple

from .http_client import ResilientExchangeClient
from .symbol_resolver import EquityMasterResolver, get_symbol_resolver

log = logging.getLogger(__name__)

_TIMESTAMP_FORMATS = (
    "%d-%b-%Y %H:%M:%S",
    "%d-%b-%Y %H:%M",
    "%a, %d %b %Y %H:%M:%S %Z",
    "%a, %d %b %Y %H:%M:%S %z",
    "%Y-%m-%d %H:%M:%S.%f",
    "%Y-%m-%d %H:%M:%S",
    "%Y-%m-%dT%H:%M:%S.%f",
    "%Y-%m-%dT%H:%M:%S",
)


def parse_rss_timestamp(date_str: str) -> Tuple[int, str]:
    """Parse exchange RSS date strings into (unix_epoch, 'YYYY-MM-DD HH:MM:SS')."""
    if not date_str:
        now = int(time.time())
        return now, datetime.fromtimestamp(now).strftime("%Y-%m-%d %H:%M:%S")

    clean = date_str.strip()
    for fmt in _TIMESTAMP_FORMATS:
        try:
            dt = datetime.strptime(clean, fmt)
            return int(dt.timestamp()), dt.strftime("%Y-%m-%d %H:%M:%S")
        except ValueError:
            continue

    now = int(time.time())
    return now, clean


def load_feed_urls(env_var: str, defaults: Dict[str, str]) -> Dict[str, str]:
    """Load feed URL mapping with optional JSON override from environment."""
    urls = dict(defaults)
    raw = os.getenv(env_var, "").strip()
    if raw:
        try:
            override = json.loads(raw)
            if isinstance(override, dict):
                for k, v in override.items():
                    if isinstance(k, str) and isinstance(v, str) and v.startswith("http"):
                        urls[k] = v
        except Exception as exc:
            log.warning(f"[rss_base] Invalid {env_var} override ignored: {exc}")
    return urls


def make_stable_id(prefix: str, key: str) -> str:
    """Create a deterministic, restart-safe short identifier."""
    digest = hashlib.sha1(key.encode("utf-8", errors="ignore")).hexdigest()[:8]
    return f"{prefix}-{digest}"


class BaseExchangeRSSCollector:
    """
    Base RSS collector parameterized by exchange metadata and row normalizer.
    """

    def __init__(
        self,
        exchange: str,
        feed_urls: Dict[str, str],
        category_labels: Dict[str, str],
        referer_url: str,
        warmup_url: str,
        timeout: int = 10,
        cache_ttl_sec: Optional[int] = None,
    ) -> None:
        self.exchange = exchange.upper()
        self.feed_urls = feed_urls
        self.category_labels = category_labels
        self.cache_ttl_sec = (
            cache_ttl_sec
            if cache_ttl_sec is not None
            else int(os.getenv("ALERTS_CACHE_TTL_SEC", "120"))
        )
        self._cache: Dict[str, Tuple[float, List[Dict[str, Any]]]] = {}
        self._cache_lock = threading.Lock()
        self._http = ResilientExchangeClient(
            exchange=self.exchange,
            referer_url=referer_url,
            warmup_url=warmup_url,
            timeout=timeout,
        )
        self.resolver: EquityMasterResolver = get_symbol_resolver()

    def _parse_item(
        self,
        item: ET.Element,
        category_key: str,
        idx: int,
    ) -> Dict[str, Any]:
        """Subclasses may override to customize symbol or company_name parsing."""
        raise NotImplementedError

    def fetch_category(
        self,
        category_key: str,
        force_refresh: bool = False,
        max_items: int = 80,
    ) -> List[Dict[str, Any]]:
        """Fetch and parse a single exchange RSS feed category."""
        url = self.feed_urls.get(category_key)
        if not url:
            log.warning(f"[{self.exchange}] Unknown category key: {category_key}")
            return []

        if not force_refresh:
            with self._cache_lock:
                cached = self._cache.get(category_key)
                if cached and (time.time() - cached[0]) < self.cache_ttl_sec:
                    return list(cached[1][:max_items])

        res = self._http.get(url)
        if not res.ok or not res.content:
            log.warning(f"[{self.exchange}] Feed {category_key} failed (status={res.status_code}, err={res.error})")
            with self._cache_lock:
                cached = self._cache.get(category_key)
                return list(cached[1][:max_items]) if cached else []

        try:
            root = ET.fromstring(res.content)
            channel = root.find("channel")
            if channel is None:
                return []

            items = channel.findall("item")[:max_items]
            parsed: List[Dict[str, Any]] = [
                self._parse_item(item, category_key, idx)
                for idx, item in enumerate(items)
            ]

            with self._cache_lock:
                self._cache[category_key] = (time.time(), parsed)
            return list(parsed)
        except Exception as exc:
            log.warning(f"[{self.exchange}] XML parse error for {category_key}: {exc}")
            with self._cache_lock:
                cached = self._cache.get(category_key)
                return list(cached[1][:max_items]) if cached else []

    def fetch_all(
        self,
        limit_per_category: int = 15,
        force_refresh: bool = False,
    ) -> List[Dict[str, Any]]:
        """Fetch all configured categories concurrently and sort chronologically."""
        cats = list(self.feed_urls.keys())
        all_alerts: List[Dict[str, Any]] = []
        max_parse = max(limit_per_category * 2, 40)

        with concurrent.futures.ThreadPoolExecutor(max_workers=min(6, max(1, len(cats)))) as pool:
            futs = [
                pool.submit(self.fetch_category, cat, force_refresh, max_parse)
                for cat in cats
            ]
            for f in futs:
                try:
                    items = f.result()
                    all_alerts.extend(items[:limit_per_category])
                except Exception as exc:
                    log.debug(f"[{self.exchange}] Concurrent category fetch skipped: {exc}")

        all_alerts.sort(key=lambda x: x.get("timestamp", 0), reverse=True)
        return all_alerts
