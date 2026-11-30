"""
backend/user_data.py — User-Scoped Persistence for Chat History and Stock Watchlists.
Uses the dedicated MySQL user database (`nifty_rag_users`) when available,
with seamless JSON fallback for offline local development.
"""

from __future__ import annotations

import json
import logging
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

log = logging.getLogger(__name__)

DATA_DIR = Path(__file__).resolve().parent / "data"
CHATS_DIR = DATA_DIR / "chat_history"
USER_WATCHLIST_FILE = DATA_DIR / "user_watchlists.json"
CALENDAR_FILE = DATA_DIR / "corporate_calendar.json"

CHATS_DIR.mkdir(parents=True, exist_ok=True)


def get_storage_backend() -> str:
    """Report active persistence backend ('mysql' or 'json_fallback')."""
    try:
        from db import user_db
        return "mysql" if user_db.is_mysql_available() else "json_fallback"
    except Exception:
        return "json_fallback"


# ---------------------------------------------------------------------------
# 1. Chat History Management per User (Incremental + Full Compat)
# ---------------------------------------------------------------------------

def _get_chat_file(username: str) -> Path:
    clean_u = "".join(c for c in username.lower().strip() if c.isalnum() or c in ("_", "-"))
    if not clean_u:
        clean_u = "anonymous"
    return CHATS_DIR / f"{clean_u}.json"


def get_user_chats(username: str, include_messages: bool = True, limit: int = 50) -> List[Dict[str, Any]]:
    """Return the saved chat session list for the given user."""
    try:
        from db import user_db
        if user_db.is_mysql_available():
            return user_db.list_chat_sessions(username, include_messages=include_messages, limit=limit)
    except Exception as exc:
        log.warning(f"[user_data] MySQL read fallback for chats ({username}): {exc}")

    chat_file = _get_chat_file(username)
    if not chat_file.exists():
        return []
    try:
        with open(chat_file, "r", encoding="utf-8") as f:
            data = json.load(f)
            if isinstance(data, list):
                if include_messages:
                    return data[:limit]
                return [{**c, "messages": []} for c in data[:limit]]
            return []
    except Exception as exc:
        log.warning(f"[user_data] Failed to read chat history for {username}: {exc}")
        return []


def get_user_chat_detail(username: str, chat_id: str) -> Optional[Dict[str, Any]]:
    """Return a single chat session with full messages and grounded citations."""
    try:
        from db import user_db
        if user_db.is_mysql_available():
            return user_db.get_chat_session(username, chat_id)
    except Exception as exc:
        log.warning(f"[user_data] MySQL get_chat_detail fallback ({username}): {exc}")

    chats = get_user_chats(username, include_messages=True)
    return next((c for c in chats if c.get("id") == chat_id), None)


def append_chat_messages(
    username: str,
    chat_id: str,
    messages: List[Dict[str, Any]],
    title: Optional[str] = None,
    provider_pref: str = "auto",
) -> bool:
    """Append message turn(s) incrementally to a user's chat thread."""
    try:
        from db import user_db
        if user_db.is_mysql_available():
            return user_db.append_chat_messages(
                username=username,
                session_id=chat_id,
                messages=messages,
                title=title,
                provider_pref=provider_pref,
            )
    except PermissionError:
        raise
    except Exception as exc:
        log.warning(f"[user_data] MySQL append_chat_messages fallback ({username}): {exc}")

    chats = get_user_chats(username, include_messages=True)
    target = next((c for c in chats if c.get("id") == chat_id), None)
    now_ms = int(time.time() * 1000)
    if target is None:
        target = {
            "id": chat_id,
            "title": title or "New chat",
            "messages": [],
            "createdAt": now_ms,
            "updatedAt": now_ms,
        }
        chats.insert(0, target)
    elif title:
        target["title"] = title

    existing_ids = {str(m.get("id")) for m in target.get("messages", []) if m.get("id")}
    for m in messages:
        if m.get("id") and str(m.get("id")) in existing_ids:
            continue
        target.setdefault("messages", []).append(m)
    target["updatedAt"] = now_ms
    return _save_chats_json(username, chats)


