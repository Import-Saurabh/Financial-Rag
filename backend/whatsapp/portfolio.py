"""
backend/whatsapp/portfolio.py — WhatsApp-Only User Portfolio Management
Allows WhatsApp subscribers to create/delete portfolios, add/accumulate/update
stock entries, remove/sell stocks, view live valuations, and trigger RAG reviews.
Persists to MySQL `nifty_rag_users` (`whatsapp_portfolios` / `whatsapp_portfolio_holdings`)
when available, with seamless JSON fallback (`backend/data/whatsapp_portfolios.json`).
"""

from __future__ import annotations

import concurrent.futures
import json
import logging
import re
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

log = logging.getLogger(__name__)

DATA_DIR = Path(__file__).resolve().parent.parent / "data"
WA_PORTFOLIO_FILE = DATA_DIR / "whatsapp_portfolios.json"

_QUOTE_CACHE: Dict[str, Tuple[float, Optional[float]]] = {}
_QUOTE_LOCK = threading.Lock()
_QUOTE_TTL_SEC = 60.0


def _fetch_single_quote(symbol: str, exchange: str = "NSE") -> Optional[float]:
    key = f"{symbol.upper()}:{exchange.upper()}"
    with _QUOTE_LOCK:
        cached = _QUOTE_CACHE.get(key)
        if cached and (time.time() - cached[0]) < _QUOTE_TTL_SEC:
            return cached[1]

    price: Optional[float] = None
    try:
        import yfinance as yf

        suffix = ".BO" if exchange.upper() == "BSE" else ".NS"
        ticker = yf.Ticker(f"{symbol.upper()}{suffix}")
        fast = getattr(ticker, "fast_info", None)
        if fast is not None:
            last_p = getattr(fast, "last_price", None) or (
                fast.get("lastPrice") if isinstance(fast, dict) else None
            )
            if last_p:
                price = round(float(last_p), 2)
    except Exception:
        price = None

    with _QUOTE_LOCK:
        _QUOTE_CACHE[key] = (time.time(), price)
    return price


def _format_inr(val: Optional[float]) -> str:
    if val is None:
        return "N/A"
    return f"₹{val:,.2f}"


