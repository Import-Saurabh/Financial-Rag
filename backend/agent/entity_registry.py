"""
Dynamic, multi-sector Indian equity entity resolver for Financial-RAG.

Hydrates from:
  1. Local NSE/BSE Equity Master cache (`backend/data/cache/equity_master.json`,
     covering ~5,450+ equities across all sectors, BSE scrip codes, and ISINs).
  2. Local OpenKB wiki (`wiki/entities/*.md` & `wiki/summaries/*.md`) to track
     ingested documents and rich entity descriptions.
  3. Background remote API sync + live `register_entity()` on admin ingestion.
  4. Async Groq LLM semantic extraction fallback (`aresolve_entity`) validated
     against the full equity master.
"""

from __future__ import annotations

import json
import logging
import os
import re
import threading
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

log = logging.getLogger(__name__)

_LEGAL_SUFFIX_RE = re.compile(
    r"\b(?:limited|ltd|private|pvt|corp|corporation|inc|co|company|plc|llp)\b\.?",
    re.IGNORECASE,
)
_ISIN_RE = re.compile(r"\b(INE[A-Z0-9]{9})\b")
_BSE_SCRIP_RE = re.compile(r"\b(5\d{5})\b")
_UPPER_TICKER_RE = re.compile(r"\b([A-Z][A-Z0-9&-]{1,14})\b")

# Common English + financial/sector words that must never trigger single-token or
# accidental microcap ticker matches (e.g. NSE tickers RAIN, GOLD, BEST, CARE, THEINVEST).
COMMON_FINANCIAL_TOKENS: Set[str] = {
    # English articles, prepositions, pronouns, verbs, generic adjectives
    "the", "of", "and", "or", "an", "as", "is", "are", "was", "were", "be",
    "been", "being", "to", "in", "on", "at", "by", "for", "with", "from",
    "into", "during", "including", "until", "against", "among", "throughout",
    "despite", "towards", "upon", "concerning", "about", "over", "under",
    "between", "after", "before", "up", "out", "off", "all", "any", "no", "not",
    "it", "its", "this", "that", "these", "those", "what", "when", "where",
    "which", "who", "whom", "whose", "why", "how", "new", "old", "one", "two",
    "big", "top", "high", "low", "net", "key", "max", "pro", "east", "west",
    "north", "south", "future", "smart", "modern", "national", "united",
    "general", "standard", "global", "first", "prime", "magic", "focus",
    "quick", "easy", "best", "care", "star", "time", "gold", "silver", "rain",
    "green", "blue", "team", "money", "tell", "show", "give", "please",
    "explain", "compare", "analyze", "analyse", "impact", "worth", "total",
    "contract", "return", "coverage", "current", "interest", "diluted", "basic",
    "momentum", "milestone", "maiden", "dollar",
    # Corporate suffixes & generic sector/financial nouns
    "ltd", "limited", "private", "pvt", "inc", "corp", "corporation", "company",
    "technologies", "technology", "systems", "enterprises", "enterprise",
    "industries", "industry", "holdings", "holding", "group", "india", "indian",
    "services", "service", "solutions", "products", "product", "capital",
    "financial", "finance", "bank", "banking", "pharma", "pharmaceutical",
    "pharmaceuticals", "power", "energy", "infra", "infrastructure", "motors",
    "steel", "cement", "chemicals", "chemical", "textiles", "textile", "foods",
    "food", "investment", "investments", "trust", "mutual", "fund", "funds",
    "credit", "leasing", "housing", "realty", "estate", "logistics", "shipping",
    "hotels", "hotel", "healthcare", "labs", "laboratories", "paper", "sugar",
    "metals", "mining", "cables", "pipes", "plastics", "electronics",
    "engineering", "telecom", "media", "software", "consultancy", "exports",
    "imports", "trading", "manufacturing", "commercial", "industrial",
    "consumer", "retail", "solar", "wind", "oil", "gas", "petro", "petroleum",
    "life", "insurance", "securities", "asset", "assets", "management",
    # Financial query terms
    "annual", "quarterly", "report", "reports", "transcript", "concall",
    "guidance", "outlook", "revenue", "sales", "turnover", "profit", "profits",
    "loss", "ebitda", "ebit", "margin", "margins", "debt", "balance", "sheet",
    "cash", "flow", "ratio", "ratios", "growth", "capex", "earnings", "price",
    "stock", "stocks", "share", "shares", "value", "trend", "trends", "segment",
    "segments", "business", "major", "core", "overview", "discussion", "risk",
    "risks", "order", "orders", "book", "dividend", "sector", "nifty", "sensex",
    "market", "equity", "equities", "asian", "bharat", "hindustan", "tata",
    "adani", "bajaj", "mahindra", "apollo", "reliance", "birla", "godrej",
    "kotak", "icici", "hdfc",
    "defence", "defense", "tractor", "tractors", "electric", "vehicle", "vehicles",
    "compare", "comparison", "versus",
}