def rename_user_chat(
    username: str,
    chat_id: str,
    title: Optional[str] = None,
    is_pinned: Optional[bool] = None,
) -> bool:
    """Rename or pin a chat thread without rewriting message bodies."""
    try:
        from db import user_db
        if user_db.is_mysql_available():
            return user_db.rename_chat_session(username, chat_id, title=title, is_pinned=is_pinned)
    except Exception as exc:
        log.warning(f"[user_data] MySQL rename fallback ({username}): {exc}")

    chats = get_user_chats(username, include_messages=True)
    changed = False
    for c in chats:
        if c.get("id") == chat_id:
            if title is not None:
                c["title"] = title.strip()[:255] or "New chat"
            if is_pinned is not None:
                c["is_pinned"] = is_pinned
            changed = True
            break
    return _save_chats_json(username, chats) if changed else False


def search_user_chats(username: str, query: str, limit: int = 20) -> List[Dict[str, Any]]:
    """Search a user's saved research conversations."""
    try:
        from db import user_db
        if user_db.is_mysql_available():
            return user_db.search_user_chats(username, query, limit=limit)
    except Exception as exc:
        log.warning(f"[user_data] MySQL search fallback ({username}): {exc}")

    q = query.lower().strip()
    if not q:
        return []
    matches: List[Dict[str, Any]] = []
    for chat in get_user_chats(username, include_messages=True):
        for msg in chat.get("messages", []):
            content = str(msg.get("content") or "")
            if q in content.lower():
                matches.append({
                    "session_id": chat.get("id"),
                    "title": chat.get("title", "New chat"),
                    "role": msg.get("role", "assistant"),
                    "snippet": content[:240],
                    "createdAt": chat.get("updatedAt") or chat.get("createdAt") or 0,
                })
                if len(matches) >= limit:
                    return matches
    return matches


def _save_chats_json(username: str, chats: List[Dict[str, Any]]) -> bool:
    chat_file = _get_chat_file(username)
    try:
        chat_file.parent.mkdir(parents=True, exist_ok=True)
        with open(chat_file, "w", encoding="utf-8") as f:
            json.dump(chats, f, indent=2, ensure_ascii=False)
        return True
    except Exception as exc:
        log.error(f"[user_data] Failed to write chat history for {username}: {exc}")
        return False


def save_user_chats(username: str, chats: List[Dict[str, Any]]) -> bool:
    """Save full chat session list for the given user."""
    try:
        from db import user_db
        if user_db.is_mysql_available():
            return user_db.sync_user_chats_full(username, chats)
    except Exception as exc:
        log.warning(f"[user_data] MySQL save_user_chats fallback ({username}): {exc}")

    return _save_chats_json(username, chats)


def delete_user_chat(username: str, chat_id: str) -> bool:
    """Delete a specific chat session for the given user."""
    try:
        from db import user_db
        if user_db.is_mysql_available():
            return user_db.soft_delete_chat_session(username, chat_id)
    except Exception as exc:
        log.warning(f"[user_data] MySQL delete_user_chat fallback ({username}): {exc}")

    chats = get_user_chats(username, include_messages=True)
    filtered = [c for c in chats if c.get("id") != chat_id]
    return _save_chats_json(username, filtered)


# ---------------------------------------------------------------------------
# 2. Watchlist Management per User (with Corporate Calendar Enrichment)
# ---------------------------------------------------------------------------

