"""
backend/db/migrate_user_json_to_mysql.py — Idempotent JSON -> MySQL (`nifty_rag_users`) migration.

Safely imports existing legacy JSON stores into the separated MySQL user database:
  - backend/data/users.json
  - backend/data/chat_history/*.json
  - backend/data/user_watchlists.json
  - backend/data/whatsapp_portfolios.json
  - backend/data/whatsapp_credits.json
  - backend/data/whatsapp_watchlists.json
"""

from __future__ import annotations

import json
import logging
import sys
from pathlib import Path
from typing import Any, Dict

from .user_db import (
    add_user_watchlist_symbol,
    add_whatsapp_watchlist_symbol,
    append_chat_messages,
    create_user,
    create_whatsapp_portfolio,
    get_or_create_whatsapp_user,
    get_user_by_username,
    is_mysql_available,
    set_whatsapp_user_limit,
    upsert_whatsapp_portfolio_holding,
)

log = logging.getLogger(__name__)

DATA_DIR = Path(__file__).resolve().parent.parent / "data"


def _read_json(path: Path, default: Any) -> Any:
    if not path.exists():
        return default
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception as exc:
        log.warning(f"[migrate_user_db] Failed to read {path}: {exc}")
        return default


def migrate_all_json_to_mysql(data_dir: Path = DATA_DIR) -> Dict[str, int]:
    """
    Import all flat-file user state into MySQL `nifty_rag_users` idempotently.
    Returns counts of migrated records per category.
    """
    if not is_mysql_available(force_probe=True):
        raise RuntimeError("MySQL user database is not reachable; cannot run migration.")

    counts = {
        "users": 0,
        "chat_sessions": 0,
        "watchlists": 0,
        "portfolios": 0,
        "portfolio_holdings": 0,
        "whatsapp_users": 0,
        "whatsapp_watchlists": 0,
    }

    # 1. Users
    users_data = _read_json(data_dir / "users.json", {})
    if isinstance(users_data, dict):
        for uname, u in users_data.items():
            username = (u.get("username") or uname).lower().strip()
            if not username:
                continue
            if not get_user_by_username(username):
                created = create_user(
                    username=username,
                    password_hash=u.get("password_hash", ""),
                    full_name=u.get("name", username),
                    email=u.get("email", ""),
                    role=u.get("role", "user"),
                )
                if created:
                    counts["users"] += 1

    # 2. Chat history per user
    chats_dir = data_dir / "chat_history"
    if chats_dir.exists():
        for chat_file in chats_dir.glob("*.json"):
            username = chat_file.stem.lower().strip()
            sessions = _read_json(chat_file, [])
            if not isinstance(sessions, list):
                continue
            for sess in sessions:
                sid = str(sess.get("id") or "").strip()
                if not sid:
                    continue
                append_chat_messages(
                    username=username,
                    session_id=sid,
                    messages=sess.get("messages") or [],
                    title=sess.get("title") or "New chat",
                )
                counts["chat_sessions"] += 1

    # 3. Web user watchlists
    wl_data = _read_json(data_dir / "user_watchlists.json", {})
    if isinstance(wl_data, dict):
        for uname, symbols in wl_data.items():
            if not isinstance(symbols, list):
                continue
            for sym in symbols:
                add_user_watchlist_symbol(uname, str(sym))
                counts["watchlists"] += 1

    # 3.5 WhatsApp-only user portfolios & holdings
    pf_data = _read_json(data_dir / "whatsapp_portfolios.json", {})
    if isinstance(pf_data, dict):
        for phone_key, plist in pf_data.items():
            if not isinstance(plist, list):
                continue
            for p in plist:
                pid = str(p.get("id") or "").strip()
                pname = str(p.get("name") or "Primary Portfolio").strip()
                if not pid:
                    continue
                create_whatsapp_portfolio(
                    phone=phone_key,
                    portfolio_id=pid,
                    name=pname,
                    description=str(p.get("description") or ""),
                    is_default=bool(p.get("is_default", False)),
                )
                counts["portfolios"] += 1
                for h in p.get("holdings") or []:
                    sym = str(h.get("symbol") or "").strip()
                    if not sym:
                        continue
                    upsert_whatsapp_portfolio_holding(
                        phone=phone_key,
                        portfolio_id=pid,
                        symbol=sym,
                        quantity=float(h.get("quantity", 0)),
                        avg_buy_price=float(h.get("avg_buy_price", 0)),
                        exchange=str(h.get("exchange") or "NSE"),
                        buy_date=str(h.get("buy_date") or ""),
                        notes=str(h.get("notes") or ""),
                        mode="replace",
                    )
                    counts["portfolio_holdings"] += 1

    # 4. WhatsApp users & limits
    wa_credits = _read_json(data_dir / "whatsapp_credits.json", {})
    if isinstance(wa_credits, dict):
        for phone, info in wa_credits.items():
            get_or_create_whatsapp_user(phone, default_limit=int(info.get("daily_limit", 10000)))
            set_whatsapp_user_limit(
                phone=phone,
                limit=int(info.get("daily_limit", 10000)),
                whitelist=bool(info.get("is_whitelisted", False)),
            )
            counts["whatsapp_users"] += 1

    # 5. WhatsApp watchlists
    wa_wl = _read_json(data_dir / "whatsapp_watchlists.json", {})
    if isinstance(wa_wl, dict):
        for phone, info in wa_wl.items():
            for sym in info.get("symbols", []):
                add_whatsapp_watchlist_symbol(phone, str(sym))
                counts["whatsapp_watchlists"] += 1

    log.info(f"[migrate_user_db] Migration complete: {counts}")
    return counts


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    summary = migrate_all_json_to_mysql()
    print("Migration summary:", summary)
