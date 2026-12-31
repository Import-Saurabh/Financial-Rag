"""RBAC and Clerk authentication endpoints and FastAPI authorization dependencies."""

from __future__ import annotations

import os
from typing import Optional

from fastapi import APIRouter, Depends, Header, HTTPException
from pydantic import BaseModel

from auth import (
    is_clerk_auth_enabled,
    login_user,
    login_with_clerk,
    logout_token,
    register_user,
    verify_auth_token,
)
from user_data import get_storage_backend

router = APIRouter()


class LoginRequest(BaseModel):
    username: str
    password: str


class RegisterRequest(BaseModel):
    username: str
    password: str
    name: Optional[str] = ""


class ClerkAuthRequest(BaseModel):
    token: str


def _allow_local_auth() -> bool:
    """Allow local password registration when Clerk is disabled or explicitly opted in."""
    raw = os.getenv("ALLOW_LOCAL_AUTH", "").strip().lower()
    if raw in ("1", "true", "yes"):
        return True
    if raw in ("0", "false", "no"):
        return False
    return not is_clerk_auth_enabled()


def get_user_from_header(authorization: Optional[str]) -> Optional[dict]:
    if not authorization:
        return None
    token = authorization.replace("Bearer ", "").strip()
    return verify_auth_token(token)


def require_user(authorization: Optional[str] = Header(None)) -> dict:
    """FastAPI dependency requiring a valid authenticated user."""
    user = get_user_from_header(authorization)
    if not user:
        raise HTTPException(status_code=401, detail="Authentication required")
    return user


def require_admin(user: dict = Depends(require_user)) -> dict:
    """FastAPI dependency requiring an authenticated admin user."""
    if user.get("role") != "admin":
        raise HTTPException(status_code=403, detail="Admin privileges required")
    return user


@router.post("/api/auth/login")
async def api_login(req: LoginRequest):
    if not _allow_local_auth():
        raise HTTPException(
            status_code=403,
            detail="Local password login is disabled; please sign in with Clerk.",
        )
    res = login_user(req.username, req.password)
    if not res:
        raise HTTPException(status_code=401, detail="Invalid username or password")
    return res


@router.post("/api/auth/register")
async def api_register(req: RegisterRequest):
    if not _allow_local_auth():
        raise HTTPException(
            status_code=403,
            detail="Local registration is disabled; please sign up with Clerk.",
        )
    res = register_user(
        req.username,
        req.password,
        name=req.name or "",
        role="user",
        allow_admin_role=False,
    )
    if not res:
        raise HTTPException(status_code=400, detail="Username already exists")
    return res


@router.post("/api/auth/clerk")
async def api_clerk_auth(req: ClerkAuthRequest):
    if not is_clerk_auth_enabled():
        raise HTTPException(
            status_code=503,
            detail="Clerk Auth is not configured on the backend (set CLERK_PUBLISHABLE_KEY, CLERK_JWKS_URL, or CLERK_ISSUER).",
        )
    res = login_with_clerk(req.token)
    if not res:
        raise HTTPException(status_code=401, detail="Invalid or expired Clerk session token")
    return res


@router.get("/api/auth/config")
async def api_auth_config():
    return {
        "clerk_enabled": is_clerk_auth_enabled(),
        "local_auth_enabled": _allow_local_auth(),
    }


@router.get("/api/auth/me")
async def api_me(user: dict = Depends(require_user)):
    return {"user": user, "storage_backend": get_storage_backend()}


@router.post("/api/auth/logout")
async def api_logout(authorization: Optional[str] = Header(None)):
    if authorization:
        token = authorization.replace("Bearer ", "").strip()
        logout_token(token)
    return {"status": "ok"}