def _load_all_user_watchlists() -> Dict[str, List[str]]:
    if not USER_WATCHLIST_FILE.exists():
        defaults = {
            "admin": ["HAL", "APOLLO", "MTAR"],
            "user": ["HAL", "APOLLO"],
        }
        _save_all_user_watchlists(defaults)
        return defaults
    try:
        with open(USER_WATCHLIST_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception as exc:
        log.warning(f"[user_data] Failed to load user watchlists: {exc}")
        return {}


def _save_all_user_watchlists(data: Dict[str, List[str]]) -> None:
    USER_WATCHLIST_FILE.parent.mkdir(parents=True, exist_ok=True)
    with open(USER_WATCHLIST_FILE, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)


def get_user_watchlist_symbols(username: str) -> List[str]:
    """Return the list of stock symbols tracked by a web user."""
    try:
        from db import user_db
        if user_db.is_mysql_available():
            syms = user_db.get_user_watchlist_symbols(username)
            if syms:
                return syms
    except Exception as exc:
        log.debug(f"[user_data] MySQL watchlist read fallback: {exc}")

    all_wl = _load_all_user_watchlists()
    u = username.lower().strip()
    return all_wl.get(u, ["HAL", "APOLLO"])


def add_to_user_watchlist(username: str, symbol: str) -> List[str]:
    """Add a stock symbol to the user's watchlist."""
    sym = symbol.upper().strip()
    if not sym:
        return get_user_watchlist_symbols(username)
    try:
        from db import user_db
        if user_db.is_mysql_available():
            return user_db.add_user_watchlist_symbol(username, sym)
    except Exception as exc:
        log.warning(f"[user_data] MySQL add watchlist fallback: {exc}")

    all_wl = _load_all_user_watchlists()
    u = username.lower().strip()
    current = all_wl.get(u, ["HAL", "APOLLO"])
    if sym not in current:
        current.append(sym)
    all_wl[u] = current
    _save_all_user_watchlists(all_wl)
    return current


def remove_from_user_watchlist(username: str, symbol: str) -> List[str]:
    """Remove a stock symbol from the user's watchlist."""
    sym = symbol.upper().strip()
    try:
        from db import user_db
        if user_db.is_mysql_available():
            return user_db.remove_user_watchlist_symbol(username, sym)
    except Exception as exc:
        log.warning(f"[user_data] MySQL remove watchlist fallback: {exc}")

    all_wl = _load_all_user_watchlists()
    u = username.lower().strip()
    current = [s for s in all_wl.get(u, []) if s != sym]
    all_wl[u] = current
    _save_all_user_watchlists(all_wl)
    return current


def get_user_watchlist_enriched(username: str) -> List[Dict[str, Any]]:
    """
    Return the user's tracked symbols with corporate calendar events,
    upcoming concalls, meeting status, and annual report publication status.
    """
    symbols = get_user_watchlist_symbols(username)
    calendar_events = []
    if CALENDAR_FILE.exists():
        try:
            with open(CALENDAR_FILE, "r", encoding="utf-8") as f:
                calendar_events = json.load(f).get("events", [])
        except Exception as exc:
            log.warning(f"[user_data] Failed to read corporate calendar: {exc}")

    enriched = []
    for sym in symbols:
        matched_events = [e for e in calendar_events if e.get("symbol", "").upper() == sym]
        matched_events.sort(key=lambda x: x.get("scheduled_date", ""), reverse=True)
        upcoming = next((e for e in matched_events if e.get("meeting_status") == "Scheduled"), None)
        primary_event = upcoming or (matched_events[0] if matched_events else None)

        enriched.append({
            "symbol": sym,
            "company_name": primary_event.get("company_name", sym) if primary_event else sym,
            "fiscal_period": primary_event.get("fiscal_period", "FY25") if primary_event else "N/A",
            "event_type": primary_event.get("event_type", "Management Concall") if primary_event else "Earnings Update",
            "scheduled_date": primary_event.get("scheduled_date", "TBD") if primary_event else "TBD",
            "scheduled_time": primary_event.get("scheduled_time", "TBD") if primary_event else "TBD",
            "meeting_status": primary_event.get("meeting_status", "Awaiting Schedule") if primary_event else "Unscheduled",
            "published_status": primary_event.get("published_status", "Pending") if primary_event else "Pending",
            "notes": primary_event.get("notes", "No active management notes available") if primary_event else "Filing monitor active.",
            "dial_in_info": primary_event.get("dial_in_info", "") if primary_event else "",
            "all_events": matched_events,
        })

    return enriched


def get_all_web_watchlists() -> Dict[str, List[str]]:
    """Return all web user watchlists for the Admin dashboard."""
    try:
        from db import user_db
        if user_db.is_mysql_available():
            return user_db.list_all_web_watchlists()
    except Exception:
        pass
    return _load_all_user_watchlists()

