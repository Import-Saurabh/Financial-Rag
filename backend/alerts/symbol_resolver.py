"""
backend/alerts/symbol_resolver.py — Dynamic Multi-Exchange Equity Master Resolver.

Eliminates hardcoded company/scrip-code dictionaries by dynamically fetching and
caching official NSE & BSE listed equity masters, enriched with OpenKB entities:
  - NSE Equity Master CSV: SYMBOL, NAME OF COMPANY, ISIN NUMBER
  - BSE Active Scrips JSON: SCRIP_CD, Scrip_Name, scrip_id, ISIN_NUMBER
  - Local OpenKB entity markdown metadata (for instant offline seed/fallback)
"""

from __future__ import annotations

import csv
import io
import json
import logging
import os
import re
import threading
import time
from pathlib import Path
from typing import Dict, List, Optional

from .http_client import ResilientExchangeClient

log = logging.getLogger(__name__)

CACHE_FILE = Path(__file__).resolve().parent.parent / "data" / "cache" / "equity_master.json"
DEFAULT_NSE_MASTER_URL = os.getenv(
    "NSE_EQUITY_MASTER_URL",
    "https://archives.nseindia.com/content/equities/EQUITY_L.csv",
)
DEFAULT_BSE_MASTER_URL = os.getenv(
    "BSE_EQUITY_MASTER_URL",
    "https://api.bseindia.com/BseIndiaAPI/api/ListofScripData/w?Group=&Scripcode=&industry=&segment=Equity&status=Active",
)
CACHE_TTL_SEC = int(os.getenv("EQUITY_MASTER_CACHE_TTL_SEC", "86400"))

_LEGAL_SUFFIX_RE = re.compile(
    r"\b(?:limited|ltd|private|pvt|corp|corporation|inc|co|company|plc|llp)\b\.?",
    re.IGNORECASE,
)


def _normalize_company_name(name: str) -> str:
    """Normalize a company name for deterministic cross-exchange matching."""
    cleaned = re.sub(r"\(\d{5,6}\)", " ", name or "")
    cleaned = re.sub(r"\bhas informed\b.*$", "", cleaned, flags=re.IGNORECASE)
    cleaned = _LEGAL_SUFFIX_RE.sub(" ", cleaned)
    cleaned = re.sub(r"[^A-Za-z0-9]+", " ", cleaned)
    return re.sub(r"\s+", " ", cleaned).strip().upper()