_UPPER_STOPWORDS: Set[str] = {
    "WHAT", "WHEN", "WHERE", "WHICH", "WHO", "WHY", "HOW", "IS", "ARE", "WAS",
    "WERE", "THE", "AND", "FOR", "WITH", "FROM", "INTO", "ABOUT", "OF", "IN",
    "ON", "AT", "TO", "BY", "OR", "AS", "VS", "AN", "IT", "US", "UK", "AI",
    "EBITDA", "EBIT", "PAT", "PBT", "OPM", "NPM", "ROE", "ROCE", "ROA", "EPS",
    "FCF", "CFO", "CFI", "CFF", "FY", "Q1", "Q2", "Q3", "Q4", "H1", "H2",
    "YOY", "QOQ", "MOM", "CAGR", "INR", "USD", "EUR", "PE", "PB", "EV", "PS",
    "NSE", "BSE", "SEBI", "RBI", "GDP", "CPI", "WPI", "IPO", "FPO", "OFS",
    "FII", "DII", "AGM", "EGM", "CSR", "ESG", "MD", "CEO", "CFO", "CTO",
    "SQL", "RAG", "PDF", "API", "LLM", "ISIN", "NIFTY", "SENSEX",
    "GOLD", "SILVER", "RAIN", "BEST", "CARE", "STAR", "TIME", "FIRST", "GLOBAL",
    "TEAM", "POWER", "TREND", "GROWTH", "VALUE", "INDIA", "BANK", "CASH",
    "FLOW", "DEBT", "GREEN", "BLUE", "PRIME", "MAGIC", "FOCUS", "QUICK", "EASY",
    "MAJOR", "SEGMENT", "BUSINESS", "PRODUCT", "PRICE", "STOCK", "SHARE",
    "WORTH", "TOTAL", "CONTRACT", "RETURN", "COVERAGE", "CURRENT", "RATIO",
    "INTEREST", "DILUTED", "BASIC", "MOMENTUM", "MILESTONE", "MAIDEN", "DOLLAR",
}

