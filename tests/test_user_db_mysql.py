"""
tests/test_user_db_mysql.py — Comprehensive verification suite for:
  1. Separate MySQL `nifty_rag_users` DDL schema & repository SQL queries (unit/mocked pool)
  2. Cross-tenant isolation (`PermissionError` on cross-user chat append)
  3. Live FastAPI endpoints for incremental chat history, search, rename, delete, & logout
"""

from __future__ import annotations

import os
import sys
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

import httpx

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "backend"))


class TestUserDbMySQLSchemaAndQueries(unittest.TestCase):
    def setUp(self):
        from db import user_db
        user_db.reset_pool_for_tests()

    def tearDown(self):
        from db import user_db
        user_db.reset_pool_for_tests()

    def test_schema_ddl_has_all_9_tables(self):
        from db.user_db import USER_SCHEMA_STMTS

        joined = "\n".join(USER_SCHEMA_STMTS)
        expected_tables = [
            "users",
            "user_sessions",
            "chat_sessions",
            "chat_messages",
            "chat_message_sources",
            "user_watchlists",
            "whatsapp_users",
            "whatsapp_watchlists",
            "alert_delivery_log",
        ]
        for tbl in expected_tables:
            self.assertIn(f"CREATE TABLE IF NOT EXISTS {tbl}", joined)

    def test_incremental_append_cross_user_isolation(self):
        from db import user_db

        # Mock MySQL connection & cursor to verify SQL isolation and PermissionError
        mock_cur = MagicMock()
        # sequence: ensure_user_id('bob') -> SELECT id -> (2,)
        #           SELECT user_id FROM chat_sessions -> {'user_id': 1} (alice owns it!)
        mock_cur.fetchone.side_effect = [(2,), {"user_id": 1}]

        mock_conn = MagicMock()
        mock_conn.cursor.return_value = mock_cur

        mock_pool = MagicMock()
        mock_pool.get_connection.return_value = mock_conn

        with patch("db.user_db._ensure_database_and_pool", return_value=mock_pool):
            with self.assertRaises(PermissionError):
                user_db.append_chat_messages(
                    username="bob",
                    session_id="chat_owned_by_alice",
                    messages=[{"id": "m1", "role": "user", "content": "hijack attempt"}],
                    title="Attempt",
                )
            mock_conn.rollback.assert_called()

    def test_incremental_append_inserts_messages_and_sources(self):
        from db import user_db

        mock_cur = MagicMock()
        # 1. ensure_user_id -> (1,)
        # 2. SELECT user_id FROM chat_sessions -> None (new session)
        # 3. SELECT COALESCE(MAX(sequence_no), 0) -> {'max_seq': 0}
        # 4. SELECT id FROM chat_messages WHERE client_msg_id -> None
        # 5. SELECT id FROM chat_messages WHERE client_msg_id -> None
        mock_cur.fetchone.side_effect = [(1,), None, {"max_seq": 0}, None, None]
        mock_cur.lastrowid = 101

        mock_conn = MagicMock()
        mock_conn.cursor.return_value = mock_cur

        mock_pool = MagicMock()
        mock_pool.get_connection.return_value = mock_conn

        with patch("db.user_db._ensure_database_and_pool", return_value=mock_pool):
            ok = user_db.append_chat_messages(
                username="user",
                session_id="chat_mysql_1",
                title="HAL Concall Review",
                messages=[
                    {"id": "u1", "role": "user", "content": "Summarize HAL outlook"},
                    {
                        "id": "a1",
                        "role": "assistant",
                        "content": "HAL targets double digit growth [SRC-1].",
                        "model_used": "DeepSeek - Chat Direct",
                        "latency_sec": 1.42,
                        "chunks_used": 3,
                        "sql_rows": 1,
                        "sources": [
                            {
                                "id": "SRC-1",
                                "symbol": "HAL",
                                "doc_type": "concall",
                                "year": 2025,
                                "page": 4,
                                "score": 0.91,
                                "snippet": "Order book stands strong.",
                            }
                        ],
                    },
                ],
            )
            self.assertTrue(ok)
            mock_conn.commit.assert_called()
            # Verify source batch insert ran
            self.assertTrue(mock_cur.executemany.called)
            inserted_source_row = mock_cur.executemany.call_args[0][1][0]
            self.assertEqual(inserted_source_row[1], "SRC-1")
            self.assertEqual(inserted_source_row[2], "HAL")


