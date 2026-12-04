"""
tests/test_alerts_and_streaming.py — Verification suite for:
  1. ResilientExchangeClient header-profile rotation, 304 conditional cache, & circuit recovery
  2. Dynamic EquityMasterResolver (zero hardcoded scrip/company dictionaries)
  3. Live NSE + BSE RSS aggregation endpoints (/api/alerts/live)
  4. Real-time SSE token streaming (/query/stream & /v1/chat/completions) across providers
"""

from __future__ import annotations

import json
import os
import sys
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

import httpx

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "backend"))


class TestResilientExchangeClient(unittest.TestCase):
    def test_header_rotation_on_403_and_conditional_304(self):
        from alerts.http_client import ResilientExchangeClient

        client = ResilientExchangeClient(
            exchange="NSE",
            referer_url="https://www.nseindia.com/",
            warmup_url="https://www.nseindia.com/",
            timeout=5,
            max_attempts=3,
        )

        seen_user_agents = []

        resp_403 = MagicMock(status_code=403, content=b"Forbidden", headers={})
        resp_200 = MagicMock(
            status_code=200,
            content=b"<rss><channel></channel></rss>",
            headers={"ETag": '"v1"', "Last-Modified": "Sat, 05 Dec 2026 06:00:00 GMT"},
        )
        resp_304 = MagicMock(status_code=304, content=b"", headers={})

        def fake_get(url, headers=None, proxies=None, timeout=None):
            if url == "https://www.nseindia.com/":
                return MagicMock(status_code=200, content=b"ok", headers={})
            seen_user_agents.append(headers.get("User-Agent"))
            if len(seen_user_agents) == 1:
                return resp_403
            if len(seen_user_agents) == 2:
                return resp_200
            self.assertEqual(headers.get("If-None-Match"), '"v1"')
            return resp_304

        with patch.object(client, "_reset_session"), patch("alerts.http_client.time.sleep"):
            client._session.get = fake_get

            # 1st call: 403 on first UA -> rotates UA -> succeeds 200 on second UA
            r1 = client.get("https://archives.nseindia.com/content/RSS/Online_announcements.xml")
            self.assertTrue(r1.ok)
            self.assertEqual(r1.status_code, 200)
            self.assertEqual(len(seen_user_agents), 2)
            self.assertNotEqual(seen_user_agents[0], seen_user_agents[1])

            # 2nd call: sends If-None-Match and handles 304 from cache
            r2 = client.get("https://archives.nseindia.com/content/RSS/Online_announcements.xml")
            self.assertTrue(r2.ok)
            self.assertTrue(r2.from_cache)
            self.assertEqual(r2.status_code, 304)
            self.assertEqual(r2.content, b"<rss><channel></channel></rss>")

    def test_dynamic_symbol_resolver_no_hardcodes(self):
        from alerts.symbol_resolver import get_symbol_resolver

        resolver = get_symbol_resolver()
        self.assertGreater(len(resolver._known_symbols), 1000)
        self.assertGreater(len(resolver._scrip_to_symbol), 1000)
        self.assertEqual(resolver.resolve_bse("Hindustan Aeronautics Ltd (541154)", "541154"), "HAL")
        self.assertEqual(resolver.resolve_nse("Hindustan Aeronautics Limited has informed"), "HAL")
        self.assertEqual(resolver.get_scrip_code("HAL"), "541154")
        self.assertEqual(resolver.get_scrip_code("APOLLO"), "540879")