# Curated cross-sector aliases/nicknames covering all major Nifty sectors.
_DEFAULT_ACRONYMS: Dict[str, str] = {
    # Banking & Financial Services
    "hdfc": "HDFCBANK",
    "hdfcbank": "HDFCBANK",
    "icici": "ICICIBANK",
    "icicibank": "ICICIBANK",
    "sbi": "SBIN",
    "sbin": "SBIN",
    "kotak": "KOTAKBANK",
    "kotakbank": "KOTAKBANK",
    "axisbank": "AXISBANK",
    "indusind": "INDUSINDBK",
    "bajfinance": "BAJFINANCE",
    "bajajfinserv": "BAJAJFINSV",
    "jiofin": "JIOFIN",
    "lic": "LICI",
    "sbicard": "SBICARD",
    "hdfcamc": "HDFCAMC",
    "hdfclife": "HDFCLIFE",
    "hfcl": "HFCL",
    "sbilife": "SBILIFE",
    "shriramfin": "SHRIRAMFIN",
    "cholafin": "CHOLAFIN",
    # IT & Tech
    "tcs": "TCS",
    "infy": "INFY",
    "infosys": "INFY",
    "wipro": "WIPRO",
    "hcltech": "HCLTECH",
    "techm": "TECHM",
    "ltim": "LTIM",
    "ltimindtree": "LTIM",
    "persistent": "PERSISTENT",
    "coforge": "COFORGE",
    "tataelxsi": "TATAELXSI",
    # Energy, Oil & Gas, Utilities
    "ril": "RELIANCE",
    "reliance": "RELIANCE",
    "ongc": "ONGC",
    "ntpc": "NTPC",
    "powergrid": "POWERGRID",
    "coalindia": "COALINDIA",
    "bpcl": "BPCL",
    "hpcl": "HINDPETRO",
    "ioc": "IOC",
    "gail": "GAIL",
    "tatapower": "TATAPOWER",
    "adaniensol": "ADANIENSOL",
    "adanigreen": "ADANIGREEN",
    # Telecom & New-Age Consumer Tech
    "airtel": "BHARTIARTL",
    "bhartiartl": "BHARTIARTL",
    "zomato": "ETERNAL",
    "eternal": "ETERNAL",
    "paytm": "PAYTM",
    "nykaa": "NYKAA",
    "dmart": "DMART",
    "trent": "TRENT",
    "indigo": "INDIGO",
    # FMCG & Consumer Durables
    "itc": "ITC",
    "hul": "HINDUNILVR",
    "hindunilvr": "HINDUNILVR",
    "nestleind": "NESTLEIND",
    "britannia": "BRITANNIA",
    "tataconsum": "TATACONSUM",
    "dabur": "DABUR",
    "marico": "MARICO",
    "godrejcp": "GODREJCP",
    "titan": "TITAN",
    "asianpaint": "ASIANPAINT",
    "asianpaints": "ASIANPAINT",
    "pidilitind": "PIDILITIND",
    "havells": "HAVELLS",
    "polycab": "POLYCAB",
    # Auto & Auto Ancillaries
    "maruti": "MARUTI",
    "tatamotors": "TMPV",
    "tmcv": "TMCV",
    "tmpv": "TMPV",
    "m&m": "M&M",
    "mahindra": "M&M",
    "eichermot": "EICHERMOT",
    "heromotoco": "HEROMOTOCO",
    "bajajauto": "BAJAJ-AUTO",
    "tvsmotor": "TVSMOTOR",
    "tvs": "TVSMOTOR",
    "motherson": "MOTHERSON",
    "bharatforg": "BHARATFORG",
    # Pharma & Healthcare
    "sunpharma": "SUNPHARMA",
    "cipla": "CIPLA",
    "drreddy": "DRREDDY",
    "divislab": "DIVISLAB",
    "lupin": "LUPIN",
    "aurobindo": "AUROPHARMA",
    "biocon": "BIOCON",
    "apollohosp": "APOLLOHOSP",
    "maxhealth": "MAXHEALTH",
    # Metals, Cement & Chemicals
    "tatasteel": "TATASTEEL",
    "jswsteel": "JSWSTEEL",
    "hindalco": "HINDALCO",
    "vedl": "VEDL",
    "vedanta": "VEDL",
    "ultratech": "ULTRACEMCO",
    "ultracemco": "ULTRACEMCO",
    "ambujacem": "AMBUJACEM",
    "shreecem": "SHREECEM",
    "grasim": "GRASIM",
    "srf": "SRF",
    "piind": "PIIND",
    "deepakntr": "DEEPAKNTR",
    "upl": "UPL",
    # Industrials, Capital Goods, Infra & Defence
    "l&t": "LT",
    "lt": "LT",
    "siemens": "SIEMENS",
    "abb": "ABB",
    "cumminsind": "CUMMINSIND",
    "adaniports": "ADANIPORTS",
    "adanient": "ADANIENT",
    "bhel": "BHEL",
    "hal": "HAL",
    "bel": "BEL",
    "ams": "APOLLO",
    "mtar": "MTARTECH",
    "mtartech": "MTARTECH",
    "solarinds": "SOLARINDS",
    "mazdock": "MAZDOCK",
    "bdl": "BDL",
    "cochinship": "COCHINSHIP",
    "datapattns": "DATAPATTNS",
    "paras": "PARAS",
}

_MULTIWORD_ALIASES: Dict[str, str] = {
    "hdfc bank": "HDFCBANK",
    "icici bank": "ICICIBANK",
    "state bank of india": "SBIN",
    "kotak mahindra": "KOTAKBANK",
    "kotak mahindra bank": "KOTAKBANK",
    "axis bank": "AXISBANK",
    "bajaj finance": "BAJFINANCE",
    "bajaj finserv": "BAJAJFINSV",
    "bajaj auto": "BAJAJ-AUTO",
    "tata consultancy": "TCS",
    "tata consultancy services": "TCS",
    "tata motors": "TMPV",
    "tata steel": "TATASTEEL",
    "tata power": "TATAPOWER",
    "tata consumer": "TATACONSUM",
    "tata elxsi": "TATAELXSI",
    "reliance industries": "RELIANCE",
    "bharti airtel": "BHARTIARTL",
    "hindustan unilever": "HINDUNILVR",
    "asian paints": "ASIANPAINT",
    "maruti suzuki": "MARUTI",
    "mahindra mahindra": "M&M",
    "mahindra and mahindra": "M&M",
    "tvs motor": "TVSMOTOR",
    "tvs motors": "TVSMOTOR",
    "sun pharma": "SUNPHARMA",
    "sun pharmaceutical": "SUNPHARMA",
    "dr reddy": "DRREDDY",
    "dr reddys": "DRREDDY",
    "dr reddys laboratories": "DRREDDY",
    "ultratech cement": "ULTRACEMCO",
    "larsen toubro": "LT",
    "larsen and toubro": "LT",
    "coal india": "COALINDIA",
    "adani ports": "ADANIPORTS",
    "adani enterprises": "ADANIENT",
    "avenue supermarts": "DMART",
    "apollo hospitals": "APOLLOHOSP",
    "apollo tyres": "APOLLOTYRE",
    "apollo pipes": "APOLLOPIPE",
    "apl apollo": "APLAPOLLO",
    "apollo micro": "APOLLO",
    "apollo micro systems": "APOLLO",
    "hindustan aeronautics": "HAL",
    "bharat electronics": "BEL",
    "mtar technologies": "MTARTECH",
    "solar industries": "SOLARINDS",
    "solar industries india": "SOLARINDS",
    "data patterns": "DATAPATTNS",
    "paras defence": "PARAS",
    "paras defense": "PARAS",
    "paras defence and space": "PARAS",
    "mazagon dock": "MAZDOCK",
    "cochin shipyard": "COCHINSHIP",
    "bharat dynamics": "BDL",
}


