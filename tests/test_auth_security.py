"""Security regression tests for Clerk auth, local auth, admin RBAC, and backdoor removal."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

BACKEND_DIR = Path(__file__).resolve().parent.parent / "backend"
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

import auth as auth_mod  # noqa: E402
import server  # noqa: E402


def _make_temp_user_manager(tmp_dir: str) -> auth_mod.UserManager:
    mgr = auth_mod.UserManager()
    mgr.file_path = Path(tmp_dir) / "users.json"
    mgr._ensure_users_file()
    return mgr


class TestAuthSecurity(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.mgr = _make_temp_user_manager(self.tmp.name)
        self.client = TestClient(server.app)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_legacy_api_login_backdoor_removed(self) -> None:
        res = self.client.post("/api/login", json={"username": "admin", "password": "admin123"})
        self.assertIn(res.status_code, (404, 405))

    def test_fresh_users_file_has_no_default_admin123_or_user123(self) -> None:
        users = json.loads(self.mgr.file_path.read_text(encoding="utf-8"))
        self.assertEqual(users, {})
        self.assertIsNone(self.mgr.authenticate("admin", "admin123"))
        self.assertIsNone(self.mgr.authenticate("user", "user123"))

    def test_hardcoded_jwt_secret_cannot_forge_token(self) -> None:
        payload = {
            "username": "admin",
            "name": "Forged",
            "email": "admin@local",
            "role": "admin",
            "jti": "forgedjti",
            "iat": int(time.time()),
            "exp": int(time.time()) + 3600,
        }
        encoded = base64.urlsafe_b64encode(json.dumps(payload).encode()).decode().rstrip("=")
        bad_sig = hmac.new(
            b"nifty_rag_super_secret_signing_key_2026",
            encoded.encode(),
            hashlib.sha256,
        ).hexdigest()
        forged = f"{encoded}.{bad_sig}"
        with patch.dict(os.environ, {"JWT_SECRET": ""}, clear=False):
            # Even with JWT_SECRET unset, an ephemeral CSPRNG secret is used — never the hardcoded key.
            self.assertIsNone(auth_mod._decode_and_verify_token(forged))

    def test_production_requires_jwt_secret(self) -> None:
        with patch.dict(os.environ, {"JWT_SECRET": "", "FINRAG_ENV": "production"}, clear=False):
            with self.assertRaises(RuntimeError):
                auth_mod._get_jwt_secret()

    def test_clerk_ignores_request_body_email_spoofing(self) -> None:
        # Seed an existing admin account with a known email
        self.mgr.register("seeded_admin", "strong_random_pw!", name="Admin", role="admin", allow_admin_role=True)
        users = self.mgr._load_users()
        users["seeded_admin"]["email"] = "owner@example.com"
        self.mgr._save_users(users)

        attacker_claims = {"sub": "user_attacker_123"}
        with patch.object(auth_mod, "_user_manager", self.mgr), \
             patch("routers.auth.is_clerk_auth_enabled", return_value=True), \
             patch.object(auth_mod, "verify_clerk_token", return_value=attacker_claims), \
             patch.object(auth_mod, "_fetch_clerk_user_profile", return_value={}), \
             patch("db.user_db.is_mysql_available", return_value=False), \
             patch.dict(os.environ, {"CLERK_ADMIN_EMAILS": "owner@example.com"}, clear=False):
            res = self.client.post(
                "/api/auth/clerk",
                json={
                    "token": "fake.clerk.jwt",
                    "email": "owner@example.com",
                    "name": "Spoofed Admin",
                },
            )
        self.assertEqual(res.status_code, 200)
        user = res.json()["user"]
        self.assertEqual(user["role"], "user")
        self.assertNotEqual(user["username"], "seeded_admin")
        self.assertNotEqual(user["email"], "owner@example.com")

    def test_clerk_unverified_api_email_cannot_hijack_admin(self) -> None:
        self.mgr.register("seeded_admin", "strong_random_pw!", name="Admin", role="admin", allow_admin_role=True)
        users = self.mgr._load_users()
        users["seeded_admin"]["email"] = "owner@example.com"
        self.mgr._save_users(users)

        with patch.object(auth_mod, "_user_manager", self.mgr), \
             patch("routers.auth.is_clerk_auth_enabled", return_value=True), \
             patch.object(auth_mod, "verify_clerk_token", return_value={"sub": "user_unverified"}), \
             patch.object(
                 auth_mod,
                 "_fetch_clerk_user_profile",
                 return_value={"email": "owner@example.com", "email_verified": False, "name": "Unverified"},
             ), \
             patch("db.user_db.is_mysql_available", return_value=False), \
             patch.dict(os.environ, {"CLERK_ADMIN_EMAILS": "owner@example.com"}, clear=False):
            res = self.client.post("/api/auth/clerk", json={"token": "fake.clerk.jwt"})
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json()["user"]["role"], "user")
        self.assertNotEqual(res.json()["user"]["username"], "seeded_admin")

    def test_clerk_verified_admin_email_grants_admin(self) -> None:
        with patch.object(auth_mod, "_user_manager", self.mgr), \
             patch("routers.auth.is_clerk_auth_enabled", return_value=True), \
             patch.object(auth_mod, "verify_clerk_token", return_value={"sub": "user_owner"}), \
             patch.object(
                 auth_mod,
                 "_fetch_clerk_user_profile",
                 return_value={"email": "owner@example.com", "email_verified": True, "name": "Owner"},
             ), \
             patch("db.user_db.is_mysql_available", return_value=False), \
             patch.dict(os.environ, {"CLERK_ADMIN_EMAILS": "owner@example.com"}, clear=False):
            res = self.client.post("/api/auth/clerk", json={"token": "fake.clerk.jwt"})
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json()["user"]["role"], "admin")
        self.assertEqual(res.json()["user"]["email"], "owner@example.com")

    def test_register_cannot_self_assign_admin_role(self) -> None:
        with patch.object(auth_mod, "_user_manager", self.mgr), \
             patch("db.user_db.is_mysql_available", return_value=False), \
             patch.dict(os.environ, {"ALLOW_LOCAL_AUTH": "true"}, clear=False):
            res = self.client.post(
                "/api/auth/register",
                json={"username": "evil", "password": "pw123456", "name": "Evil", "role": "admin"},
            )
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json()["user"]["role"], "user")

    def test_local_auth_disabled_when_clerk_enabled_by_default(self) -> None:
        with patch("routers.auth.is_clerk_auth_enabled", return_value=True), \
             patch.dict(os.environ, {"ALLOW_LOCAL_AUTH": ""}, clear=False):
            r_reg = self.client.post(
                "/api/auth/register",
                json={"username": "bypass", "password": "pw123456"},
            )
            r_login = self.client.post(
                "/api/auth/login",
                json={"username": "bypass", "password": "pw123456"},
            )
        self.assertEqual(r_reg.status_code, 403)
        self.assertEqual(r_login.status_code, 403)

    def test_admin_routes_require_auth_and_admin_role(self) -> None:
        protected = [
            ("GET", "/api/admin/stats", None),
            ("GET", "/api/admin/providers/config", None),
            ("POST", "/api/admin/providers/config", {"primary_provider": "deepseek", "providers": {}}),
            ("GET", "/api/admin/whatsapp/users", None),
            ("GET", "/api/admin/whatsapp/watchlists", None),
            ("POST", "/api/admin/whatsapp/limit", {"phone": "911234567890", "limit": 5000}),
            ("GET", "/api/admin/documents", None),
            ("POST", "/api/admin/documents/ingest", {"filename": "x.pdf"}),
            ("POST", "/api/ingest", {"filename": "x.pdf"}),
            ("POST", "/api/admin/reindex", None),
            ("GET", "/api/admin/screener/search?symbol=TCS", None),
            ("POST", "/api/alerts/broadcast", {"alert": {"symbol": "TCS"}}),
            ("POST", "/api/alerts/sync-calendar", {"alert": {"symbol": "TCS"}}),
        ]

        # 1. Unauthenticated -> 401
        for method, path, body in protected:
            res = self.client.request(method, path, json=body)
            self.assertEqual(res.status_code, 401, f"{method} {path} should return 401, got {res.status_code}")

        # 2. Regular 'user' token -> 403
        user_token = auth_mod._create_token(
            {"username": "normal_user", "name": "Normal", "email": "u@example.com", "role": "user"}
        )
        headers = {"Authorization": f"Bearer {user_token}"}
        with patch("db.user_db.is_mysql_available", return_value=False):
            for method, path, body in protected:
                res = self.client.request(method, path, json=body, headers=headers)
                self.assertEqual(res.status_code, 403, f"{method} {path} should return 403, got {res.status_code}")


if __name__ == "__main__":
    unittest.main()
