"""
tests/test_user_portfolio.py — Verification Suite for WhatsApp-Only Portfolio Management:
  1. MySQL DDL includes `whatsapp_portfolios` and `whatsapp_portfolio_holdings` + cross-phone isolation
  2. WhatsAppPortfolioManager CRUD: create portfolio, add/accumulate/update stock entry, partial sell, remove stock, delete portfolio
  3. Natural WhatsApp intent parser accuracy (ensuring RAG questions like "Should I buy HAL?" are NOT hijacked)
  4. Async `process_whatsapp_message` end-to-end webhook workflow
  5. Web REST API check: confirms `/api/user/portfolios` is NOT exposed on web server (404)
"""

from __future__ import annotations

import asyncio
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import httpx

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "backend"))


class TestWhatsAppPortfolioMySQLAndIsolation(unittest.TestCase):
    def setUp(self):
        from db import user_db
        user_db.reset_pool_for_tests()

    def tearDown(self):
        from db import user_db
        user_db.reset_pool_for_tests()

    def test_schema_ddl_has_whatsapp_portfolio_tables(self):
        from db.user_db import USER_SCHEMA_STMTS

        joined = "\n".join(USER_SCHEMA_STMTS)
        self.assertIn("CREATE TABLE IF NOT EXISTS whatsapp_portfolios", joined)
        self.assertIn("CREATE TABLE IF NOT EXISTS whatsapp_portfolio_holdings", joined)
        self.assertNotIn("CREATE TABLE IF NOT EXISTS user_portfolios", joined)

    def test_mysql_whatsapp_portfolio_cross_user_isolation(self):
        from db import user_db

        mock_cur = MagicMock()
        # 1. get_or_create_whatsapp_user('919999999992') -> {'id': 2, ...}
        # 2. _ensure_whatsapp_user_id('919999999992') -> (2,)
        # 3. SELECT whatsapp_user_id FROM whatsapp_portfolios -> {'whatsapp_user_id': 1} (user 1!)
        mock_cur.fetchone.side_effect = [
            {
                "id": 2,
                "phone_e164": "919999999992",
                "daily_token_limit": 10000,
                "tokens_used_today": 0,
                "total_tokens_all_time": 0,
                "queries_today": 0,
                "total_queries_all_time": 0,
                "quota_reset_date": "2099-01-01",
                "is_whitelisted": 1,
                "last_query_preview": "",
                "created_at": None,
            },
            (2,),
            {"whatsapp_user_id": 1},
        ]

        mock_conn = MagicMock()
        mock_conn.cursor.return_value = mock_cur

        mock_pool = MagicMock()
        mock_pool.get_connection.return_value = mock_conn

        with patch("db.user_db._ensure_database_and_pool", return_value=mock_pool):
            with self.assertRaises(PermissionError):
                user_db.upsert_whatsapp_portfolio_holding(
                    phone="919999999992",
                    portfolio_id="pf_user1",
                    symbol="HAL",
                    quantity=10,
                    avg_buy_price=4000,
                )
            mock_conn.rollback.assert_called()