def run_live_incremental_chat_api_tests() -> None:
    base = os.getenv("TEST_SERVER_URL", "http://127.0.0.1:5000")

    # 1. Login as 'user'
    r_login = httpx.post(f"{base}/api/auth/login", json={"username": "user", "password": "user123"}, timeout=10.0)
    r_login.raise_for_status()
    user_token = r_login.json()["token"]
    user_headers = {"Authorization": f"Bearer {user_token}"}

    # Login as 'admin'
    r_admin = httpx.post(f"{base}/api/auth/login", json={"username": "admin", "password": "admin123"}, timeout=10.0)
    r_admin.raise_for_status()
    admin_headers = {"Authorization": f"Bearer {r_admin.json()['token']}"}

    test_chat_id = "chat_test_incremental_999"

    # 2. Append turn incrementally
    r_app = httpx.post(
        f"{base}/api/user/chats/{test_chat_id}/messages",
        headers=user_headers,
        json={
            "title": "Test Incremental Chat",
            "provider_pref": "deepseek",
            "messages": [
                {"id": "msg_u1", "role": "user", "content": "What is HAL FY25 revenue guidance?"},
                {
                    "id": "msg_a1",
                    "role": "assistant",
                    "content": "HAL guides 15% revenue growth [SRC-1].",
                    "model_used": "DeepSeek - Chat Direct",
                    "latency_sec": 1.25,
                    "sources": [{"id": "SRC-1", "symbol": "HAL", "doc_type": "concall", "page": 3}],
                },
            ],
        },
        timeout=10.0,
    )
    r_app.raise_for_status()
    assert r_app.json()["status"] == "ok"
    print("[PASS] POST /api/user/chats/{id}/messages persisted turn incrementally")

    # 3. Get single chat detail
    r_det = httpx.get(f"{base}/api/user/chats/{test_chat_id}", headers=user_headers, timeout=10.0)
    r_det.raise_for_status()
    chat_obj = r_det.json()["chat"]
    assert len(chat_obj["messages"]) == 2
    assert chat_obj["messages"][1]["sources"][0]["id"] == "SRC-1"
    print("[PASS] GET /api/user/chats/{id} hydrated messages & sources cleanly")

    # 4. Verify strict cross-user isolation (admin cannot read user's chat)
    r_iso = httpx.get(f"{base}/api/user/chats/{test_chat_id}", headers=admin_headers, timeout=10.0)
    assert r_iso.status_code == 404, f"Expected 404 isolation, got {r_iso.status_code}"
    print("[PASS] Cross-user chat isolation verified (404)")

    # 5. Rename via PATCH
    r_patch = httpx.patch(
        f"{base}/api/user/chats/{test_chat_id}",
        headers=user_headers,
        json={"title": "Renamed HAL Research", "is_pinned": True},
        timeout=10.0,
    )
    r_patch.raise_for_status()
    assert r_patch.json()["status"] == "ok"
    print("[PASS] PATCH /api/user/chats/{id} renamed chat without full re-upload")

    # 6. Search chat content
    r_search = httpx.get(f"{base}/api/user/chats/search?q=guidance", headers=user_headers, timeout=10.0)
    r_search.raise_for_status()
    assert any(res["session_id"] == test_chat_id for res in r_search.json()["results"])
    print("[PASS] GET /api/user/chats/search located matching chat message")

    # 7. Cleanup delete
    r_del = httpx.delete(f"{base}/api/user/chats/{test_chat_id}", headers=user_headers, timeout=10.0)
    r_del.raise_for_status()
    assert r_del.json()["status"] == "ok"
    print("[PASS] DELETE /api/user/chats/{id} cleaned up test thread")

    # 8. Logout
    r_out = httpx.post(f"{base}/api/auth/logout", headers=user_headers, timeout=10.0)
    r_out.raise_for_status()
    print("[PASS] POST /api/auth/logout succeeded")


if __name__ == "__main__":
    suite = unittest.defaultTestLoader.loadTestsFromTestCase(TestUserDbMySQLSchemaAndQueries)
    res = unittest.TextTestRunner(verbosity=2).run(suite)
    if not res.wasSuccessful():
        sys.exit(1)
    run_live_incremental_chat_api_tests()
    print("\nALL MYSQL USER DB & INCREMENTAL CHAT TESTS PASSED!")
