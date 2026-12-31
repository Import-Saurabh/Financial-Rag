# Concall 4-Company Evaluation Report (M&M, Paras Defence, Netweb, Solar Industries)

- **Date**: 2026-12-31 13:38 UTC
- **Questions**: `N = 10` ([concall_4co_questions.jsonl](./concall_4co_questions.jsonl))
- **Synthesis Model**: `nvidia / nvidia/nemotron-3.5-lightning-30b-a3b`
- **Judge Model**: `nvidia/nemotron-3.5-lightning-30b-a3b`
- **Stage-2 Tree Model**: `openai/gpt-oss-20b`

## 1. Executive Summary

| Metric | Value |
|---|---|
| End-to-End Accuracy | 100.0% (10/10) |
| Numeric Exact Match | 94.1% (32/34) |
| Exact Page Citation Grounding | 5.7% (8/141) |
| Retrieval Latency p50 / p95 (s) | 0.8s / 4.181s |
| Total Latency p50 / p95 (s) | 17.747s / 32.867s |
| Avg Cost / Query (USD) | $0.000294 |
| Avg Tokens / Query | 11474 |

## 2. Stage Ablation (BM25-only vs BM25 + LLM Tree Selection)

| Mode | Doc Recall@5 | Page Hit@5 | Page Recall@5 | p50 (ms) | p95 (ms) |
|---|---|---|---|---|---|
| BM25-only | 100.0% | 90.0% | 90.0% | 16.5 | 26.2 |
| BM25 + LLM Tree Selection | 100.0% | 100.0% | 100.0% | 1127.9 | 12211.7 |

## 3. Breakdown by Company

| Company | Passed | Accuracy |
|---|---|---|
| `M&M` | 3 / 3 | 100.0% |
| `PARAS` | 2 / 2 | 100.0% |
| `NETWEB` | 3 / 3 | 100.0% |
| `SOLARINDS` | 3 / 3 | 100.0% |

## 4. Per-Question Results

| ID | Symbols | Category | Pass | Numeric | Citation | Total (s) | Notes |
|---|---|---|---|---|---|---|---|
| C01 | M&M | `numeric` | PASS | 4/4 | 0/10 | 14.6728 | The model answer accurately reports all key figures (Q2 FY27 revenue PAT, YTD H1 revenue PAT) and YoY growth rates match |
| C02 | M&M | `paraphrased` | PASS | 3/3 | 0/10 | 10.7271 | The model answer accurately cites the CFO's YoY inflation figures (steel 17%, copper 42%, rubber 40%) and the full-year  |
| C03 | M&M | `narrative` | PASS | 2/2 | 0/24 | 22.5242 | All key financial figures, YoY changes, challenges, and mitigating actions from the expected ground truth are accurately |
| C04 | PARAS | `numeric` | PASS | 2/3 | 3/6 | 10.4468 | The model answer accurately reports the funnel sizes for all three categories (ElectroMagnetic Protection 350+ Crore, Bo |
| C05 | PARAS | `narrative` | PASS | 2/2 | 0/18 | 14.5393 | The model answer accurately captures the flight time, payload, and partner details for Paras Defence's hydrogen drones a |
| C06 | NETWEB | `numeric` | PASS | 5/6 | 0/23 | 20.8221 | All key figures from the expected answer (H1 FY27 revenue, EBITDA, PAT, EPS, Q2 ROCE/ROE) are present and accurate in th |
| C07 | NETWEB | `numeric` | PASS | 3/3 | 5/6 | 12.821 | The model answer accurately reports the Order Book (₹26,290 Mn), L1 (₹6,525 Mn), and Pipeline (₹111,518 Mn) values as of |
| C08 | SOLARINDS | `numeric` | PASS | 7/7 | 0/23 | 25.0725 | All key financial figures and guidance ranges from the expected ground truth are present and accurate in the model answe |
| C09 | SOLARINDS | `narrative` | PASS | 4/4 | 0/12 | 31.3441 | The model answer accurately captures all key facts: Pinaka ~INR6,000 crore, Guided Pinaka ~INR3,000 crore in final negot |
| C10 | SOLARINDS,NETWEB | `comparison` | PASS | — | 0/9 | 34.1125 | The model answer accurately captures the key financial metrics (order book, Q2 FY27 revenue, PAT, margins) and growth dr |
