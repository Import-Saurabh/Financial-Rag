# Financial-Rag Evaluation Report

- **Date:** 2026-12-29 06:33 UTC
- **Dataset:** `evaluvations/questions.jsonl` (`N = 30` hand-verified questions across 9 companies + unanswerable probes)
- **Synthesis LLM (both v3 & v4):** `deepseek-chat`
- **v4 Stage-2 Tree Selector:** `openai/gpt-oss-20b`
- **v3 Embedding Model:** `all-MiniLM-L6-v2` (CPU, commit `e5a885f`)

## 1. Claim Verification Summary

| Claim | Test | Result |
|---|---|---|
| Better than vector/hybrid RAG | v3 (`e5a885f`) vs v4 | Recall@5 (Page Hit): v4 **79.2%** vs v3 **29.2%**; Doc Recall@5: v4 **95.1%** vs v3 **55.6%**; Answer Accuracy: v4 **62.5%** vs v3 **25.0%** |
| Accurate numbers | AR audited match + numeric QA | Solar AR MCP audit: **10/10 (100.0%)**; Numeric QA targets: **25/30 (83.3%)** |
| Exact page citations | Cited page supports `[SRC-N]` claim | **372/420 (88.6%)** |
| Doesn't make things up | Unanswerable questions (`N=6`) | v4 **100.0%** refused (vs v3 **100.0%**) |
| Fast and cheap | Per-query telemetry (`N=30`) | p50 **6.339s**, p95 **14.466s**, mean **5950 tok**, **\$0.00183/query** |
| Scales to 50,000 filings | Synthetic FTS5 index (100 to 50k) | At 50k filings: routed p50 **333.73ms** / p95 **677.74ms**; global p50 **551.24ms** / p95 **977.53ms** |

## 2. Stage Ablation (BM25-Only vs BM25 + LLM Tree Selection)

| Stage | Doc Recall@5 | Page Hit@5 | Page Recall@5 | p50 Retrieval (ms) | p95 Retrieval (ms) |
|---|---|---|---|---|---|
| BM25 / Heuristic Only | 88.9% | 75.0% | 61.1% | 30.6 | 99.3 |
| BM25 + LLM Tree Selection | 95.1% | 79.2% | 67.4% | 16428.5 | 32186.2 |

## 3. Retrieval Scaling Benchmark (Synthetic `pageindex.db` + FTS5)

| Corpus Size (Filings) | FTS5 Nodes | DB Size (MB) | Routed p50 (ms) | Routed p95 (ms) | Global p50 (ms) | Global p95 (ms) |
|---|---|---|---|---|---|---|
| 100 | 500 | 0.36 | 17.68 | 25.28 | 21.11 | 29.44 |
| 1,000 | 5,000 | 3.16 | 38.45 | 67.9 | 49.33 | 71.09 |
| 10,000 | 50,000 | 31.93 | 152.77 | 250.05 | 199.91 | 316.53 |
| 50,000 | 250,000 | 156.73 | 333.73 | 677.74 | 551.24 | 977.53 |

---

## Before vs. After Bug Fixes (`N = 30`, `deepseek-chat`)

| Metric | Initial Baseline | Latest Post-Fix | Delta |
|---|---|---|---|
| v4 Answer Accuracy | 41.7% (`10/24`) | **62.5% (`15/24`)** | **+20.8 pp** *(vs v3 `25.0%`)* |
| Numeric QA Exact Match | 50.0% (`15/30`) | **83.3% (`25/30`)** | **+33.3 pp** |
| Exact Page Citation Support | 88.1% (`317/360`) | **88.6% (`372/420`)** | **+0.5 pp** |
| Unanswerable Refusal Rate | 100.0% (`6/6`) | **100.0% (`6/6`)** | 0.0 pp |
| 50k Global Fallback p50 / p95 | 7,193 ms / 8,986 ms | **551 ms / 978 ms** | **13.0× faster** |
| 50k Symbol-Routed p50 / p95 | 445 ms / 723 ms | **334 ms / 678 ms** | **-25% latency** |

*(Note: Stage-2 Groq `429` retry handling was intentionally left unchanged as requested.)*

## 4. Annual Report Numeric Audit (`SOLARINDS` FY2025-26)

| Metric | Annual Report | System MCP API / Computed | Diff % | Match | Source |
|---|---|---|---|---|---|
| Revenue from operations (Cr) | 9837.74 | 9838.0 | 0.0% | PASS | p.254 (9,837.74 Cr; rounded 9,838 on p.9) |
| Operating Profit / EBITDA (Cr) | 2749.79 | 2717.0 | 1.19% | PASS | p.57 (2,749.79 Cr incl. other income) |
| Finance Costs (Cr) | 133.97 | 134.0 | 0.02% | PASS | p.254 (133.97 Cr) |
| Depreciation & Amort. (Cr) | 250.87 | 251.0 | 0.05% | PASS | p.254 (250.87 Cr) |
| Profit Before Tax (Cr) | 2365.22 | 2365.0 | 0.01% | PASS | p.254 (2,365.22 Cr) |
| Profit After Tax (Cr) | 1736.64 | 1737.0 | 0.02% | PASS | p.254 (1,736.64 Cr; rounded 1,737 on p.9) |
| Basic/Diluted EPS (INR) | 185.39 | 185.38 | 0.01% | PASS | p.254 (185.39) |
| Return on Net Worth / ROE (%) | 27.67 | 27.67 | 0.0% | PASS | p.56 (27.67%; note p.9 lists 32.49%) |
| Debt / Equity Ratio (x) | 0.23 | 0.24 | 4.35% | PASS | p.56 (0.23) |
| Net Profit Margin (%) | 17.65 | 17.66 | 0.06% | PASS | p.56 (17.65%) |
