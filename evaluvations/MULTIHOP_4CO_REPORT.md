# Multi-Hop Multi-Company Evaluation Report (4 Concalls)

- **Date**: 2026-12-31 13:48 UTC
- **Questions**: `N = 10` ([multihop_4co_questions.jsonl](./multihop_4co_questions.jsonl))
- **Synthesis Model**: `nvidia / nvidia/nemotron-3.5-lightning-30b-a3b`
- **Judge Model**: `nvidia/nemotron-3.5-lightning-30b-a3b`
- **Stage-2 Tree Model**: `openai/gpt-oss-20b`

## 1. Executive Summary

| Metric | Value |
|---|---|
| End-to-End Accuracy | 80.0% (8/10) |
| Numeric Exact Match | 36.4% (8/22) |
| Exact Page Citation Grounding | 5.4% (7/130) |
| Retrieval Latency p50 / p95 (s) | 2.825s / 7.583s |
| Total Latency p50 / p95 (s) | 25.171s / 34.655s |
| Avg Cost / Query (USD) | $0.000359 |
| Avg Tokens / Query | 16349 |

## 2. Stage Ablation (BM25-only vs BM25 + LLM Tree Selection)

| Mode | Doc Recall@5 | Page Hit@5 | Page Recall@5 | p50 (ms) | p95 (ms) |
|---|---|---|---|---|---|
| BM25-only | 83.2% | 60.0% | 33.7% | 51.5 | 65.7 |
| BM25 + LLM Tree Selection | 87.7% | 70.0% | 38.7% | 11415.3 | 15376.8 |

## 3. Breakdown by Company Count (Hops)

| Companies per Query | Passed | Accuracy |
|---|---|---|
| 2 companies | 3 / 4 | 75.0% |
| 3 companies | 3 / 3 | 100.0% |
| 4 companies | 2 / 3 | 66.7% |

## 4. Per-Question Results

| ID | Symbols | Pass | Numeric | Citation | Total (s) | Notes |
|---|---|---|---|---|---|---|
| MH01 | SOLARINDS,NETWEB | FAIL | 0/4 | 3/3 | 17.8169 | The model answer contains critical errors: it misinterprets Netweb's order book as Rs 6,525 Mn instead of the expected R |
| MH02 | M&M,NETWEB | PASS | 1/4 | 0/21 | 27.3882 | The model answer accurately converts Netweb's revenue and PAT to Rs crore, calculates the correct revenue multiple (43.5 |
| MH03 | SOLARINDS,PARAS | PASS | 2/4 | 0/18 | 20.1874 | The model answer accurately captures Solar's defence order book size (~Rs 17,568 crore), Pinaka family share (~51.2%), P |
| MH04 | M&M,SOLARINDS | PASS | 3/3 | 0/15 | 26.5459 | The model answer accurately reports M&M's H1 FY27 EPS of ₹89.5 and RoE of 21% against 15-20% EPS growth and 18% RoE comm |
| MH05 | M&M,PARAS,NETWEB | PASS | — | — | 26.0819 | The model answer accurately captures all disclosed partnerships, indigenous capabilities, and market-exclusivity/leaders |
| MH06 | M&M,SOLARINDS,NETWEB | PASS | 2/3 | 0/17 | 38.4861 | The model answer accurately reflects the expected ground truth data for M&M and Netweb Technologies. For Solar Industrie |
| MH07 | M&M,SOLARINDS,PARAS | PASS | — | 0/22 | 24.2598 | The model answer accurately captures all key multi-year capacity expansion targets, trial timelines, and commercializati |
| MH08 | M&M,PARAS,NETWEB,SOLARINDS | PASS | — | 0/10 | 19.3423 | The model answer accurately maps each company's disclosures against the three criteria, correctly identifies Solar and N |
| MH09 | M&M,PARAS,NETWEB,SOLARINDS | FAIL | 0/4 | 4/4 | 29.9728 | Model answer contains critical errors: M&M Auto+Farm PAT combined (Rs 3,441 Cr) exceeds consolidated PAT (Rs 2,388 Cr),  |
| MH10 | M&M,SOLARINDS,PARAS,NETWEB | PASS | — | 0/20 | 18.8326 | The model answer accurately captures all requested dimensions (macro headwinds, seasonality, geopolitical exposures, Mak |