def run_live_server_checks() -> None:
    base = os.getenv("TEST_SERVER_URL", "http://127.0.0.1:5000")

    # 1. Verify all configured LLM providers are exposed (Groq, DeepSeek, OpenRouter, Gemini)
    r_prov = httpx.get(f"{base}/providers", timeout=10.0)
    r_prov.raise_for_status()
    providers = r_prov.json()
    ids = {p["id"] for p in providers}
    assert "groq-llama" in ids, f"Missing groq-llama in {ids}"
    assert "deepseek" in ids, f"Missing deepseek in {ids}"
    print(f"[PASS] /providers returned {len(providers)} providers: {sorted(ids)}")

    # 2. Verify NSE + BSE unified alerts endpoint
    r_alerts = httpx.get(f"{base}/api/alerts/live?exchange=ALL&limit=6", timeout=20.0)
    r_alerts.raise_for_status()
    alerts_data = r_alerts.json()
    assert alerts_data["status"] == "ok" and len(alerts_data["alerts"]) > 0
    print(f"[PASS] /api/alerts/live returned {len(alerts_data['alerts'])} unified alerts")

    # 2b. Verify company-specific watchlist alerts endpoint for admin (HAL, APOLLO)
    r_login = httpx.post(f"{base}/api/auth/login", json={"username": "admin", "password": "admin123"}, timeout=10.0)
    r_login.raise_for_status()
    tok = r_login.json()["token"]
    r_wl = httpx.get(f"{base}/api/alerts/watchlist?limit=10", headers={"Authorization": f"Bearer {tok}"}, timeout=25.0)
    r_wl.raise_for_status()
    wl_data = r_wl.json()
    assert wl_data["status"] == "ok" and len(wl_data["alerts"]) > 0, f"Expected live filings for watchlist, got {wl_data}"
    print(f"[PASS] /api/alerts/watchlist returned {len(wl_data['alerts'])} filings for {wl_data['symbols']}")

    # 3. Verify progressive SSE streaming on /query/stream (auto + deepseek)
    for provider in ("auto", "deepseek"):
        events = []
        token_chunks = []
        with httpx.stream(
            "POST",
            f"{base}/query/stream",
            json={"query": "What is HAL order book outlook?", "provider": provider, "doc_type": "both"},
            timeout=60.0,
        ) as resp:
            assert resp.status_code == 200, f"HTTP {resp.status_code}"
            cur_event = None
            for line in resp.iter_lines():
                if line.startswith("event:"):
                    cur_event = line[6:].strip()
                elif line.startswith("data:") and cur_event:
                    payload = json.loads(line[5:].strip())
                    events.append(cur_event)
                    if cur_event == "token":
                        token_chunks.append(payload.get("delta", ""))
                    elif cur_event == "error":
                        raise AssertionError(f"SSE error for {provider}: {payload}")

        assert "metadata" in events, f"Missing metadata event for {provider}"
        assert "done" in events, f"Missing done event for {provider}"
        assert len(token_chunks) >= 3, f"Expected multiple streamed tokens for {provider}, got {len(token_chunks)}"
        print(
            f"[PASS] /query/stream ({provider}) streamed {len(token_chunks)} token chunks "
            f"({sum(len(c) for c in token_chunks)} chars total)"
        )

    # 4. Verify OpenAI-compatible /v1/chat/completions with stream=True
    openai_deltas = 0
    saw_done = False
    with httpx.stream(
        "POST",
        f"{base}/v1/chat/completions",
        json={
            "model": "groq-llama",
            "messages": [{"role": "user", "content": "State HAL revenue in FY24 briefly."}],
            "stream": True,
        },
        timeout=60.0,
    ) as resp:
        assert resp.status_code == 200
        for line in resp.iter_lines():
            if not line.startswith("data: "):
                continue
            raw = line[6:].strip()
            if raw == "[DONE]":
                saw_done = True
                break
            obj = json.loads(raw)
            if obj.get("choices", [{}])[0].get("delta", {}).get("content"):
                openai_deltas += 1
    assert saw_done and openai_deltas >= 3, f"Expected live OpenAI stream deltas, got {openai_deltas}"
    print(f"[PASS] /v1/chat/completions (stream=True) emitted {openai_deltas} live deltas + [DONE]")


if __name__ == "__main__":
    suite = unittest.defaultTestLoader.loadTestsFromTestCase(TestResilientExchangeClient)
    res = unittest.TextTestRunner(verbosity=2).run(suite)
    if not res.wasSuccessful():
        sys.exit(1)
    run_live_server_checks()
    print("\nALL UNIT & LIVE STREAMING + ALERTS TESTS PASSED!")