class EntityRegistry:
    """Thread-safe, multi-sector Indian equity entity resolver."""

    _instance = None
    _lock = threading.Lock()

    def __new__(cls) -> "EntityRegistry":
        with cls._lock:
            if cls._instance is None:
                cls._instance = super().__new__(cls)
                cls._instance._init_state()
            return cls._instance

    def _init_state(self) -> None:
        self.entities: Dict[str, Dict[str, Any]] = {}
        self.wiki_symbols: Set[str] = set()
        self.last_update = 0.0
        self.ttl = 30 * 60
        self._update_lock = threading.RLock()

        # Inverted & exact indices for O(1) resolution across 5,450+ equities
        self._phrase_to_symbol: Dict[str, str] = {}
        self._ambiguous_phrases: Set[str] = set()
        self._token_to_symbols: Dict[str, Set[str]] = {}
        self._scrip_to_symbol: Dict[str, str] = {}
        self._isin_to_symbol: Dict[str, str] = {}

        backend_dir = Path(__file__).resolve().parent.parent
        self.wiki_summaries_path = str(backend_dir / "data" / "openkb_wiki" / "wiki" / "summaries")
        self.equity_master_path = backend_dir / "data" / "cache" / "equity_master.json"

        try:
            from config.settings import FINRAG_API_BASE, GROQ_API_KEY
        except ImportError:
            FINRAG_API_BASE = "https://zhwbvtkibdyhjy42gubo3qbsxq0pifuv.lambda-url.ap-south-1.on.aws"
            GROQ_API_KEY = os.getenv("GROQ_API_KEY", "")

        self.api_url = f"{FINRAG_API_BASE.rstrip('/')}/api/v1/stocks"
        self.groq_api_key = GROQ_API_KEY
        self.acronyms: Dict[str, str] = dict(_DEFAULT_ACRONYMS)

        # Seed multi-word aliases first (highest priority, unambiguous)
        for phrase, sym in _MULTIWORD_ALIASES.items():
            self._phrase_to_symbol[self._normalize_phrase(phrase)] = sym

        # 1. Hydrate full multi-sector NSE/BSE universe from disk cache (<40ms)
        self._load_equity_master()

        # 2. Scan PageIndex summary docs (marks ingested wiki_symbols)
        self._scan_wiki_summaries()

        # 3. Non-blocking remote refresh
        threading.Thread(target=self._fetch_api, daemon=True).start()

    @staticmethod
    def _normalize_text(text: str) -> str:
        """Lowercase alphanumeric-with-spaces normalization."""
        return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9]+", " ", (text or "").lower())).strip()

    @classmethod
    def _normalize_phrase(cls, text: str) -> str:
        """Normalize company phrase with legal suffixes stripped."""
        stripped = _LEGAL_SUFFIX_RE.sub(" ", text or "")
        return cls._normalize_text(stripped)

    @classmethod
    def _tokenize(cls, text: str) -> List[str]:
        return [w for w in cls._normalize_text(text).split() if len(w) >= 2]

    def _register_phrase(self, phrase: str, ticker: str, *, overwrite: bool = False) -> None:
        if not phrase:
            return
        if overwrite:
            self._phrase_to_symbol[phrase] = ticker
            self._ambiguous_phrases.discard(phrase)
            return
        if phrase in self._ambiguous_phrases:
            return
        existing = self._phrase_to_symbol.get(phrase)
        if existing is None:
            self._phrase_to_symbol[phrase] = ticker
        elif existing != ticker:
            # Keep curated multiword aliases intact; otherwise mark phrase ambiguous
            if phrase not in _MULTIWORD_ALIASES:
                self._phrase_to_symbol.pop(phrase, None)
                self._ambiguous_phrases.add(phrase)

    def _add_entity(
        self,
        ticker: str,
        name: str,
        description: str = "",
        *,
        from_wiki: bool = False,
        overwrite_name: bool = True,
    ) -> None:
        ticker = (ticker or "").strip().upper()
        if not ticker:
            return

        if from_wiki:
            self.wiki_symbols.add(ticker)

        existing = self.entities.get(ticker)
        clean_name = (name or "").strip() or ticker
        if existing and not overwrite_name and existing["name"] != ticker:
            clean_name = existing["name"]

        norm_name = self._normalize_phrase(clean_name) or self._normalize_text(clean_name)
        tokens = set(self._tokenize(norm_name)) - COMMON_FINANCIAL_TOKENS

        self.entities[ticker] = {
            "symbol": ticker,
            "name": clean_name,
            "norm_name": norm_name,
            "tokens": tokens,
            "description": (description or (existing["description"] if existing else "")).strip(),
        }

        if norm_name:
            self._register_phrase(norm_name, ticker)
            # Also allow trailing "india"-stripped match if unambiguous (e.g. "solar industries")
            if norm_name.endswith(" india"):
                short_name = re.sub(r"\s+(?:of|and|in|for)$", "", norm_name[: -len(" india")].strip()).strip()
                non_stop = [w for w in short_name.split() if w not in COMMON_FINANCIAL_TOKENS]
                if len(short_name.split()) >= 2 and non_stop:
                    self._register_phrase(short_name, ticker)

        for tok in tokens:
            self._token_to_symbols.setdefault(tok, set()).add(ticker)

    def _load_equity_master(self) -> None:
        if not self.equity_master_path.exists():
            return
        try:
            with open(self.equity_master_path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
        except Exception as exc:
            log.warning(f"[EntityRegistry] Could not load equity_master.json: {exc}")
            return

        self._scrip_to_symbol = {
            str(k).strip(): str(v).strip().upper()
            for k, v in (data.get("scrip_to_symbol") or {}).items()
            if k and v
        }
        self._isin_to_symbol = {
            str(k).strip().upper(): str(v).strip().upper()
            for k, v in (data.get("isin_to_symbol") or {}).items()
            if k and v
        }

        name_to_sym = data.get("name_to_symbol") or {}
        sym_to_best_name: Dict[str, str] = {}
        for raw_name, raw_sym in name_to_sym.items():
            sym = str(raw_sym).strip().upper()
            pretty = " ".join(w.capitalize() for w in str(raw_name).split())
            if sym and (sym not in sym_to_best_name or len(pretty) > len(sym_to_best_name[sym])):
                sym_to_best_name[sym] = pretty

        for raw_name, raw_sym in name_to_sym.items():
            sym = str(raw_sym).strip().upper()
            pretty = sym_to_best_name.get(sym, sym)
            self._add_entity(sym, pretty, overwrite_name=False)

        for raw_sym in data.get("known_symbols") or ():
            sym = str(raw_sym).strip().upper()
            if sym and sym not in self.entities:
                self._add_entity(sym, sym, overwrite_name=False)

        log.info(
            f"[EntityRegistry] Loaded {len(self.entities)} multi-sector equities "
            f"({len(self._scrip_to_symbol)} BSE scrips)"
        )

    def _fetch_api(self) -> None:
        try:
            req = urllib.request.Request(self.api_url, headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=2.0) as response:
                payload = json.loads(response.read().decode())
                items = payload.get("data", []) if isinstance(payload, dict) else payload
                if isinstance(items, list):
                    with self._update_lock:
                        for item in items:
                            symbol = item.get("symbol")
                            name = item.get("name") or symbol
                            if symbol:
                                self._add_entity(symbol, name, overwrite_name=False)
            log.info(f"[EntityRegistry] Synced {len(self.entities)} entities from remote API.")
        except Exception as e:
            log.debug(f"[EntityRegistry] Background API sync note: {e}")

    def register_entity(self, symbol: str, name: str = "") -> None:
        """Register a symbol/company immediately (e.g. after live admin ingestion)."""
        sym = (symbol or "").strip().upper()
        if not sym or sym in ("GENERAL", "UNKNOWN"):
            return
        with self._update_lock:
            self._add_entity(sym, name or sym, from_wiki=True, overwrite_name=bool(name))

    def _scan_wiki_summaries(self) -> None:
        """Register any [SYMBOL: XYZ] headers from wiki/summaries/*.md."""
        if not os.path.exists(self.wiki_summaries_path):
            return
        for file in os.listdir(self.wiki_summaries_path):
            if not file.endswith(".md"):
                continue
            path = os.path.join(self.wiki_summaries_path, file)
            try:
                with open(path, "r", encoding="utf-8", errors="ignore") as f:
                    head = f.read(800)
                m = re.search(r"\[SYMBOL:\s*([A-Za-z0-9_-]+)\]", head)
                sym = m.group(1).upper() if m else None
                if not sym:
                    m_pref = re.match(r"^([A-Z0-9&\-]{2,15})_", file)
                    if m_pref:
                        sym = m_pref.group(1).upper()
                if sym and sym not in ("GENERAL", "UNKNOWN"):
                    self._add_entity(sym, sym, from_wiki=True, overwrite_name=False)
            except Exception as e:
                log.debug(f"[EntityRegistry] Error reading wiki summary {file}: {e}")

    def _display_name(self, sym: str) -> str:
        ent = self.entities.get(sym)
        return ent["name"] if ent else sym

    def _fuzzy_resolve(self, query: str) -> Optional[Tuple[str, str]]:
        if not query or not query.strip():
            return None

        with self._update_lock:
            # Stage 0: Exact ISIN or BSE scrip code
            m_isin = _ISIN_RE.search(query.upper())
            if m_isin:
                sym = self._isin_to_symbol.get(m_isin.group(1))
                if sym:
                    return sym, self._display_name(sym)

            m_scrip = _BSE_SCRIP_RE.search(query)
            if m_scrip:
                sym = self._scrip_to_symbol.get(m_scrip.group(1))
                if sym:
                    return sym, self._display_name(sym)

            # Stage 1: Longest multi-word phrase lookup across 5,450+ names + aliases
            norm_phrase = self._normalize_phrase(query)
            words = norm_phrase.split()
            if len(words) >= 2:
                max_n = min(6, len(words))
                for n in range(max_n, 1, -1):
                    for i in range(0, len(words) - n + 1):
                        gram = " ".join(words[i : i + n])
                        sym = self._phrase_to_symbol.get(gram)
                        if sym:
                            return sym, self._display_name(sym)

            # Stage 2: Explicit uppercase ticker in raw query (e.g. HDFCBANK, TCS, SOLARINDS, M&M)
            for cand in _UPPER_TICKER_RE.findall(query):
                if cand in _UPPER_STOPWORDS:
                    continue
                if cand.lower() in self.acronyms:
                    sym = self.acronyms[cand.lower()]
                    return sym, self._display_name(sym)
                if cand in self.entities:
                    return cand, self._display_name(cand)

            # Stage 3: Curated multi-sector acronyms & unambiguous single-token tickers
            q_raw_tokens = set(re.findall(r"[a-z0-9&-]+", query.lower()))
            for tok in re.findall(r"[a-z0-9&-]+", query.lower()):
                if tok in self.acronyms:
                    sym = self.acronyms[tok]
                    return sym, self._display_name(sym)

            q_tokens = set(self._tokenize(query)) - COMMON_FINANCIAL_TOKENS
            for tok in q_tokens:
                if len(tok) >= 5 and tok.upper() in self.entities:
                    sym = tok.upper()
                    return sym, self._display_name(sym)

            # Stage 4: Inverted-index multi-token overlap across all 5,450+ equities
            if not q_tokens:
                return None

            candidate_hits: Dict[str, int] = {}
            for tok in q_tokens:
                for sym in self._token_to_symbols.get(tok, ()):
                    candidate_hits[sym] = candidate_hits.get(sym, 0) + 1

            best_sym: Optional[str] = None
            best_rank: Tuple[int, float, int, int] = (0, 0.0, 0, -999)

            for sym, hits in candidate_hits.items():
                ent = self.entities[sym]
                ent_tokens = ent["tokens"]
                if not ent_tokens:
                    continue
                coverage = hits / len(ent_tokens)

                # Guard against 1-word false matches on large multi-word company names
                if hits == 1:
                    matched_tok = next(iter(ent_tokens & q_tokens))
                    if len(ent_tokens) > 1 or len(matched_tok) < 5:
                        continue
                elif coverage < 0.5:
                    continue

                rank = (
                    hits,
                    round(coverage, 4),
                    1 if sym in self.wiki_symbols else 0,
                    -len(ent_tokens),
                )
                if rank > best_rank:
                    best_rank = rank
                    best_sym = sym

            if best_sym:
                return best_sym, self._display_name(best_sym)

            # Last check: unambiguous single-token acronym in raw tokens (e.g. "m&m", "l&t")
            for tok in q_raw_tokens:
                if tok in self.acronyms:
                    sym = self.acronyms[tok]
                    return sym, self._display_name(sym)

        return None

    def _canonicalize_llm_result(self, sym: Optional[str], company: Optional[str]) -> Optional[Tuple[str, str]]:
        if sym and sym.upper() != "NULL":
            clean_sym = sym.strip().upper()
            if clean_sym.lower() in self.acronyms:
                canon = self.acronyms[clean_sym.lower()]
                return canon, self._display_name(canon)
            if clean_sym in self.entities:
                return clean_sym, self._display_name(clean_sym)

        if company and company.upper() != "NULL":
            resolved = self._fuzzy_resolve(company)
            if resolved:
                return resolved

        if sym and sym.upper() != "NULL":
            clean_sym = sym.strip().upper()
            return clean_sym, (company or clean_sym)
        return None

    def _resolve_all_fuzzy(self, query: str, max_entities: int = 5) -> List[Tuple[str, str]]:
        """Extract all distinct company entities mentioned in a query in left-to-right order."""
        if not query or not query.strip():
            return []

        hits: List[Tuple[int, str, str]] = []
        consumed_spans: List[Tuple[int, int]] = []

        def _overlaps(s: int, e: int) -> bool:
            return any(not (e <= cs or s >= ce) for cs, ce in consumed_spans)

        def _record(pos: int, end: int, sym: str) -> None:
            hits.append((pos, sym, self._display_name(sym)))
            consumed_spans.append((pos, end))

        with self._update_lock:
            # 0. ISIN & BSE scrip codes
            for m in _ISIN_RE.finditer(query.upper()):
                sym = self._isin_to_symbol.get(m.group(1))
                if sym:
                    _record(m.start(), m.end(), sym)

            for m in _BSE_SCRIP_RE.finditer(query):
                sym = self._scrip_to_symbol.get(m.group(1))
                if sym:
                    _record(m.start(), m.end(), sym)

            # 1. Longest non-overlapping multi-word phrases with character spans
            word_spans: List[Tuple[str, int, int]] = []
            for m in re.finditer(r"[A-Za-z0-9]+", query):
                w = m.group(0).lower()
                if _LEGAL_SUFFIX_RE.fullmatch(w):
                    continue
                word_spans.append((w, m.start(), m.end()))

            consumed_word_idxs: Set[int] = set()
            if len(word_spans) >= 2:
                max_n = min(6, len(word_spans))
                for n in range(max_n, 1, -1):
                    for i in range(0, len(word_spans) - n + 1):
                        if any((i + k) in consumed_word_idxs for k in range(n)):
                            continue
                        gram = " ".join(word_spans[i + k][0] for k in range(n))
                        sym = self._phrase_to_symbol.get(gram)
                        if sym:
                            s_pos = word_spans[i][1]
                            e_pos = word_spans[i + n - 1][2]
                            if not _overlaps(s_pos, e_pos):
                                _record(s_pos, e_pos, sym)
                                consumed_word_idxs.update(range(i, i + n))

            # 2. Explicit uppercase tickers & &-tickers (e.g., M&M, L&T, HAL, BEL)
            for m in _UPPER_TICKER_RE.finditer(query):
                if _overlaps(m.start(), m.end()):
                    continue
                cand = m.group(0)
                if cand in _UPPER_STOPWORDS:
                    continue
                if cand.lower() in self.acronyms:
                    _record(m.start(), m.end(), self.acronyms[cand.lower()])
                elif cand in self.entities:
                    _record(m.start(), m.end(), cand)

            # 3. Single-token acronyms & exact >=5-char tickers
            for m in re.finditer(r"[A-Za-z0-9&-]+", query):
                if _overlaps(m.start(), m.end()):
                    continue
                raw_tok = m.group(0)
                tok = raw_tok.lower()
                if tok in self.acronyms:
                    _record(m.start(), m.end(), self.acronyms[tok])
                elif (
                    len(tok) >= 5
                    and tok.upper() in self.entities
                    and tok not in COMMON_FINANCIAL_TOKENS
                    and "etf" not in self.entities[tok.upper()]["tokens"]
                    and (
                        raw_tok.isupper()
                        or tok.upper() in self.wiki_symbols
                        or len(self.entities[tok.upper()]["tokens"]) == 1
                    )
                ):
                    _record(m.start(), m.end(), tok.upper())

            # 4. Clause-level fuzzy fallback for multi-company comparisons (e.g. "A vs B")
            clause_splits = list(
                re.finditer(r"(?:^|(?:\b(?:vs\.?|versus|compared\s+(?:with|to)|and|or|with)\b|[,;]))", query, re.I)
            )
            if len(clause_splits) > 1 or not hits:
                boundaries = [m.end() for m in clause_splits] + [len(query)]
                starts = [0] + [m.end() for m in clause_splits[1:]]
                for cs, ce in zip(starts, boundaries):
                    clause = query[cs:ce].strip()
                    if not clause or any(cs <= p < ce for p, _, _ in hits):
                        continue
                    sub_res = self._fuzzy_resolve(clause)
                    if sub_res:
                        hits.append((cs, sub_res[0], sub_res[1]))

        hits.sort(key=lambda item: item[0])
        deduped: List[Tuple[str, str]] = []
        seen_syms: Set[str] = set()
        for _, sym, name in hits:
            if sym not in seen_syms:
                seen_syms.add(sym)
                deduped.append((sym, name))
                if len(deduped) >= max_entities:
                    break
        return deduped

    async def aresolve(self, query: str) -> Optional[Tuple[str, str]]:
        """Resolve entity deterministically first (<1ms), falling back to Groq LLM."""
        res = self._fuzzy_resolve(query)
        if res:
            return res

        if self.groq_api_key:
            try:
                from groq import AsyncGroq

                client = AsyncGroq(api_key=self.groq_api_key)
                prompt = (
                    f"User query: '{query}'\n"
                    "Identify the Indian listed company (NSE/BSE) referenced in this query, if any.\n"
                    'Respond ONLY with valid JSON: {"symbol": "NSE_TICKER_OR_NULL", "company": "FULL_NAME_OR_NULL"}'
                )
                resp = await client.chat.completions.create(
                    model="openai/gpt-oss-20b",
                    messages=[
                        {
                            "role": "system",
                            "content": "You are a financial entity resolver for Indian equities across all sectors. Return strict JSON only.",
                        },
                        {"role": "user", "content": prompt},
                    ],
                    temperature=0.0,
                    max_tokens=60,
                )
                raw_text = (resp.choices[0].message.content or "").strip()
                raw_text = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw_text)
                parsed = json.loads(raw_text)
                canon = self._canonicalize_llm_result(parsed.get("symbol"), parsed.get("company"))
                if canon:
                    return canon
            except Exception as e:
                log.debug(f"[EntityRegistry] LLM fallback note: {e}")

        return None

    async def aresolve_all(self, query: str, max_entities: int = 5) -> List[Tuple[str, str]]:
        """Asynchronously resolve all companies mentioned in a query, with LLM fallback if none found."""
        found = self._resolve_all_fuzzy(query, max_entities=max_entities)
        if found:
            return found

        if self.groq_api_key:
            try:
                from groq import AsyncGroq

                client = AsyncGroq(api_key=self.groq_api_key)
                prompt = (
                    f"User query: '{query}'\n"
                    "Identify ALL Indian listed companies (NSE/BSE) referenced in this query, if any.\n"
                    'Respond ONLY with valid JSON: {"entities": [{"symbol": "NSE_TICKER", "company": "FULL_NAME"}]}'
                )
                resp = await client.chat.completions.create(
                    model="openai/gpt-oss-20b",
                    messages=[
                        {
                            "role": "system",
                            "content": "You are a financial entity resolver for Indian equities across all sectors. Return strict JSON only.",
                        },
                        {"role": "user", "content": prompt},
                    ],
                    temperature=0.0,
                    max_tokens=160,
                )
                raw_text = (resp.choices[0].message.content or "").strip()
                raw_text = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw_text)
                parsed = json.loads(raw_text)
                out: List[Tuple[str, str]] = []
                seen: Set[str] = set()
                for item in parsed.get("entities") or []:
                    if not isinstance(item, dict):
                        continue
                    canon = self._canonicalize_llm_result(item.get("symbol"), item.get("company"))
                    if canon and canon[0] not in seen:
                        seen.add(canon[0])
                        out.append(canon)
                        if len(out) >= max_entities:
                            break
                if out:
                    return out
            except Exception as e:
                log.debug(f"[EntityRegistry] Multi-entity LLM fallback note: {e}")

        return []

    def resolve_all(self, query: str, max_entities: int = 5) -> List[Tuple[str, str]]:
        """Synchronous wrapper for multi-entity resolution."""
        return self._resolve_all_fuzzy(query, max_entities=max_entities)

    def resolve(self, query: str) -> Optional[Tuple[str, str]]:
        """Synchronous wrapper for entity resolution."""
        return self._fuzzy_resolve(query)


# Singleton instance
_registry = EntityRegistry()


def get_registry() -> EntityRegistry:
    """Return the process-wide EntityRegistry singleton."""
    return _registry


def resolve_entity(query: str) -> Optional[Tuple[str, str]]:
    """Returns (ticker, company_name) or None."""
    return _registry.resolve(query)


def resolve_entities(query: str, max_entities: int = 5) -> List[Tuple[str, str]]:
    """Returns [(ticker, company_name), ...] for all companies referenced in query."""
    return _registry.resolve_all(query, max_entities=max_entities)


def register_entity(symbol: str, name: str = "") -> None:
    """Register a symbol in the process-wide EntityRegistry."""
    _registry.register_entity(symbol, name)


async def aresolve_entity(query: str) -> Optional[Tuple[str, str]]:
    """Asynchronously resolves (ticker, company_name) or None with LLM fallback."""
    return await _registry.aresolve(query)


async def aresolve_entities(query: str, max_entities: int = 5) -> List[Tuple[str, str]]:
    """Asynchronously resolves all [(ticker, company_name), ...] referenced in query."""
    return await _registry.aresolve_all(query, max_entities=max_entities)
