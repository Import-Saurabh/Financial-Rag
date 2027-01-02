"""
backend/auth.py — Role-Based Authentication & Token Management (RBAC)
Supports 'admin' and 'user' roles with PBKDF2-HMAC-SHA256 hashing, signed tokens
with `jti` revocation tracking, and MySQL (`nifty_rag_users`) backing with JSON fallback.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import os
import secrets
import time
from pathlib import Path
from typing import Any, Dict, Optional

log = logging.getLogger(__name__)

USERS_FILE = Path(__file__).resolve().parent / "data" / "users.json"
_EPHEMERAL_JWT_SECRET: Optional[str] = None


def _get_jwt_secret() -> str:
    """Return signing secret from JWT_SECRET env var; never fall back to a hardcoded secret."""
    global _EPHEMERAL_JWT_SECRET
    env_secret = os.getenv("JWT_SECRET", "").strip()
    if env_secret:
        return env_secret
    if os.getenv("FINRAG_ENV", "").strip().lower() == "production":
        raise RuntimeError("JWT_SECRET environment variable must be set in production.")
    if _EPHEMERAL_JWT_SECRET is None:
        _EPHEMERAL_JWT_SECRET = secrets.token_hex(32)
        log.warning(
            "[auth] JWT_SECRET is not set — using an ephemeral random secret for this process. "
            "Set JWT_SECRET in .env to persist sessions across restarts."
        )
    return _EPHEMERAL_JWT_SECRET


def _hash_password(password: str, salt: Optional[str] = None) -> str:
    """Hash a password with PBKDF2-HMAC-SHA256."""
    if not salt:
        salt = secrets.token_hex(16)
    hashed = hashlib.pbkdf2_hmac(
        "sha256", password.encode("utf-8"), salt.encode("utf-8"), 100_000
    ).hex()
    return f"{salt}${hashed}"


def _verify_password(password: str, stored_hash: str) -> bool:
    """Verify password against stored salt$hash."""
    try:
        salt, expected_hash = stored_hash.split("$", 1)
        actual_hash = hashlib.pbkdf2_hmac(
            "sha256", password.encode("utf-8"), salt.encode("utf-8"), 100_000
        ).hex()
        return hmac.compare_digest(actual_hash, expected_hash)
    except Exception:
        return False


def _create_token(payload: Dict[str, Any], expires_in_seconds: int = 86400 * 7) -> str:
    """Generate a signed URL-safe token with unique `jti` and expiration."""
    now = int(time.time())
    data = {
        "username": payload["username"],
        "name": payload.get("name", payload["username"]),
        "email": payload.get("email", ""),
        "role": payload.get("role", "user"),
        "jti": secrets.token_hex(16),
        "iat": now,
        "exp": now + expires_in_seconds,
    }

    encoded_payload = base64.urlsafe_b64encode(json.dumps(data).encode()).decode().rstrip("=")
    signature = hmac.new(
        _get_jwt_secret().encode(), encoded_payload.encode(), hashlib.sha256
    ).hexdigest()
    return f"{encoded_payload}.{signature}"


def _decode_and_verify_token(token: str) -> Optional[Dict[str, Any]]:
    """Verify signature, expiration, and optional MySQL session revocation."""
    try:
        if "." not in token:
            return None
        encoded_payload, signature = token.split(".", 1)

        expected_sig = hmac.new(
            _get_jwt_secret().encode(), encoded_payload.encode(), hashlib.sha256
        ).hexdigest()
        if not hmac.compare_digest(signature, expected_sig):
            return None

        padded = encoded_payload + "=" * ((4 - len(encoded_payload) % 4) % 4)
        payload = json.loads(base64.urlsafe_b64decode(padded.encode()).decode())

        if payload.get("exp", 0) < time.time():
            return None

        jti = payload.get("jti")
        if jti:
            try:
                from db import user_db
                if user_db.is_mysql_available() and not user_db.is_session_token_valid(jti):
                    return None
            except Exception:
                pass

        return payload
    except Exception as exc:
        log.debug(f"[auth] Token verification failed: {exc}")
        return None


class UserManager:
    def __init__(self) -> None:
        self.file_path = USERS_FILE
        self._ensure_users_file()

    def _ensure_users_file(self) -> None:
        self.file_path.parent.mkdir(parents=True, exist_ok=True)
        if not self.file_path.exists():
            with open(self.file_path, "w", encoding="utf-8") as f:
                json.dump({}, f, indent=2)

    def _load_users(self) -> Dict[str, Any]:
        try:
            with open(self.file_path, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return {}

    def _save_users(self, users: Dict[str, Any]) -> None:
        with open(self.file_path, "w", encoding="utf-8") as f:
            json.dump(users, f, indent=2)

    def authenticate(self, username: str, password: str) -> Optional[Dict[str, Any]]:
        clean = username.lower().strip()
        try:
            from db import user_db
            if user_db.is_mysql_available():
                row = user_db.get_user_by_username(clean, include_hash=True)
                if row and _verify_password(password, row["password_hash"]):
                    user_db.touch_user_login(clean)
                    return {
                        "username": row["username"],
                        "name": row["name"],
                        "email": row["email"],
                        "role": row["role"],
                    }
                if row:
                    return None
        except Exception as exc:
            log.debug(f"[auth] MySQL authenticate fallback to JSON: {exc}")

        users = self._load_users()
        user = users.get(clean)
        if not user or not _verify_password(password, user["password_hash"]):
            return None

        return {
            "username": user["username"],
            "name": user.get("name", user["username"]),
            "email": user.get("email", ""),
            "role": user.get("role", "user"),
        }

    def register(
        self,
        username: str,
        password: str,
        name: str = "",
        role: str = "user",
        *,
        allow_admin_role: bool = False,
    ) -> Optional[Dict[str, Any]]:
        u_clean = username.lower().strip()
        if not u_clean:
            return None
        pwd_hash = _hash_password(password)
        safe_role = role if (allow_admin_role and role in ("admin", "user")) else "user"
        safe_name = name.strip() or u_clean.capitalize()
        safe_email = f"{u_clean}@niftyrag.local"

        try:
            from db import user_db
            if user_db.is_mysql_available():
                created = user_db.create_user(
                    username=u_clean,
                    password_hash=pwd_hash,
                    full_name=safe_name,
                    email=safe_email,
                    role=safe_role,
                )
                return created
        except Exception as exc:
            log.debug(f"[auth] MySQL register fallback to JSON: {exc}")

        users = self._load_users()
        if u_clean in users:
            return None

        user_data = {
            "username": u_clean,
            "name": safe_name,
            "email": safe_email,
            "role": safe_role,
            "password_hash": pwd_hash,
            "created_at": time.time(),
        }
        users[u_clean] = user_data
        self._save_users(users)

        return {
            "username": user_data["username"],
            "name": user_data["name"],
            "email": user_data["email"],
            "role": user_data["role"],
        }

    def get_user(self, username: str) -> Optional[Dict[str, Any]]:
        clean = username.lower().strip()
        try:
            from db import user_db
            if user_db.is_mysql_available():
                row = user_db.get_user_by_username(clean)
                if row:
                    return {
                        "username": row["username"],
                        "name": row["name"],
                        "email": row["email"],
                        "role": row["role"],
                    }
        except Exception:
            pass

        users = self._load_users()
        user = users.get(clean)
        if not user:
            return None
        return {
            "username": user["username"],
            "name": user.get("name", user["username"]),
            "email": user.get("email", ""),
            "role": user.get("role", "user"),
        }


_user_manager = UserManager()


def _record_session_if_mysql(username: str, token: str) -> None:
    try:
        from db import user_db
        if not user_db.is_mysql_available():
            return
        payload = _decode_and_verify_token(token)
        if payload and payload.get("jti"):
            user_db.register_session_token(
                username=username,
                token_jti=payload["jti"],
                expires_at_epoch=int(payload.get("exp", time.time() + 86400)),
            )
    except Exception:
        pass


def login_user(username: str, password: str) -> Optional[Dict[str, Any]]:
    user = _user_manager.authenticate(username, password)
    if not user:
        return None
    token = _create_token(user)
    _record_session_if_mysql(user["username"], token)
    return {"token": token, "user": user}


def register_user(
    username: str,
    password: str,
    name: str = "",
    role: str = "user",
    *,
    allow_admin_role: bool = False,
) -> Optional[Dict[str, Any]]:
    user = _user_manager.register(
        username,
        password,
        name=name,
        role=role,
        allow_admin_role=allow_admin_role,
    )
    if not user:
        return None
    token = _create_token(user)
    _record_session_if_mysql(user["username"], token)
    return {"token": token, "user": user}


def logout_token(token: str) -> bool:
    """Revoke a session token in MySQL user_sessions when available."""
    payload = _decode_and_verify_token(token)
    if not payload or not payload.get("jti"):
        return False
    try:
        from db import user_db
        if user_db.is_mysql_available():
            return user_db.revoke_session_token(payload["jti"])
    except Exception:
        pass
    return True


def verify_auth_token(token: str) -> Optional[Dict[str, Any]]:
    decoded = _decode_and_verify_token(token)
    if decoded:
        return decoded
    # Also accept raw Clerk session JWTs if a client sends one directly
    clerk_claims = verify_clerk_token(token)
    if clerk_claims:
        return _user_manager.get_or_create_clerk_user(clerk_claims)
    return None


# ─────────────────────────────────────────────────────────────
# Clerk Authentication (JWKS JWT Verification + User Sync)
# ─────────────────────────────────────────────────────────────
_clerk_jwk_client = None
_clerk_jwk_url_cached = ""


def _decode_clerk_publishable_domain(pk: str) -> str:
    """Extract Frontend API domain from a Clerk publishable key (pk_test_... / pk_live_...)."""
    raw = pk.strip()
    for prefix in ("pk_test_", "pk_live_"):
        if raw.startswith(prefix):
            b64 = raw[len(prefix):]
            padded = b64 + "=" * ((4 - len(b64) % 4) % 4)
            try:
                domain = base64.b64decode(padded.encode("utf-8")).decode("utf-8").rstrip("$").strip()
                if "." in domain:
                    return domain
            except Exception:
                return ""
    return ""


def _resolve_clerk_jwks_url() -> str:
    explicit = os.getenv("CLERK_JWKS_URL", "").strip()
    if explicit:
        return explicit

    issuer = os.getenv("CLERK_ISSUER", "").strip()
    if issuer:
        return f"{issuer.rstrip('/')}/.well-known/jwks.json"

    pk = (
        os.getenv("CLERK_PUBLISHABLE_KEY", "").strip()
        or os.getenv("VITE_CLERK_PUBLISHABLE_KEY", "").strip()
    )
    domain = _decode_clerk_publishable_domain(pk)
    if domain:
        return f"https://{domain}/.well-known/jwks.json"
    return ""


def is_clerk_auth_enabled() -> bool:
    return bool(_resolve_clerk_jwks_url() or os.getenv("CLERK_SECRET_KEY", "").strip())


def _get_clerk_jwk_client():
    global _clerk_jwk_client, _clerk_jwk_url_cached
    jwks_url = _resolve_clerk_jwks_url()
    if not jwks_url:
        return None
    if _clerk_jwk_client is not None and _clerk_jwk_url_cached == jwks_url:
        return _clerk_jwk_client
    try:
        from jwt import PyJWKClient
        _clerk_jwk_client = PyJWKClient(jwks_url, cache_keys=True)
        _clerk_jwk_url_cached = jwks_url
        return _clerk_jwk_client
    except Exception as exc:
        log.warning(f"[auth] Failed to initialize Clerk PyJWKClient: {exc}")
        return None


def _fetch_clerk_user_profile(clerk_user_id: str) -> Dict[str, Any]:
    """Fetch authoritative email, verification status, and name from Clerk Backend API."""
    secret = os.getenv("CLERK_SECRET_KEY", "").strip()
    if not secret or not clerk_user_id:
        return {}
    try:
        import httpx
        resp = httpx.get(
            f"https://api.clerk.com/v1/users/{clerk_user_id}",
            headers={"Authorization": f"Bearer {secret}"},
            timeout=5.0,
        )
        if resp.status_code != 200:
            return {}
        data = resp.json()
        primary_id = data.get("primary_email_address_id")
        email = ""
        email_verified = False
        for addr in data.get("email_addresses") or []:
            if addr.get("id") == primary_id:
                email = addr.get("email_address", "")
                verification = addr.get("verification") or {}
                email_verified = verification.get("status") == "verified"
                break
        if not email and data.get("email_addresses"):
            first_addr = data["email_addresses"][0]
            email = first_addr.get("email_address", "")
            verification = first_addr.get("verification") or {}
            email_verified = verification.get("status") == "verified"
        full_name = " ".join(
            part for part in [data.get("first_name"), data.get("last_name")] if part
        ).strip()
        if not full_name:
            full_name = data.get("username") or ""
        return {
            "email": email.lower().strip(),
            "email_verified": email_verified,
            "name": full_name,
        }
    except Exception as exc:
        log.debug(f"[auth] Clerk user profile fetch failed: {exc}")
        return {}


def verify_clerk_token(token: str) -> Optional[Dict[str, Any]]:
    """Verify a Clerk session JWT using Clerk's JWKS endpoint (RS256)."""
    if not token or token.count(".") != 2:
        return None
    jwk_client = _get_clerk_jwk_client()
    if jwk_client is None:
        return None
    try:
        import jwt
        signing_key = jwk_client.get_signing_key_from_jwt(token)
        issuer = os.getenv("CLERK_ISSUER", "").strip() or None
        decode_kwargs: Dict[str, Any] = {
            "algorithms": ["RS256"],
            "options": {"verify_aud": False},
        }
        if issuer:
            decode_kwargs["issuer"] = issuer
        claims = jwt.decode(token, signing_key.key, **decode_kwargs)
        if claims and claims.get("sub"):
            return claims
    except Exception as exc:
        log.debug(f"[auth] Clerk JWT verification failed: {exc}")
    return None