class WhatsAppPortfolioManager:
    def __init__(self, portfolio_file: Path = WA_PORTFOLIO_FILE):
        self.portfolio_file = portfolio_file
        self._lock = threading.Lock()
        self._ensure_storage()

    def _ensure_storage(self) -> None:
        self.portfolio_file.parent.mkdir(parents=True, exist_ok=True)
        if not self.portfolio_file.exists():
            with open(self.portfolio_file, "w", encoding="utf-8") as f:
                json.dump({}, f)

    @staticmethod
    def _clean_phone(phone: str) -> str:
        return phone.strip().replace("+", "").replace(" ", "").replace("-", "")

    def _load_json(self) -> Dict[str, List[Dict[str, Any]]]:
        try:
            if not self.portfolio_file.exists():
                return {}
            with open(self.portfolio_file, "r", encoding="utf-8") as f:
                data = json.load(f)
                return data if isinstance(data, dict) else {}
        except Exception as exc:
            log.warning(f"[wa-portfolio] Failed loading JSON: {exc}")
            return {}

    def _save_json(self, data: Dict[str, List[Dict[str, Any]]]) -> None:
        try:
            self.portfolio_file.parent.mkdir(parents=True, exist_ok=True)
            with open(self.portfolio_file, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=2)
        except Exception as exc:
            log.error(f"[wa-portfolio] Failed saving JSON: {exc}")

    def _resolve_symbol(self, raw_token: str) -> str:
        tok = raw_token.strip().strip(",")
        if not tok:
            return ""
        try:
            from alerts.symbol_resolver import get_symbol_resolver

            resolved = get_symbol_resolver().resolve(tok)
            if resolved:
                return resolved.upper()[:24]
        except Exception:
            pass
        return re.sub(r"[^A-Za-z0-9._-]", "", tok).upper()[:24]

    def _get_company_name(self, symbol: str) -> str:
        try:
            from alerts.symbol_resolver import get_symbol_resolver

            return get_symbol_resolver().get_company_name(symbol)
        except Exception:
            return symbol

    # ------------------------------------------------------------------
    # CRUD Persistence (MySQL + JSON fallback)
    # ------------------------------------------------------------------

    def list_portfolios(self, phone: str, include_quotes: bool = True) -> List[Dict[str, Any]]:
        phone_key = self._clean_phone(phone)
        portfolios: Optional[List[Dict[str, Any]]] = None
        try:
            from db import user_db

            if user_db.is_mysql_available():
                portfolios = user_db.list_whatsapp_portfolios(phone_key)
        except Exception as exc:
            log.debug(f"[wa-portfolio] MySQL list fallback: {exc}")

        if portfolios is None:
            with self._lock:
                data = self._load_json()
                portfolios = data.get(phone_key, [])

        return self._enrich_portfolios(portfolios, include_quotes=include_quotes)

    def _enrich_portfolios(
        self, portfolios: List[Dict[str, Any]], include_quotes: bool = True
    ) -> List[Dict[str, Any]]:
        unique_pairs = {
            (
                h.get("symbol", "").upper(),
                "BSE" if str(h.get("exchange", "NSE")).upper() == "BSE" else "NSE",
            )
            for p in portfolios
            for h in p.get("holdings", [])
            if h.get("symbol")
        }

        quotes: Dict[Tuple[str, str], Optional[float]] = {}
        if include_quotes and unique_pairs:
            with concurrent.futures.ThreadPoolExecutor(
                max_workers=min(6, len(unique_pairs))
            ) as pool:
                fut_map = {
                    pool.submit(_fetch_single_quote, sym, exch): (sym, exch)
                    for sym, exch in unique_pairs
                }
                for fut, pair in fut_map.items():
                    try:
                        quotes[pair] = fut.result(timeout=3.0)
                    except Exception:
                        quotes[pair] = None

        enriched_list: List[Dict[str, Any]] = []
        for pf in portfolios:
            total_invested = 0.0
            total_current = 0.0
            priced_count = 0
            enriched_holdings = []

            for h in pf.get("holdings", []):
                sym = str(h.get("symbol", "")).upper().strip()
                if not sym:
                    continue
                exch = "BSE" if str(h.get("exchange", "NSE")).upper() == "BSE" else "NSE"
                qty = float(h.get("quantity", 0) or 0)
                avg_price = float(h.get("avg_buy_price", 0) or 0)
                invested = round(qty * avg_price, 2)
                total_invested += invested

                ltp = quotes.get((sym, exch)) if include_quotes else None
                cur_val: Optional[float] = None
                pnl: Optional[float] = None
                pnl_pct: Optional[float] = None
                if ltp is not None:
                    cur_val = round(qty * ltp, 2)
                    pnl = round(cur_val - invested, 2)
                    pnl_pct = round((pnl / invested) * 100, 2) if invested > 0 else 0.0
                    total_current += cur_val
                    priced_count += 1

                enriched_holdings.append({
                    **h,
                    "symbol": sym,
                    "exchange": exch,
                    "company_name": self._get_company_name(sym),
                    "quantity": round(qty, 4),
                    "avg_buy_price": round(avg_price, 2),
                    "invested_value": invested,
                    "current_price": ltp,
                    "current_value": cur_val,
                    "pnl": pnl,
                    "pnl_pct": pnl_pct,
                })

            pf_pnl = (
                round(total_current - total_invested, 2)
                if (enriched_holdings and priced_count == len(enriched_holdings))
                else None
            )
            pf_pnl_pct = (
                round((pf_pnl / total_invested) * 100, 2)
                if (pf_pnl is not None and total_invested > 0)
                else None
            )

            enriched_list.append({
                "id": pf.get("id"),
                "name": pf.get("name", "Primary Portfolio"),
                "description": pf.get("description", ""),
                "is_default": bool(pf.get("is_default", False)),
                "holdings_count": len(enriched_holdings),
                "total_invested": round(total_invested, 2),
                "total_current_value": round(total_current, 2)
                if (enriched_holdings and priced_count == len(enriched_holdings))
                else None,
                "total_pnl": pf_pnl,
                "total_pnl_pct": pf_pnl_pct,
                "holdings": enriched_holdings,
            })
        return enriched_list

    def create_portfolio(
        self, phone: str, name: str, description: str = "", is_default: bool = False
    ) -> Tuple[bool, str, Optional[Dict[str, Any]]]:
        phone_key = self._clean_phone(phone)
        clean_name = name.strip()[:120]
        if not clean_name:
            return False, "Please provide a portfolio name. Example: `create portfolio Defence`", None

        pid = f"pf_{uuid.uuid4().hex[:12]}"
        try:
            from db import user_db

            if user_db.is_mysql_available():
                created = user_db.create_whatsapp_portfolio(
                    phone_key, pid, clean_name, description=description, is_default=is_default
                )
                return (
                    True,
                    f"✅ Created portfolio *{created['name']}*.\nAdd stocks anytime with:\n`buy HAL 10 @ 4250 in {created['name']}`",
                    created,
                )
        except ValueError as exc:
            return False, f"⚠️ {exc}", None
        except Exception as exc:
            log.debug(f"[wa-portfolio] MySQL create fallback: {exc}")

        with self._lock:
            data = self._load_json()
            plist = data.setdefault(phone_key, [])
            if any(p.get("name", "").lower() == clean_name.lower() for p in plist):
                return False, f"⚠️ Portfolio *{clean_name}* already exists.", None

            now_ms = int(time.time() * 1000)
            created = {
                "id": pid,
                "name": clean_name,
                "description": description.strip()[:255],
                "is_default": is_default or len(plist) == 0,
                "holdings": [],
                "createdAt": now_ms,
                "updatedAt": now_ms,
            }
            plist.append(created)
            self._save_json(data)

        return (
            True,
            f"✅ Created portfolio *{clean_name}*.\nAdd stocks anytime with:\n`buy HAL 10 @ 4250 in {clean_name}`",
            created,
        )

    def _find_portfolio(
        self, portfolios: List[Dict[str, Any]], portfolio_name: Optional[str] = None
    ) -> Optional[Dict[str, Any]]:
        if not portfolios:
            return None
        if portfolio_name:
            target_lower = portfolio_name.strip().lower()
            for p in portfolios:
                if p.get("name", "").strip().lower() == target_lower:
                    return p
            for p in portfolios:
                if target_lower in p.get("name", "").strip().lower():
                    return p
            return None
        default_pf = next((p for p in portfolios if p.get("is_default")), None)
        return default_pf or portfolios[0]

    def delete_portfolio(self, phone: str, portfolio_name: str) -> Tuple[bool, str]:
        phone_key = self._clean_phone(phone)
        target_name = portfolio_name.strip()
        if not target_name:
            return False, "Please specify which portfolio to delete. Example: `delete portfolio Defence`"

        portfolios = self.list_portfolios(phone_key, include_quotes=False)
        target = self._find_portfolio(portfolios, target_name)
        if not target:
            names = ", ".join(f"*{p['name']}*" for p in portfolios) or "none"
            return False, f"⚠️ Portfolio *{target_name}* not found. Your portfolios: {names}"

        pid = target["id"]
        pname = target["name"]
        removed_count = len(target.get("holdings", []))

        try:
            from db import user_db

            if user_db.is_mysql_available():
                ok = user_db.delete_whatsapp_portfolio(phone_key, pid)
                if ok:
                    return (
                        True,
                        f"🗑️ Deleted portfolio *{pname}* ({removed_count} stock entries removed).",
                    )
                return False, f"⚠️ Could not delete portfolio *{pname}*."
        except Exception as exc:
            log.debug(f"[wa-portfolio] MySQL delete fallback: {exc}")

        with self._lock:
            data = self._load_json()
            plist = data.get(phone_key, [])
            new_list = [p for p in plist if p.get("id") != pid]
            if len(new_list) == len(plist):
                return False, f"⚠️ Portfolio *{pname}* not found."
            data[phone_key] = new_list
            self._save_json(data)

        return (
            True,
            f"🗑️ Deleted portfolio *{pname}* ({removed_count} stock entries removed).",
        )

    def add_or_update_stock(
        self,
        phone: str,
        raw_symbol: str,
        quantity: float,
        avg_buy_price: float,
        exchange: str = "NSE",
        portfolio_name: Optional[str] = None,
        mode: str = "accumulate",
        notes: str = "",
    ) -> Tuple[bool, str]:
        phone_key = self._clean_phone(phone)
        sym = self._resolve_symbol(raw_symbol)
        if not sym:
            return False, "⚠️ Invalid stock symbol. Example: `buy HAL 10 @ 4250`"
        if quantity <= 0:
            return False, "⚠️ Quantity must be greater than zero."
        if avg_buy_price < 0:
            return False, "⚠️ Buy price cannot be negative."

        exch = "BSE" if exchange.upper().strip() == "BSE" else "NSE"
        portfolios = self.list_portfolios(phone_key, include_quotes=False)
        target = self._find_portfolio(portfolios, portfolio_name)

        if target is None:
            new_name = portfolio_name.strip() if portfolio_name else "Primary Portfolio"
            ok, msg, created = self.create_portfolio(
                phone_key, new_name, is_default=(len(portfolios) == 0)
            )
            if not ok or not created:
                return False, msg
            target = created

        pid = target["id"]
        pname = target["name"]

        try:
            from db import user_db

            if user_db.is_mysql_available():
                res = user_db.upsert_whatsapp_portfolio_holding(
                    phone=phone_key,
                    portfolio_id=pid,
                    symbol=sym,
                    quantity=quantity,
                    avg_buy_price=avg_buy_price,
                    exchange=exch,
                    notes=notes,
                    mode=mode,
                )
                verb = "Updated" if mode == "replace" else "Saved"
                return (
                    True,
                    f"✅ {verb} *{sym}* ({exch}) in *{pname}*:\n"
                    f"• Qty: *{res['quantity']:g}* shares\n"
                    f"• Avg Buy Price: *{_format_inr(res['avg_buy_price'])}*\n"
                    f"• Total Cost: *{_format_inr(round(res['quantity'] * res['avg_buy_price'], 2))}*",
                )
        except Exception as exc:
            log.debug(f"[wa-portfolio] MySQL upsert fallback: {exc}")

        with self._lock:
            data = self._load_json()
            plist = data.get(phone_key, [])
            pf_obj = next((p for p in plist if p.get("id") == pid), None)
            if pf_obj is None:
                return False, f"⚠️ Portfolio *{pname}* not found."

            holdings = pf_obj.setdefault("holdings", [])
            existing = next((h for h in holdings if h.get("symbol", "").upper() == sym), None)
            now_ms = int(time.time() * 1000)

            final_qty = float(quantity)
            final_avg = float(avg_buy_price)
            if existing:
                if mode == "accumulate":
                    old_q = float(existing.get("quantity", 0) or 0)
                    old_p = float(existing.get("avg_buy_price", 0) or 0)
                    final_qty = old_q + float(quantity)
                    final_avg = (
                        ((old_q * old_p) + (float(quantity) * float(avg_buy_price))) / final_qty
                        if final_qty > 0
                        else float(avg_buy_price)
                    )
                existing["exchange"] = exch
                existing["quantity"] = round(final_qty, 4)
                existing["avg_buy_price"] = round(final_avg, 4)
                if notes:
                    existing["notes"] = notes.strip()[:500]
                existing["updatedAt"] = now_ms
            else:
                holdings.append({
                    "id": f"h_{uuid.uuid4().hex[:10]}",
                    "symbol": sym,
                    "exchange": exch,
                    "quantity": round(final_qty, 4),
                    "avg_buy_price": round(final_avg, 4),
                    "buy_date": datetime.now(timezone.utc).strftime("%Y-%m-%d"),
                    "notes": notes.strip()[:500],
                    "updatedAt": now_ms,
                })

            pf_obj["updatedAt"] = now_ms
            self._save_json(data)

        verb = "Updated" if mode == "replace" else "Saved"
        return (
            True,
            f"✅ {verb} *{sym}* ({exch}) in *{pname}*:\n"
            f"• Qty: *{round(final_qty, 4):g}* shares\n"
            f"• Avg Buy Price: *{_format_inr(round(final_avg, 2))}*\n"
            f"• Total Cost: *{_format_inr(round(final_qty * final_avg, 2))}*",
        )

    def remove_stock(
        self,
        phone: str,
        raw_symbol: str,
        portfolio_name: Optional[str] = None,
        reduce_qty: Optional[float] = None,
    ) -> Tuple[bool, str]:
        phone_key = self._clean_phone(phone)
        sym = self._resolve_symbol(raw_symbol)
        if not sym:
            return False, "⚠️ Please specify a stock symbol to remove. Example: `remove stock HAL`"

        portfolios = self.list_portfolios(phone_key, include_quotes=False)
        if not portfolios:
            return False, "📭 You do not have any portfolios yet. Add a stock first with `buy HAL 10 @ 4250`."

        target = self._find_portfolio(portfolios, portfolio_name)
        if portfolio_name and target is None:
            return False, f"⚠️ Portfolio *{portfolio_name}* not found."

        # If no portfolio was named and default portfolio doesn't contain sym, check other portfolios
        if target is not None and not portfolio_name:
            if not any(h.get("symbol", "").upper() == sym for h in target.get("holdings", [])):
                alt = next(
                    (
                        p
                        for p in portfolios
                        if any(h.get("symbol", "").upper() == sym for h in p.get("holdings", []))
                    ),
                    None,
                )
                if alt:
                    target = alt

        if target is None:
            return False, f"⚠️ *{sym}* was not found in your portfolio."

        pid = target["id"]
        pname = target["name"]
        existing_holding = next(
            (h for h in target.get("holdings", []) if h.get("symbol", "").upper() == sym),
            None,
        )
        if not existing_holding:
            return False, f"⚠️ *{sym}* is not in *{pname}*."

        # Partial sell if reduce_qty < existing qty
        if reduce_qty is not None and reduce_qty > 0:
            rem = round(float(existing_holding["quantity"]) - float(reduce_qty), 4)
            if rem > 0:
                return self.add_or_update_stock(
                    phone=phone_key,
                    raw_symbol=sym,
                    quantity=rem,
                    avg_buy_price=float(existing_holding["avg_buy_price"]),
                    exchange=existing_holding.get("exchange", "NSE"),
                    portfolio_name=pname,
                    mode="replace",
                )

        try:
            from db import user_db

            if user_db.is_mysql_available():
                ok = user_db.remove_whatsapp_portfolio_holding(phone_key, pid, sym)
                if ok:
                    return True, f"🗑️ Removed *{sym}* from *{pname}*."
                return False, f"⚠️ *{sym}* is not in *{pname}*."
        except Exception as exc:
            log.debug(f"[wa-portfolio] MySQL remove_stock fallback: {exc}")

        with self._lock:
            data = self._load_json()
            plist = data.get(phone_key, [])
            pf_obj = next((p for p in plist if p.get("id") == pid), None)
            if pf_obj is None:
                return False, f"⚠️ Portfolio *{pname}* not found."

            before = len(pf_obj.get("holdings", []))
            pf_obj["holdings"] = [
                h for h in pf_obj.get("holdings", []) if h.get("symbol", "").upper() != sym
            ]
            if len(pf_obj["holdings"]) == before:
                return False, f"⚠️ *{sym}* is not in *{pname}*."
            pf_obj["updatedAt"] = int(time.time() * 1000)
            self._save_json(data)

        return True, f"🗑️ Removed *{sym}* from *{pname}*."

    # ------------------------------------------------------------------
    # WhatsApp Natural Command Parser & Message Formatter
    # ------------------------------------------------------------------

    def detect_portfolio_intent(self, text: str) -> Optional[Dict[str, Any]]:
        """
        Parse WhatsApp portfolio commands without hijacking general RAG queries.
        Returns an action dict or None if the message is not a portfolio command.
        """
        raw = text.strip()
        lower = raw.lower().strip()

        # 1. View all portfolios or named portfolio
        if lower in (
            "portfolio",
            "my portfolio",
            "show portfolio",
            "/portfolio",
            "portfolios",
            "my portfolios",
            "list portfolio",
            "list portfolios",
            "show portfolios",
        ):
            return {"action": "view", "portfolio_name": None}

        m_view_named = re.match(
            r"^(?:show\s+portfolio|view\s+portfolio|portfolio)\s+([A-Za-z0-9 _-]{2,60})$",
            raw,
            re.IGNORECASE,
        )
        if m_view_named and not any(
            k in lower for k in ("add ", "create ", "new ", "delete ", "remove ", "analyze ", "review ")
        ):
            return {"action": "view", "portfolio_name": m_view_named.group(1).strip()}

        # 2. Analyze / review portfolio via RAG
        m_analyze = re.match(
            r"^(?:analyze|analyse|review)\s+(?:my\s+)?portfolio(?:\s+(.+))?$",
            raw,
            re.IGNORECASE,
        )
        if m_analyze:
            return {
                "action": "analyze",
                "portfolio_name": m_analyze.group(1).strip() if m_analyze.group(1) else None,
            }

        # 3. Create / Add Portfolio
        m_create_pf = re.match(
            r"^(?:create|add|new)\s+portfolio(?:\s+named)?\s+(.+)$",
            raw,
            re.IGNORECASE,
        )
        if m_create_pf:
            return {"action": "create_portfolio", "portfolio_name": m_create_pf.group(1).strip()}

        if lower in ("create portfolio", "add portfolio", "new portfolio"):
            return {
                "action": "help_usage",
                "message": "📁 To create a portfolio, reply:\n`create portfolio <Name>`\n\nExample: `create portfolio Defence`",
            }

        # 4. Delete / Remove Portfolio
        m_del_pf = re.match(
            r"^(?:delete|remove)\s+portfolio\s+(.+)$",
            raw,
            re.IGNORECASE,
        )
        if m_del_pf:
            return {"action": "delete_portfolio", "portfolio_name": m_del_pf.group(1).strip()}

        if lower in ("delete portfolio", "remove portfolio"):
            return {
                "action": "help_usage",
                "message": "🗑️ To delete a portfolio, reply:\n`delete portfolio <Name>`\n\nSend `my portfolios` first to see portfolio names.",
            }

        # 5. Update / Set exact stock entry
        m_edit = re.match(
            r"^(?:update|edit|set)\s+(?:stock\s+)?([A-Za-z0-9.&_-]+)\s+(\d+(?:\.\d+)?)\s*(?:@|at|for|price)?\s*(?:rs\.?|inr|₹)?\s*(\d+(?:\.\d+)?)(?:\s+(NSE|BSE))?(?:\s+(?:in|to)\s+(?:portfolio\s+)?(.+))?$",
            raw,
            re.IGNORECASE,
        )
        if m_edit:
            return {
                "action": "upsert_stock",
                "mode": "replace",
                "symbol": m_edit.group(1),
                "quantity": float(m_edit.group(2)),
                "price": float(m_edit.group(3)),
                "exchange": (m_edit.group(4) or "NSE").upper(),
                "portfolio_name": m_edit.group(5).strip() if m_edit.group(5) else None,
            }

        # 6. Add / New Entry / Buy Stock (Symbol Qty @ Price)
        m_add1 = re.match(
            r"^(?:add\s+stock|new\s+stock|new\s+entry|stock\s+entry|entry|buy|add|portfolio\s+add)\s+([A-Za-z0-9.&_-]+)\s+(\d+(?:\.\d+)?)\s*(?:@|at|for|price)?\s*(?:rs\.?|inr|₹)?\s*(\d+(?:\.\d+)?)(?:\s+(NSE|BSE))?(?:\s+(?:in|to)\s+(?:portfolio\s+)?(.+))?$",
            raw,
            re.IGNORECASE,
        )
        if m_add1:
            return {
                "action": "upsert_stock",
                "mode": "accumulate",
                "symbol": m_add1.group(1),
                "quantity": float(m_add1.group(2)),
                "price": float(m_add1.group(3)),
                "exchange": (m_add1.group(4) or "NSE").upper(),
                "portfolio_name": m_add1.group(5).strip() if m_add1.group(5) else None,
            }

        # 7. Buy/Add Qty before Symbol: "buy 10 HAL @ 4250" or "buy 10 shares of HAL @ 4250 in Defence"
        m_add2 = re.match(
            r"^(?:add\s+stock|new\s+entry|entry|buy|add)\s+(\d+(?:\.\d+)?)\s+(?:shares?\s+of\s+)?([A-Za-z0-9.&_-]+)\s*(?:@|at|for|price)?\s*(?:rs\.?|inr|₹)?\s*(\d+(?:\.\d+)?)(?:\s+(NSE|BSE))?(?:\s+(?:in|to)\s+(?:portfolio\s+)?(.+))?$",
            raw,
            re.IGNORECASE,
        )
        if m_add2:
            return {
                "action": "upsert_stock",
                "mode": "accumulate",
                "symbol": m_add2.group(2),
                "quantity": float(m_add2.group(1)),
                "price": float(m_add2.group(3)),
                "exchange": (m_add2.group(4) or "NSE").upper(),
                "portfolio_name": m_add2.group(5).strip() if m_add2.group(5) else None,
            }

        # Helpful guidance if user starts "add stock" / "new stock" without numbers
        if re.match(r"^(?:add\s+stock|new\s+stock|new\s+entry|stock\s+entry)(?:\s+[A-Za-z0-9_-]+)?$", lower):
            return {
                "action": "help_usage",
                "message": (
                    "📝 *Add a New Stock Entry:*\n"
                    "`buy <SYMBOL> <QTY> @ <PRICE>`\n\n"
                    "*Examples:*\n"
                    "• `buy HAL 10 @ 4250`\n"
                    "• `add stock RELIANCE 5 @ 2950 in Core`\n"
                    "• `update HAL 15 @ 4100` (set exact qty & avg)"
                ),
            }

        # 8. Remove / Delete Stock from portfolio
        m_rem_stock = re.match(
            r"^(?:(?:remove|delete)\s+stock|portfolio\s+(?:remove|delete)|sell\s+all)\s+([A-Za-z0-9.&_-]+)(?:\s+(?:from|in)\s+(?:portfolio\s+)?(.+))?$",
            raw,
            re.IGNORECASE,
        )
        if m_rem_stock:
            return {
                "action": "remove_stock",
                "symbol": m_rem_stock.group(1),
                "portfolio_name": m_rem_stock.group(2).strip() if m_rem_stock.group(2) else None,
            }

        m_rem_from_pf = re.match(
            r"^(?:remove|delete)\s+([A-Za-z0-9.&_-]+)\s+from\s+(?:my\s+)?portfolio(?:\s+(.+))?$",
            raw,
            re.IGNORECASE,
        )
        if m_rem_from_pf:
            return {
                "action": "remove_stock",
                "symbol": m_rem_from_pf.group(1),
                "portfolio_name": m_rem_from_pf.group(2).strip() if m_rem_from_pf.group(2) else None,
            }

        # Partial sell: "sell 5 HAL" or "sell HAL 5"
        m_sell1 = re.match(
            r"^sell\s+(\d+(?:\.\d+)?)\s+(?:shares?\s+of\s+)?([A-Za-z0-9.&_-]+)(?:\s+(?:from|in)\s+(?:portfolio\s+)?(.+))?$",
            raw,
            re.IGNORECASE,
        )
        if m_sell1:
            return {
                "action": "remove_stock",
                "symbol": m_sell1.group(2),
                "reduce_qty": float(m_sell1.group(1)),
                "portfolio_name": m_sell1.group(3).strip() if m_sell1.group(3) else None,
            }

        m_sell2 = re.match(
            r"^sell\s+([A-Za-z0-9.&_-]+)\s+(\d+(?:\.\d+)?)(?:\s+(?:from|in)\s+(?:portfolio\s+)?(.+))?$",
            raw,
            re.IGNORECASE,
        )
        if m_sell2:
            return {
                "action": "remove_stock",
                "symbol": m_sell2.group(1),
                "reduce_qty": float(m_sell2.group(2)),
                "portfolio_name": m_sell2.group(3).strip() if m_sell2.group(3) else None,
            }

        return None

    def format_portfolios_message(
        self, phone: str, portfolio_name: Optional[str] = None, include_quotes: bool = True
    ) -> str:
        portfolios = self.list_portfolios(phone, include_quotes=include_quotes)
        if not portfolios:
            return (
                "💼 *Your Portfolio is Empty*\n\n"
                "Manage your equity portfolios directly on WhatsApp:\n"
                "• `create portfolio Defence` — Create a portfolio\n"
                "• `buy HAL 10 @ 4250` — Log a stock entry\n"
                "• `remove stock HAL` — Delete a stock holding\n"
                "• `delete portfolio Defence` — Delete a portfolio"
            )

        if portfolio_name:
            matched = self._find_portfolio(portfolios, portfolio_name)
            if not matched:
                names = ", ".join(f"*{p['name']}*" for p in portfolios)
                return f"⚠️ Portfolio *{portfolio_name}* not found. Available: {names}"
            portfolios = [matched]

        lines = ["💼 *Your WhatsApp Stock Portfolios*", "──────────────────────"]
        for pf in portfolios:
            lines.append(f"\n📁 *{pf['name']}* ({pf['holdings_count']} stocks)")
            lines.append(f"• Invested: *{_format_inr(pf['total_invested'])}*")
            if pf.get("total_current_value") is not None:
                pnl = pf["total_pnl"] or 0.0
                pct = pf["total_pnl_pct"] or 0.0
                sign = "+" if pnl >= 0 else ""
                icon = "🟢" if pnl >= 0 else "🔴"
                lines.append(f"• Current Value: *{_format_inr(pf['total_current_value'])}*")
                lines.append(f"• {icon} P&L: *{sign}{_format_inr(pnl)} ({sign}{pct}%)*")

            holdings = pf.get("holdings", [])
            if not holdings:
                lines.append("  _No stock holdings yet._")
            else:
                for h in holdings:
                    ltp_txt = (
                        f" | LTP {_format_inr(h['current_price'])}"
                        if h.get("current_price") is not None
                        else ""
                    )
                    pnl_txt = ""
                    if h.get("pnl") is not None:
                        s = "+" if h["pnl"] >= 0 else ""
                        pnl_txt = f" ({s}{h['pnl_pct']}%)"
                    lines.append(
                        f"  • *{h['symbol']}* ({h['exchange']}): {h['quantity']:g} @ {_format_inr(h['avg_buy_price'])}{ltp_txt}{pnl_txt}"
                    )

        lines.append("\n──────────────────────")
        lines.append(
            "💡 _Commands: `buy HAL 10 @ 4250`, `remove stock HAL`, `create portfolio <Name>`, `delete portfolio <Name>`, `analyze portfolio`_"
        )
        return "\n".join(lines)

    def build_analysis_prompt(
        self, phone: str, portfolio_name: Optional[str] = None
    ) -> Tuple[Optional[str], Optional[str]]:
        """
        Returns (rag_prompt, error_message) for `analyze portfolio`.
        """
        portfolios = self.list_portfolios(phone, include_quotes=False)
        target = self._find_portfolio(portfolios, portfolio_name)
        if not target or not target.get("holdings"):
            return (
                None,
                "📭 Add at least one stock first before running `analyze portfolio`. Example: `buy HAL 10 @ 4250`",
            )

        holdings_desc = ", ".join(
            f"{h['symbol']} ({h['quantity']:g} shares @ ₹{h['avg_buy_price']:g}, invested ₹{h['invested_value']:,.0f})"
            for h in target["holdings"]
        )
        prompt = (
            f"Review the user's '{target['name']}' portfolio: {holdings_desc}. "
            "Summarize recent financial performance, key concall takeaways, sector tailwinds, "
            "and concentration/valuation risks from indexed filings."
        )
        return prompt, None


_wa_portfolio_manager = WhatsAppPortfolioManager()


def get_whatsapp_portfolio_manager() -> WhatsAppPortfolioManager:
    return _wa_portfolio_manager
