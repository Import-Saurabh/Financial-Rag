"""Unit and endpoint tests for Admin LLM Provider Keys, Models, and DeepSeek Primary Routing."""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

BACKEND_DIR = Path(__file__).resolve().parent.parent / "backend"
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from config.provider_settings import (  # noqa: E402
    DEFAULT_PRIMARY_PROVIDER,
    get_masked_provider_config,
    save_provider_settings,
)


class TestProviderSettings(unittest.TestCase):
    def setUp(self) -> None:
        self._env_backup = dict(os.environ)

    def tearDown(self) -> None:
        os.environ.clear()
        os.environ.update(self._env_backup)

    def test_save_and_mask_keeps_deepseek_primary_and_plugs_all_providers(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "provider_settings.json"
            saved = save_provider_settings(
                providers={
                    "deepseek": {"api_key": "sk-deepseek-secret-9999", "model": "deepseek-chat"},
                    "groq": {"api_key": "gsk_groq_secret_1234", "model": "llama-3.3-70b-versatile"},
                    "openrouter": {"api_key": "sk-or-secret-5678", "model": "qwen/qwen3-30b-a3b"},
                    "nvidia": {"api_key": "nvapi-secret-4321", "model": "meta/llama-3.3-70b-instruct"},
                    "custom": {
                        "api_key": "sk-custom-8888",
                        "model": "mixtral-8x22b",
                        "base_url": "https://api.together.xyz/v1",
                    },
                },
                settings_path=cfg_path,
            )
            self.assertEqual(saved["primary_provider"], DEFAULT_PRIMARY_PROVIDER)
            self.assertEqual(os.environ["PRIMARY_LLM_PROVIDER"], "deepseek")
            self.assertEqual(os.environ["NVIDIA_API_KEY"], "nvapi-secret-4321")
            self.assertEqual(os.environ["CUSTOM_LLM_BASE_URL"], "https://api.together.xyz/v1")

            masked = get_masked_provider_config(
                healthy_ids={"deepseek", "groq-llama", "nvidia"},
                settings_path=cfg_path,
            )
            self.assertEqual(masked["primary_provider"], "deepseek")
            by_id = {p["id"]: p for p in masked["providers"]}
            self.assertTrue(by_id["deepseek"]["is_primary"])
            self.assertTrue(by_id["deepseek"]["configured"])
            self.assertTrue(by_id["deepseek"]["healthy"])
            self.assertNotIn("9999secret", by_id["deepseek"]["masked_key"])
            self.assertTrue(by_id["deepseek"]["masked_key"].endswith("9999"))
            self.assertEqual(by_id["nvidia"]["model"], "meta/llama-3.3-70b-instruct")
            self.assertEqual(by_id["custom"]["base_url"], "https://api.together.xyz/v1")

            # Clear NVIDIA key
            save_provider_settings(providers={"nvidia": {"clear": True}}, settings_path=cfg_path)
            self.assertNotIn("NVIDIA_API_KEY", os.environ)

    def test_build_provider_catalogue_orders_deepseek_first_and_includes_nvidia_custom(self) -> None:
        from rag.rag_engine import build_provider_catalogue

        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "provider_settings.json"
            save_provider_settings(
                primary_provider="deepseek",
                providers={
                    "deepseek": {"api_key": "sk-ds-12345678", "model": "deepseek-chat"},
                    "groq": {"api_key": "gsk_12345678", "model": "openai/gpt-oss-120b"},
                    "openrouter": {"api_key": "sk-or-12345678", "model": "openrouter/free"},
                    "nvidia": {"api_key": "nvapi-12345678", "model": "nvidia/llama-3.1-nemotron-70b-instruct"},
                    "custom": {
                        "api_key": "sk-cust-12345678",
                        "model": "custom-fin-model",
                        "base_url": "https://example.local/v1",
                    },
                },
                settings_path=cfg_path,
            )

            with patch("config.provider_settings.default_settings_path", return_value=cfg_path):
                cat = build_provider_catalogue()

            self.assertGreaterEqual(len(cat), 5)
            # DeepSeek is primary -> must be first in catalogue
            self.assertEqual(cat[0].provider, "deepseek")
            self.assertEqual(cat[0].model, "deepseek-chat")
            ids = {e.id for e in cat}
            self.assertIn("nvidia", ids)
            self.assertIn("custom", ids)
            nv = next(e for e in cat if e.id == "nvidia")
            self.assertEqual(nv.model, "nvidia/llama-3.1-nemotron-70b-instruct")
            cust = next(e for e in cat if e.id == "custom")
            self.assertEqual(cust.api_url, "https://example.local/v1/chat/completions")

    def test_admin_provider_endpoints_save_mask_and_test(self) -> None:
        from fastapi.testclient import TestClient
        import server
        from routers.auth import require_admin

        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "provider_settings.json"
            server.app.dependency_overrides[require_admin] = lambda: {"username": "test_admin", "role": "admin"}
            try:
                with patch("config.provider_settings.default_settings_path", return_value=cfg_path), \
                     patch("rag.rag_engine.validate_provider", return_value=(True, "")):
                    client = TestClient(server.app)

                    r_post = client.post(
                        "/api/admin/providers/config",
                        json={
                            "primary_provider": "deepseek",
                            "providers": {
                                "deepseek": {"api_key": "sk-ds-live-9876", "model": "deepseek-chat"},
                                "nvidia": {"api_key": "nvapi-live-5432", "model": "meta/llama-3.3-70b-instruct"},
                            },
                        },
                    )
                    self.assertEqual(r_post.status_code, 200)
                    pdata = r_post.json()
                    self.assertEqual(pdata["primary_provider"], "deepseek")
                    by_id = {p["id"]: p for p in pdata["providers"]}
                    self.assertTrue(by_id["deepseek"]["is_primary"])
                    self.assertTrue(by_id["deepseek"]["configured"])
                    self.assertNotIn("sk-ds-live-9876", str(pdata))

                    r_get = client.get("/api/admin/providers/config")
                    self.assertEqual(r_get.status_code, 200)
                    self.assertEqual(r_get.json()["primary_provider"], "deepseek")

                    r_test = client.post("/api/admin/providers/test", json={"provider_id": "nvidia"})
                    self.assertEqual(r_test.status_code, 200)
                    self.assertTrue(r_test.json()["ok"])
            finally:
                server.app.dependency_overrides.pop(require_admin, None)


if __name__ == "__main__":
    unittest.main()
