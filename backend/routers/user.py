"""User-specific chat history and stock watchlist endpoints."""

from __future__ import annotations

from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Header, HTTPException, Query
from pydantic import BaseModel

from user_data import (
    add_to_user_watchlist,
    append_chat_messages,
    delete_user_chat,
    get_storage_backend,
    get_user_chat_detail,
    get_user_chats,
    get_user_watchlist_enriched,
    remove_from_user_watchlist,
    rename_user_chat,
    save_user_chats,
    search_user_chats,
)

from .auth import get_user_from_header

router = APIRouter()


class ChatSaveRequest(BaseModel):
    chats: List[Dict[str, Any]]


class ChatAppendMessagesRequest(BaseModel):
    title: Optional[str] = None
    provider_pref: str = "auto"
    messages: List[Dict[str, Any]]


class ChatPatchRequest(BaseModel):
    title: Optional[str] = None
    is_pinned: Optional[bool] = None


class WatchlistAddRequest(BaseModel):
    symbol: str


@router.get("/api/user/chats")
async def api_get_user_chats(
    authorization: Optional[str] = Header(None),
    summary: bool = False,
    limit: int = Query(50, ge=1, le=200),
):
    user = get_user_from_header(authorization)
    username = user["username"] if user else "anonymous"
    return {
        "chats": get_user_chats(username, include_messages=not summary, limit=limit),
        "username": username,
        "storage_backend": get_storage_backend(),
    }


@router.get("/api/user/chats/search")
async def api_search_user_chats(
    q: str = Query(..., min_length=1),
    limit: int = Query(20, ge=1, le=100),
    authorization: Optional[str] = Header(None),
):
    user = get_user_from_header(authorization)
    username = user["username"] if user else "anonymous"
    return {"results": search_user_chats(username, q, limit=limit), "username": username}


@router.get("/api/user/chats/{chat_id}")
async def api_get_user_chat_detail(chat_id: str, authorization: Optional[str] = Header(None)):
    user = get_user_from_header(authorization)
    username = user["username"] if user else "anonymous"
    chat = get_user_chat_detail(username, chat_id)
    if not chat:
        raise HTTPException(status_code=404, detail="Chat session not found")
    return {"chat": chat, "username": username}


@router.post("/api/user/chats")
async def api_save_user_chats(req: ChatSaveRequest, authorization: Optional[str] = Header(None)):
    user = get_user_from_header(authorization)
    username = user["username"] if user else "anonymous"
    ok = save_user_chats(username, req.chats)
    return {"status": "ok" if ok else "error", "username": username}


@router.post("/api/user/chats/{chat_id}/messages")
async def api_append_chat_messages(
    chat_id: str,
    req: ChatAppendMessagesRequest,
    authorization: Optional[str] = Header(None),
):
    user = get_user_from_header(authorization)
    username = user["username"] if user else "anonymous"
    try:
        ok = append_chat_messages(
            username=username,
            chat_id=chat_id,
            messages=req.messages,
            title=req.title,
            provider_pref=req.provider_pref,
        )
        return {"status": "ok" if ok else "error", "chat_id": chat_id, "username": username}
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc))


@router.patch("/api/user/chats/{chat_id}")
async def api_patch_user_chat(
    chat_id: str,
    req: ChatPatchRequest,
    authorization: Optional[str] = Header(None),
):
    user = get_user_from_header(authorization)
    username = user["username"] if user else "anonymous"
    ok = rename_user_chat(username, chat_id, title=req.title, is_pinned=req.is_pinned)
    return {"status": "ok" if ok else "not_found", "chat_id": chat_id}


@router.delete("/api/user/chats/{chat_id}")
async def api_delete_user_chat(chat_id: str, authorization: Optional[str] = Header(None)):
    user = get_user_from_header(authorization)
    username = user["username"] if user else "anonymous"
    ok = delete_user_chat(username, chat_id)
    return {"status": "ok" if ok else "error"}


@router.get("/api/user/watchlist")
async def api_get_user_watchlist(authorization: Optional[str] = Header(None)):
    user = get_user_from_header(authorization)
    username = user["username"] if user else "user"
    return {"watchlist": get_user_watchlist_enriched(username), "username": username}


@router.post("/api/user/watchlist")
async def api_add_user_watchlist(
    req: WatchlistAddRequest,
    authorization: Optional[str] = Header(None),
):
    user = get_user_from_header(authorization)
    username = user["username"] if user else "user"
    add_to_user_watchlist(username, req.symbol)
    return {"status": "ok", "watchlist": get_user_watchlist_enriched(username)}


@router.delete("/api/user/watchlist/{symbol}")
async def api_remove_user_watchlist(
    symbol: str,
    authorization: Optional[str] = Header(None),
):
    user = get_user_from_header(authorization)
    username = user["username"] if user else "user"
    remove_from_user_watchlist(username, symbol)
    return {"status": "ok", "watchlist": get_user_watchlist_enriched(username)}