class TestWhatsAppPortfolioManagerAndParser(unittest.TestCase):
    def test_intent_parser_handles_commands_and_ignores_rag_questions(self):
        from whatsapp.portfolio import WhatsAppPortfolioManager

        mgr = WhatsAppPortfolioManager(portfolio_file=Path(tempfile.gettempdir()) / "__unused_wa_pf.json")

        self.assertEqual(mgr.detect_portfolio_intent("my portfolio"), {"action": "view", "portfolio_name": None})
        self.assertEqual(
            mgr.detect_portfolio_intent("create portfolio Defence"),
            {"action": "create_portfolio", "portfolio_name": "Defence"},
        )
        self.assertEqual(
            mgr.detect_portfolio_intent("delete portfolio Defence"),
            {"action": "delete_portfolio", "portfolio_name": "Defence"},
        )

        buy1 = mgr.detect_portfolio_intent("buy HAL 10 @ 4250 in Defence")
        self.assertIsNotNone(buy1)
        self.assertEqual(buy1["action"], "upsert_stock")
        self.assertEqual(buy1["symbol"], "HAL")
        self.assertEqual(buy1["quantity"], 10.0)
        self.assertEqual(buy1["price"], 4250.0)
        self.assertEqual(buy1["portfolio_name"], "Defence")

        buy2 = mgr.detect_portfolio_intent("add 5 shares of TCS @ 3800 BSE")
        self.assertIsNotNone(buy2)
        self.assertEqual(buy2["symbol"], "TCS")
        self.assertEqual(buy2["quantity"], 5.0)
        self.assertEqual(buy2["price"], 3800.0)
        self.assertEqual(buy2["exchange"], "BSE")

        upd = mgr.detect_portfolio_intent("update HAL 20 @ 4100")
        self.assertIsNotNone(upd)
        self.assertEqual(upd["mode"], "replace")
        self.assertEqual(upd["quantity"], 20.0)

        rem = mgr.detect_portfolio_intent("remove stock HAL from Defence")
        self.assertEqual(
            rem, {"action": "remove_stock", "symbol": "HAL", "portfolio_name": "Defence"}
        )

        sell_partial = mgr.detect_portfolio_intent("sell 4 HAL")
        self.assertEqual(
            sell_partial,
            {"action": "remove_stock", "symbol": "HAL", "reduce_qty": 4.0, "portfolio_name": None},
        )

        # Must NOT hijack natural RAG research questions
        self.assertIsNone(mgr.detect_portfolio_intent("Should I buy HAL before FY26?"))
        self.assertIsNone(mgr.detect_portfolio_intent("What is Apollo Micro Systems business model?"))
        self.assertIsNone(mgr.detect_portfolio_intent("Compare HAL and BEL order book"))

    def test_whatsapp_portfolio_crud_lifecycle_and_webhook(self):
        from whatsapp.portfolio import WhatsAppPortfolioManager

        with tempfile.TemporaryDirectory() as tmpdir:
            pf_file = Path(tmpdir) / "whatsapp_portfolios.json"
            mgr = WhatsAppPortfolioManager(portfolio_file=pf_file)

            with patch("db.user_db.is_mysql_available", return_value=False), patch(
                "whatsapp.portfolio._fetch_single_quote", return_value=4500.0
            ):
                phone = "919876543210"

                # 1. Create portfolio
                ok, msg, pf = mgr.create_portfolio(phone, "Defence")
                self.assertTrue(ok)
                self.assertEqual(pf["name"], "Defence")

                # Duplicate rejected
                ok_dup, _, _ = mgr.create_portfolio(phone, "defence")
                self.assertFalse(ok_dup)

                # 2. Add new stock entry + accumulate weighted average
                ok1, _ = mgr.add_or_update_stock(phone, "HAL", 10, 4000, portfolio_name="Defence")
                self.assertTrue(ok1)
                ok2, _ = mgr.add_or_update_stock(
                    phone, "HAL", 10, 5000, portfolio_name="Defence", mode="accumulate"
                )
                self.assertTrue(ok2)

                pfs = mgr.list_portfolios(phone, include_quotes=True)
                self.assertEqual(len(pfs), 1)
                self.assertEqual(pfs[0]["holdings"][0]["quantity"], 20.0)
                self.assertEqual(pfs[0]["holdings"][0]["avg_buy_price"], 4500.0)
                self.assertEqual(pfs[0]["total_invested"], 90000.0)

                # 3. Partial sell (reduce by 5 -> 15 remaining)
                ok_sell, _ = mgr.remove_stock(phone, "HAL", portfolio_name="Defence", reduce_qty=5)
                self.assertTrue(ok_sell)
                pfs_after_sell = mgr.list_portfolios(phone, include_quotes=False)
                self.assertEqual(pfs_after_sell[0]["holdings"][0]["quantity"], 15.0)

                # 4. Formatted portfolio summary
                txt = mgr.format_portfolios_message(phone, include_quotes=True)
                self.assertIn("Defence", txt)
                self.assertIn("HAL", txt)

                # 5. Remove stock & delete portfolio
                ok_rem, _ = mgr.remove_stock(phone, "HAL", portfolio_name="Defence")
                self.assertTrue(ok_rem)
                self.assertEqual(len(mgr.list_portfolios(phone, include_quotes=False)[0]["holdings"]), 0)

                ok_del, _ = mgr.delete_portfolio(phone, "Defence")
                self.assertTrue(ok_del)
                self.assertEqual(len(mgr.list_portfolios(phone, include_quotes=False)), 0)

                # 6. End-to-end webhook handler test
                from whatsapp import webhook

                sent_messages = []

                async def fake_send(to_num, body):
                    sent_messages.append((to_num, body))
                    return True

                mock_credits = MagicMock()
                mock_credits.check_quota.return_value = (True, None, {})

                with patch.object(webhook, "auth_guard", return_value=True), patch.object(
                    webhook, "rate_limit_check", return_value=(True, None)
                ), patch(
                    "whatsapp.credits.get_credit_manager", return_value=mock_credits
                ), patch(
                    "whatsapp.portfolio.get_whatsapp_portfolio_manager", return_value=mgr
                ), patch.object(
                    webhook.whatsapp_client, "send_text_message", side_effect=fake_send
                ), patch.object(
                    webhook.whatsapp_client, "mark_as_read", new_callable=AsyncMock
                ):
                    asyncio.run(webhook.process_whatsapp_message(phone, "m1", "create portfolio Core"))
                    asyncio.run(webhook.process_whatsapp_message(phone, "m2", "buy TCS 4 @ 3800 in Core"))
                    asyncio.run(webhook.process_whatsapp_message(phone, "m3", "my portfolio"))
                    asyncio.run(webhook.process_whatsapp_message(phone, "m4", "remove stock TCS from Core"))
                    asyncio.run(webhook.process_whatsapp_message(phone, "m5", "delete portfolio Core"))

                self.assertEqual(len(sent_messages), 5)
                self.assertIn("Created portfolio *Core*", sent_messages[0][1])
                self.assertIn("Saved *TCS*", sent_messages[1][1])
                self.assertIn("Core", sent_messages[2][1])
                self.assertIn("Removed *TCS*", sent_messages[3][1])
                self.assertIn("Deleted portfolio *Core*", sent_messages[4][1])


class TestWebRoutesExcluded(unittest.TestCase):
    def test_web_portfolio_routes_not_registered_on_app(self):
        import server

        openapi_paths = set(server.app.openapi().get("paths", {}).keys())
        self.assertNotIn("/api/user/portfolios", openapi_paths)
        self.assertNotIn("/api/equities/search", openapi_paths)
        self.assertIn("/webhook/whatsapp", openapi_paths)


if __name__ == "__main__":
    unittest.main(verbosity=2)