class EquityMasterResolver:
    """
    Thread-safe, dynamically updated symbol & scrip-code lookup across NSE and BSE.
    """

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._scrip_to_symbol: Dict[str, str] = {}
        self._symbol_to_scrip: Dict[str, str] = {}
        self._symbol_to_name: Dict[str, str] = {}
        self._name_to_symbol: Dict[str, str] = {}
        self._isin_to_symbol: Dict[str, str] = {}
        self._known_symbols: set[str] = set()
        self._last_refresh: float = 0.0
        self._refresh_in_progress = False

        self._nse_client = ResilientExchangeClient(
            exchange="NSE",
            referer_url="https://www.nseindia.com/",
            warmup_url="https://www.nseindia.com/",
            timeout=12,
        )
        self._bse_client = ResilientExchangeClient(
            exchange="BSE",
            referer_url="https://www.bseindia.com/",
            warmup_url="https://www.bseindia.com/",
            timeout=15,
        )

        self._load_disk_cache()
        self._seed_from_entity_registry()

        # Trigger initial background or synchronous refresh if stale/empty
        if self._needs_refresh():
            if not self._scrip_to_symbol and not self._name_to_symbol:
                self.refresh(sync=True)
            else:
                self.refresh(sync=False)

    def _needs_refresh(self) -> bool:
        return (time.time() - self._last_refresh) > CACHE_TTL_SEC

    def _load_disk_cache(self) -> None:
        if not CACHE_FILE.exists():
            return
        try:
            with open(CACHE_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
            with self._lock:
                self._scrip_to_symbol = data.get("scrip_to_symbol", {})
                self._symbol_to_scrip = data.get("symbol_to_scrip") or {
                    sym: sc for sc, sym in self._scrip_to_symbol.items()
                }
                self._symbol_to_name = data.get("symbol_to_name", {})
                self._name_to_symbol = data.get("name_to_symbol", {})
                self._isin_to_symbol = data.get("isin_to_symbol", {})
                self._known_symbols = set(data.get("known_symbols", []))
                self._last_refresh = float(data.get("updated_at", 0.0))
            log.info(
                f"[symbol_resolver] Loaded cached equity master "
                f"({len(self._scrip_to_symbol)} BSE scrips, {len(self._name_to_symbol)} names)"
            )
        except Exception as exc:
            log.warning(f"[symbol_resolver] Failed to read disk cache: {exc}")

    def _save_disk_cache(self) -> None:
        try:
            CACHE_FILE.parent.mkdir(parents=True, exist_ok=True)
            with self._lock:
                payload = {
                    "updated_at": self._last_refresh,
                    "scrip_to_symbol": self._scrip_to_symbol,
                    "symbol_to_scrip": self._symbol_to_scrip,
                    "symbol_to_name": self._symbol_to_name,
                    "name_to_symbol": self._name_to_symbol,
                    "isin_to_symbol": self._isin_to_symbol,
                    "known_symbols": sorted(self._known_symbols),
                }
            with open(CACHE_FILE, "w", encoding="utf-8") as f:
                json.dump(payload, f)
        except Exception as exc:
            log.warning(f"[symbol_resolver] Failed to save disk cache: {exc}")

    def _seed_from_entity_registry(self) -> None:
        """Seed offline symbols from local OpenKB EntityRegistry."""
        try:
            from agent.entity_registry import get_registry
            reg = get_registry()
            with self._lock:
                for ticker, ent in reg.entities.items():
                    sym = ticker.upper().strip()
                    if not sym:
                        continue
                    self._known_symbols.add(sym)
                    norm = _normalize_company_name(ent.get("name", ""))
                    if norm and norm not in self._name_to_symbol:
                        self._name_to_symbol[norm] = sym
                    raw_name = (ent.get("name") or "").strip()
                    if raw_name and sym not in self._symbol_to_name:
                        self._symbol_to_name[sym] = raw_name
        except Exception as exc:
            log.debug(f"[symbol_resolver] EntityRegistry seed skipped: {exc}")

    def refresh(self, sync: bool = False) -> None:
        """Refresh equity master maps from official NSE & BSE feeds."""
        if not sync:
            with self._lock:
                if self._refresh_in_progress:
                    return
                self._refresh_in_progress = True
            t = threading.Thread(target=self._refresh_worker, daemon=True)
            t.start()
            return
        self._refresh_worker()

    def _refresh_worker(self) -> None:
        try:
            new_isin: Dict[str, str] = {}
            new_names: Dict[str, str] = {}
            new_sym_names: Dict[str, str] = {}
            new_scrips: Dict[str, str] = {}
            new_syms: set[str] = set()

            # 1. Fetch NSE Equity Master CSV
            nse_res = self._nse_client.get(DEFAULT_NSE_MASTER_URL)
            if nse_res.ok and nse_res.content:
                text = nse_res.content.decode("utf-8", errors="replace")
                reader = csv.DictReader(io.StringIO(text))
                for row in reader:
                    sym = (row.get("SYMBOL") or "").strip().upper()
                    name = (row.get("NAME OF COMPANY") or "").strip()
                    isin = (row.get(" ISIN NUMBER") or row.get("ISIN NUMBER") or "").strip().upper()
                    if not sym:
                        continue
                    new_syms.add(sym)
                    if name:
                        new_sym_names[sym] = name
                    if isin:
                        new_isin[isin] = sym
                    norm = _normalize_company_name(name)
                    if norm:
                        new_names[norm] = sym

            # 2. Fetch BSE Active Scrips Master JSON
            bse_res = self._bse_client.get(DEFAULT_BSE_MASTER_URL, extra_headers={"Accept": "application/json"})
            if bse_res.ok and bse_res.content:
                items = json.loads(bse_res.content.decode("utf-8", errors="replace"))
                if isinstance(items, list):
                    for item in items:
                        scrip_cd = str(item.get("SCRIP_CD") or "").strip()
                        scrip_name = str(item.get("Scrip_Name") or "").strip()
                        bse_id = str(item.get("scrip_id") or "").strip().upper()
                        isin = str(item.get("ISIN_NUMBER") or "").strip().upper()

                        # Prefer canonical NSE ticker via ISIN join, else BSE scrip_id
                        canonical_sym = new_isin.get(isin) or bse_id
                        if not canonical_sym:
                            continue

                        new_syms.add(canonical_sym)
                        if scrip_name and canonical_sym not in new_sym_names:
                            new_sym_names[canonical_sym] = scrip_name
                        if scrip_cd:
                            new_scrips[scrip_cd] = canonical_sym
                        if isin and isin not in new_isin:
                            new_isin[isin] = canonical_sym
                        norm = _normalize_company_name(scrip_name)
                        if norm and norm not in new_names:
                            new_names[norm] = canonical_sym

            if new_syms or new_scrips:
                with self._lock:
                    self._isin_to_symbol.update(new_isin)
                    self._name_to_symbol.update(new_names)
                    self._symbol_to_name.update(new_sym_names)
                    self._scrip_to_symbol.update(new_scrips)
                    for sc, sym in new_scrips.items():
                        self._symbol_to_scrip.setdefault(sym, sc)
                    self._known_symbols.update(new_syms)
                    self._last_refresh = time.time()
                self._save_disk_cache()
                log.info(
                    f"[symbol_resolver] Refreshed live equity master: "
                    f"{len(self._known_symbols)} symbols, {len(self._scrip_to_symbol)} BSE scrip codes"
                )
        except Exception as exc:
            log.warning(f"[symbol_resolver] Master refresh failed (retaining existing data): {exc}")
        finally:
            with self._lock:
                self._refresh_in_progress = False

    def _lookup_name(self, raw_text: str) -> Optional[str]:
        norm = _normalize_company_name(raw_text)
        if not norm:
            return None
        with self._lock:
            if norm in self._name_to_symbol:
                return self._name_to_symbol[norm]
            # Prefix / containment check against normalized company names
            # Only match names with >= 2 words or >= 6 chars to avoid false hits
            best_sym = None
            best_len = 0
            for candidate_name, sym in self._name_to_symbol.items():
                if len(candidate_name) < 5:
                    continue
                if candidate_name in norm and len(candidate_name) > best_len:
                    best_sym = sym
                    best_len = len(candidate_name)
            return best_sym

    def resolve_nse(self, title: str, link: str = "", description: str = "") -> str:
        """Resolve canonical ticker for an NSE RSS item dynamically."""
        if self._needs_refresh():
            self.refresh(sync=False)

        # 1. NSE attachment filenames follow /corporate/{SYMBOL}_{TIMESTAMP}... or AR_{ID}_{SYMBOL}_...
        if link:
            m = re.search(r"/corporate/([A-Za-z0-9&-]+?)_\d+", link)
            if m:
                cand = m.group(1).upper()
                if len(cand) >= 2 and not cand.isdigit():
                    return cand
            m_ar = re.search(r"/annual_reports/AR_\d+_([A-Za-z0-9&-]+?)_", link)
            if m_ar:
                cand = m_ar.group(1).upper()
                if len(cand) >= 2 and not cand.isdigit():
                    return cand

        # 2. Normalized company name lookup against NSE/BSE master
        matched = self._lookup_name(title)
        if matched:
            return matched

        # 3. Direct ticker match in leading title token
        words = _normalize_company_name(title).split()
        if words:
            with self._lock:
                if words[0] in self._known_symbols:
                    return words[0]
            if 2 <= len(words[0]) <= 12 and not words[0].isdigit():
                return words[0]

        return "GENERAL"

    def resolve_bse(self, title: str, scrip_code: str = "", link: str = "") -> str:
        """Resolve canonical ticker for a BSE RSS item dynamically."""
        if self._needs_refresh():
            self.refresh(sync=False)

        # Extract scrip code from tag or title e.g. "Kaya Ltd (539276)" or link filename
        code = (scrip_code or "").strip()
        if not code:
            m = re.search(r"\((\d{5,6})\)", title or "")
            if m:
                code = m.group(1)
        if not code and link:
            m_link = re.search(r"_(\d{5,6})_", link)
            if m_link:
                code = m_link.group(1)

        if code:
            with self._lock:
                if code in self._scrip_to_symbol:
                    return self._scrip_to_symbol[code]

        matched = self._lookup_name(title)
        if matched:
            return matched

        words = _normalize_company_name(title).split()
        if words:
            with self._lock:
                if words[0] in self._known_symbols:
                    return words[0]
            if 2 <= len(words[0]) <= 12 and not words[0].isdigit():
                return words[0]

        return f"BSE:{code}" if code else "GENERAL"

    def get_scrip_code(self, symbol: str) -> Optional[str]:
        """Resolve canonical NSE/BSE symbol back to its 6-digit BSE scrip code."""
        sym = (symbol or "").upper().strip()
        if not sym:
            return None
        with self._lock:
            if sym in self._symbol_to_scrip:
                return self._symbol_to_scrip[sym]
        # Try EntityRegistry acronym normalization (e.g. MTAR -> MTARTECH)
        try:
            from agent.entity_registry import get_registry
            canon = get_registry().acronyms.get(sym.lower())
            if canon:
                with self._lock:
                    return self._symbol_to_scrip.get(canon.upper())
        except Exception:
            pass
        return None

    def get_company_name(self, symbol: str) -> str:
        """Return display company name for a canonical symbol."""
        sym = (symbol or "").upper().strip()
        if not sym:
            return ""
        with self._lock:
            if sym in self._symbol_to_name:
                return self._symbol_to_name[sym]
            for norm_name, s in self._name_to_symbol.items():
                if s == sym:
                    return norm_name.title()
        return sym

    def search_symbols(self, query: str, limit: int = 12) -> List[Dict[str, str]]:
        """Autocomplete NSE/BSE listed equities by ticker prefix or company name."""
        q = (query or "").strip()
        if not q:
            return []
        q_upper = q.upper()
        q_norm = _normalize_company_name(q)

        exact_hits: List[Dict[str, str]] = []
        prefix_hits: List[Dict[str, str]] = []
        name_hits: List[Dict[str, str]] = []
        seen: set[str] = set()

        with self._lock:
            for sym in self._known_symbols:
                if sym == q_upper:
                    seen.add(sym)
                    exact_hits.append({
                        "symbol": sym,
                        "name": self._symbol_to_name.get(sym, sym),
                        "bse_scrip": self._symbol_to_scrip.get(sym, ""),
                    })
                elif sym.startswith(q_upper):
                    seen.add(sym)
                    prefix_hits.append({
                        "symbol": sym,
                        "name": self._symbol_to_name.get(sym, sym),
                        "bse_scrip": self._symbol_to_scrip.get(sym, ""),
                    })

            if q_norm and len(exact_hits) + len(prefix_hits) < limit:
                for norm_name, sym in self._name_to_symbol.items():
                    if sym in seen:
                        continue
                    if q_norm in norm_name:
                        seen.add(sym)
                        name_hits.append({
                            "symbol": sym,
                            "name": self._symbol_to_name.get(sym, norm_name.title()),
                            "bse_scrip": self._symbol_to_scrip.get(sym, ""),
                        })
                        if len(exact_hits) + len(prefix_hits) + len(name_hits) >= limit * 2:
                            break

        prefix_hits.sort(key=lambda x: x["symbol"])
        name_hits.sort(key=lambda x: x["symbol"])
        return (exact_hits + prefix_hits + name_hits)[:limit]


_resolver_instance: Optional[EquityMasterResolver] = None
_resolver_lock = threading.Lock()


def get_symbol_resolver() -> EquityMasterResolver:
    global _resolver_instance
    if _resolver_instance is None:
        with _resolver_lock:
            if _resolver_instance is None:
                _resolver_instance = EquityMasterResolver()
    return _resolver_instance
