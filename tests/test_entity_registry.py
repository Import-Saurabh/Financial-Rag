"""Multi-sector & negative-case unit tests for backend/agent/entity_registry.py."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parent.parent / "backend"
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from agent.entity_registry import get_registry, resolve_entities, resolve_entity  # noqa: E402


class TestEntityRegistryMultiSector(unittest.TestCase):
    def test_get_registry_exposes_full_equity_universe_and_acronyms(self) -> None:
        reg = get_registry()
        self.assertGreater(len(reg.entities), 5000)
        self.assertIn("SOLARINDS", reg.entities)
        self.assertIn("HDFCBANK", reg.entities)
        self.assertIn("TCS", reg.entities)
        self.assertIn("SUNPHARMA", reg.entities)
        self.assertEqual(reg.acronyms.get("ril"), "RELIANCE")

    def test_resolves_across_all_nifty_sectors(self) -> None:
        cases = [
            # Banking & Financials
            ("What is the NIM trend of HDFC Bank?", "HDFCBANK"),
            ("Analyze BAJFINANCE AUM growth", "BAJFINANCE"),
            ("State Bank of India asset quality FY25", "SBIN"),
            ("HDFC Asset Management revenue outlook", "HDFCAMC"),
            # IT
            ("Tata Consultancy Services attrition and deal pipeline", "TCS"),
            ("Compare Infosys guidance for FY26", "INFY"),
            ("Persistent Systems margin expansion", "PERSISTENT"),
            # Auto
            ("Maruti Suzuki India EV roadmap", "MARUTI"),
            ("What is the order book of M&M?", "M&M"),
            ("Tata Motors Passenger Vehicles revenue", "TMPV"),
            # Pharma & Healthcare
            ("Sun Pharmaceutical Industries US specialty sales", "SUNPHARMA"),
            ("Apollo Hospitals Enterprise occupancy rate", "APOLLOHOSP"),
            ("Biocon biosimilars growth", "BIOCON"),
            # Consumer / Telecom / Energy / Metals / Infra
            ("Bharti Airtel ARPU in Q4", "BHARTIARTL"),
            ("Zomato quick commerce profitability", "ETERNAL"),
            ("Reliance Industries O2C EBITDA", "RELIANCE"),
            ("Tata Power renewable capacity", "TATAPOWER"),
            ("Larsen and Toubro order inflow", "LT"),
            ("Apollo Tyres Europe margin", "APOLLOTYRE"),
            # Defence & Industrials
            ("What is the major business segment of SOLARINDS?", "SOLARINDS"),
            ("Solar Industries India defence revenue", "SOLARINDS"),
            ("Apollo Micro Systems naval order", "APOLLO"),
            ("Hindustan Aeronautics Tejas delivery", "HAL"),
        ]
        for query, expected_sym in cases:
            with self.subTest(query=query):
                res = resolve_entity(query)
                self.assertIsNotNone(res, f"Failed to resolve: {query}")
                self.assertEqual(res[0], expected_sym, f"Query '{query}' resolved to {res}")

    def test_resolves_bse_scrip_and_isin(self) -> None:
        res_scrip = resolve_entity("Details for BSE scrip 532725")
        self.assertIsNotNone(res_scrip)
        self.assertEqual(res_scrip[0], "SOLARINDS")

    def test_negative_non_company_queries_do_not_false_match(self) -> None:
        false_positive_traps = [
            "What is the gold price trend?",
            "Best IT stocks for long term growth",
            "How does rain impact cement demand?",
            "Explain EBITDA margin and cash flow ratio",
            "What is the time value of money?",
            "GOLD SILVER price outlook",
        ]
        for query in false_positive_traps:
            with self.subTest(query=query):
                self.assertIsNone(
                    resolve_entity(query),
                    f"False positive entity match for generic query: {query}",
                )

    def test_resolve_entities_multi_company_comparisons(self) -> None:
        cases = [
            ("compare tvs and mahindra & mahindra", ["TVSMOTOR", "M&M"]),
            ("Compare TVS Motor vs M&M EV margins and revenue", ["TVSMOTOR", "M&M"]),
            ("Compare Tech Mahindra vs Infosys margin", ["TECHM", "INFY"]),
            ("Compare HAL, BEL and Paras Defence order book", ["HAL", "BEL", "PARAS"]),
            ("Compare Mahindra & Mahindra and TVS Motor electric vehicle momentum", ["M&M", "TVSMOTOR"]),
            ("HFCL medium-term top-line milestone and capex", ["HFCL"]),
            ("Solar Industries return on net worth and total contract value", ["SOLARINDS"]),
            ("Apollo Micro Systems maiden export order value in USD", ["APOLLO"]),
            ("Netweb Technologies exact US dollar selling price per GPU server", ["NETWEB"]),
            ("Summarize every target for M&M, Solar Industries, Paras Defence, and Netweb Technologies with its exact horizon.", ["M&M", "SOLARINDS", "PARAS", "NETWEB"]),
        ]
        for query, expected_syms in cases:
            with self.subTest(query=query):
                got = [sym for sym, _ in resolve_entities(query)]
                self.assertEqual(got, expected_syms, f"Query '{query}' got {got}")


if __name__ == "__main__":
    unittest.main()