def _derive_clerk_username(clerk_uid: str) -> str:
    """Create a deterministic, collision-free username keyed strictly by Clerk user ID."""
    clean_uid = "".join(ch for ch in clerk_uid.lower() if ch.isalnum() or ch == "_")
    return f"clerk_{clean_uid[:50]}"


def _get_or_create_clerk_user(self, claims: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Provision or look up a Clerk user using ONLY verified claims or Clerk Backend API."""
    clerk_uid = str(claims.get("sub") or "").strip()
    if not clerk_uid:
        return None

    verified_email = ""
    if claims.get("email") and claims.get("email_verified") is True:
        verified_email = str(claims["email"]).strip().lower()
    display_name = str(claims.get("name") or "").strip()

    if not verified_email or not display_name:
        profile = _fetch_clerk_user_profile(clerk_uid)
        if not verified_email and profile.get("email") and profile.get("email_verified") is True:
            verified_email = str(profile["email"]).strip().lower()
        display_name = display_name or str(profile.get("name") or "").strip()

    if not display_name:
        display_name = verified_email.split("@", 1)[0] if verified_email else f"User {clerk_uid[-6:]}"

    admin_emails = {
        e.strip().lower()
        for e in os.getenv("CLERK_ADMIN_EMAILS", "").split(",")
        if e.strip()
    }
    target_role = "admin" if (verified_email and verified_email in admin_emails) else "user"
    username = _derive_clerk_username(clerk_uid)

    try:
        from db import user_db
        if user_db.is_mysql_available():
            # Always match by this user's own Clerk ID first; link by email ONLY if verified.
            existing = user_db.get_user_by_username(username)
            if not existing and verified_email:
                existing = user_db.get_user_by_email(verified_email)
            if existing:
                effective_role = existing["role"]
                if admin_emails and effective_role != target_role:
                    user_db.update_user_role(existing["username"], target_role)
                    effective_role = target_role
                user_db.touch_user_login(existing["username"])
                return {
                    "username": existing["username"],
                    "name": display_name or existing["name"],
                    "email": verified_email or existing["email"],
                    "role": effective_role,
                }

            created = user_db.create_user(
                username=username,
                password_hash=_hash_password(secrets.token_urlsafe(32)),
                full_name=display_name,
                email=verified_email or f"{username}@clerk.local",
                role=target_role,
            )
            if created:
                user_db.touch_user_login(created["username"])
                return {
                    "username": created["username"],
                    "name": created["name"],
                    "email": created["email"],
                    "role": created["role"],
                }
    except Exception as exc:
        log.debug(f"[auth] MySQL Clerk sync fallback to JSON: {exc}")

    users = self._load_users()
    existing_json = users.get(username)
    if not existing_json and verified_email:
        for u in users.values():
            if str(u.get("email", "")).lower() == verified_email:
                existing_json = u
                break

    if existing_json:
        effective_role = existing_json.get("role", "user")
        if admin_emails and effective_role != target_role:
            existing_json["role"] = target_role
            self._save_users(users)
            effective_role = target_role
        return {
            "username": existing_json["username"],
            "name": display_name or existing_json.get("name", existing_json["username"]),
            "email": verified_email or existing_json.get("email", ""),
            "role": effective_role,
        }

    user_data = {
        "username": username,
        "name": display_name,
        "email": verified_email or f"{username}@clerk.local",
        "role": target_role,
        "password_hash": _hash_password(secrets.token_urlsafe(32)),
        "clerk_uid": clerk_uid,
        "created_at": time.time(),
    }
    users[username] = user_data
    self._save_users(users)
    return {
        "username": user_data["username"],
        "name": user_data["name"],
        "email": user_data["email"],
        "role": user_data["role"],
    }


UserManager.get_or_create_clerk_user = _get_or_create_clerk_user


def login_with_clerk(clerk_token: str) -> Optional[Dict[str, Any]]:
    """Verify a Clerk session JWT, provision/sync the user from trusted sources, and mint a session token."""
    claims = verify_clerk_token(clerk_token)
    if not claims:
        return None
    user = _user_manager.get_or_create_clerk_user(claims)
    if not user:
        return None
    token = _create_token(user)
    _record_session_if_mysql(user["username"], token)
    return {"token": token, "user": user}
