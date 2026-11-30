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

JWT_SECRET = os.getenv("JWT_SECRET", "nifty_rag_super_secret_signing_key_2026")
USERS_FILE = Path(__file__).resolve().parent / "data" / "users.json"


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
        JWT_SECRET.encode(), encoded_payload.encode(), hashlib.sha256
    ).hexdigest()
    return f"{encoded_payload}.{signature}"


def _decode_and_verify_token(token: str) -> Optional[Dict[str, Any]]:
    """Verify signature, expiration, and optional MySQL session revocation."""
    try:
        if "." not in token:
            return None
        encoded_payload, signature = token.split(".", 1)

        expected_sig = hmac.new(
            JWT_SECRET.encode(), encoded_payload.encode(), hashlib.sha256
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


def _seed_default_mysql_users() -> None:
    """Ensure default admin & user rows exist when MySQL initializes cleanly."""
    from db import user_db
    if not user_db.get_user_by_username("admin"):
        user_db.create_user(
            username="admin",
            password_hash=_hash_password("admin123"),
            full_name="Nifty Senior Admin",
            email="admin@niftyrag.local",
            role="admin",
        )
    if not user_db.get_user_by_username("user"):
        user_db.create_user(
            username="user",
            password_hash=_hash_password("user123"),
            full_name="Research Analyst",
            email="analyst@niftyrag.local",
            role="user",
        )


class UserManager:
    def __init__(self) -> None:
        self.file_path = USERS_FILE
        self._ensure_users_file()

    def _ensure_users_file(self) -> None:
        self.file_path.parent.mkdir(parents=True, exist_ok=True)
        if not self.file_path.exists():
            default_users = {
                "admin": {
                    "username": "admin",
                    "name": "Nifty Senior Admin",
                    "email": "admin@niftyrag.local",
                    "role": "admin",
                    "password_hash": _hash_password("admin123"),
                    "created_at": time.time(),
                },
                "user": {
                    "username": "user",
                    "name": "Research Analyst",
                    "email": "analyst@niftyrag.local",
                    "role": "user",
                    "password_hash": _hash_password("user123"),
                    "created_at": time.time(),
                },
            }
            with open(self.file_path, "w", encoding="utf-8") as f:
                json.dump(default_users, f, indent=2)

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
                _seed_default_mysql_users()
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

    def register(self, username: str, password: str, name: str = "", role: str = "user") -> Optional[Dict[str, Any]]:
        u_clean = username.lower().strip()
        if not u_clean:
            return None
        pwd_hash = _hash_password(password)
        safe_role = role if role in ("admin", "user") else "user"
        safe_name = name.strip() or u_clean.capitalize()
        safe_email = f"{u_clean}@niftyrag.local"

        try:
            from db import user_db
            if user_db.is_mysql_available():
                _seed_default_mysql_users()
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


def register_user(username: str, password: str, name: str = "", role: str = "user") -> Optional[Dict[str, Any]]:
    user = _user_manager.register(username, password, name=name, role=role)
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
    return _decode_and_verify_token(token)
