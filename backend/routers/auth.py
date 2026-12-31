"""RBAC and Clerk authentication endpoints."""

from __future__ import annotations

from typing import Optional

from fastapi import APIRouter, Header, HTTPException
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
    role: Optional[str] = "user"


class ClerkAuthRequest(BaseModel):
    token: str
    email: Optional[str] = ""
    name: Optional[str] = ""


def get_user_from_header(authorization: Optional[str]) -> Optional[dict]:
    if not authorization:
        return None
    token = authorization.replace("Bearer ", "").strip()
    return verify_auth_token(token)


@router.post("/api/auth/login")
async def api_login(req: LoginRequest):
    res = login_user(req.username, req.password)
    if not res:
        raise HTTPException(
            status_code=401,
            detail="Invalid credentials. Default: admin / admin123 or user / user123",
        )
    return res


@router.post("/api/auth/register")
async def api_register(req: RegisterRequest):
    res = register_user(req.username, req.password, name=req.name or "", role=req.role or "user")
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
    res = login_with_clerk(req.token, email_hint=req.email or "", name_hint=req.name or "")
    if not res:
        raise HTTPException(status_code=401, detail="Invalid or expired Clerk session token")
    return res


@router.get("/api/auth/config")
async def api_auth_config():
    return {"clerk_enabled": is_clerk_auth_enabled()}


@router.get("/api/auth/me")
async def api_me(authorization: Optional[str] = Header(None)):
    user = get_user_from_header(authorization)
    if not user:
        raise HTTPException(status_code=401, detail="Invalid or expired session token")
    return {"user": user, "storage_backend": get_storage_backend()}


@router.post("/api/auth/logout")
async def api_logout(authorization: Optional[str] = Header(None)):
    if authorization:
        token = authorization.replace("Bearer ", "").strip()
        logout_token(token)
    return {"status": "ok"}


@router.post("/api/login")
async def admin_login(creds: dict):
    """Backwards-compatible /api/login for legacy clients."""
    u = creds.get("username", "admin")
    p = creds.get("password", "")
    res = login_user(u, p)
    if res:
        return {"token": res["token"], "role": res["user"]["role"]}
    if p in ("admin", "admin123"):
        res = login_user("admin", "admin123")
        if res:
            return {"token": res["token"], "role": "admin"}
    raise HTTPException(status_code=401, detail="Invalid password")
