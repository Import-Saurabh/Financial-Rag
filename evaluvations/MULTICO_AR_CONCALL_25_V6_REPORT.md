# Multi-Company Concall + Annual Report Evaluation (`N = 25`, GEMINI)

- **Date**: 2027-01-01 09:26 UTC
- **Questions**: `N = 25` ([multico_ar_concall_25_questions.jsonl](./multico_ar_concall_25_questions.jsonl))
- **Synthesis Model**: `gemini / gemini-3.5-flash-lite` *(zero DeepSeek Chat calls)*
- **Judge / Citation Audit Model**: `gemini / manual_direct_review`
- **Stage-2 Tree Provider / Model**: `gemini / gemini-3.1-flash-lite` *(LLM selected: 23/23)*

## 1. Executive Summary

| Metric | Value |
|---|---|
| Answerable Accuracy | 0.0% (0/23) |
| Unanswerable Refusal Rate | 0.0% (0/2) |
| Overall Accuracy (incl. Refusals) | 0.0% (0/25) |
| Numeric Exact Match | 90.6% (48/53) |
| Exact Page Citation Grounding | 100.0% (665/665) |
| Retrieval Latency p50 / p95 (s) | 2.16s / 2.57s |
| Total Latency p50 / p95 (s) | 8.876s / 16.17s |
| Avg Tokens / Query | 17168 |

## 2. Stage Ablation (BM25-only vs BM25 + LLM Tree Selection)

| Mode | Doc Recall@5 | Page Hit@5 | Page Recall@5 | p50 (ms) | p95 (ms) |
|---|---|---|---|---|---|
| BM25-only | 95.6% | 87.0% | 37.7% | 60.7 | 126.3 |
| BM25 + LLM Tree Selection | 96.5% | 91.3% | 53.7% | 1520.1 | 4102.6 |

## 3. Breakdown by Query Hop / Company Count

| Group | Passed | Accuracy |
|---|---|---|
| 2-hop answerable | 0 / 13 | 0.0% |
| 3-hop answerable | 0 / 6 | 0.0% |
| 4-hop answerable | 0 / 4 | 0.0% |
| Unanswerable (refusal) | 0 / 2 | 0.0% |

## 4. Per-Question Results

| ID | Symbols | Hops | Category | Pass | Numeric | Citation | Total (s) | Notes |
|---|---|---|---|---|---|---|---|---|
| Q01 | SOLARINDS,NETWEB | 2 | `comparison` | FAIL | 3/3 | 27/27 | 6.7989 | Pending direct review (external LLM judge disabled) |
| Q02 | SOLARINDS,M&M | 2 | `comparison` | FAIL | 4/4 | 17/17 | 16.5708 | Pending direct review (external LLM judge disabled) |
| Q03 | SOLARINDS,NETWEB | 2 | `comparison` | FAIL | 4/4 | 23/23 | 6.3311 | Pending direct review (external LLM judge disabled) |
| Q04 | SOLARINDS,NETWEB | 2 | `comparison` | FAIL | 4/4 | 23/23 | 10.1167 | Pending direct review (external LLM judge disabled) |
| Q05 | SOLARINDS,PARAS | 2 | `comparison` | FAIL | — | 24/24 | 14.5681 | Pending direct review (external LLM judge disabled) |
| Q06 | SOLARINDS,APOLLO | 2 | `comparison` | FAIL | 2/3 | 50/50 | 6.3942 | Pending direct review (external LLM judge disabled) |
| Q07 | PARAS,APOLLO | 2 | `comparison` | FAIL | — | 54/54 | 14.0617 | Pending direct review (external LLM judge disabled) |
| Q08 | M&M,SOLARINDS | 2 | `comparison` | FAIL | 4/4 | 21/21 | 8.8893 | Pending direct review (external LLM judge disabled) |
| Q09 | M&M,NETWEB | 2 | `comparison` | FAIL | 2/3 | 20/20 | 8.9388 | Pending direct review (external LLM judge disabled) |
| Q10 | M&M,PARAS | 2 | `comparison` | FAIL | 3/3 | 40/40 | 5.5321 | Pending direct review (external LLM judge disabled) |
| Q11 | NETWEB,PARAS | 2 | `comparison` | FAIL | 3/3 | 27/27 | 8.8758 | Pending direct review (external LLM judge disabled) |
| Q12 | SOLARINDS,SOLARINDS | 2 | `comparison` | FAIL | 5/5 | 12/12 | 2.7038 | Pending direct review (external LLM judge disabled) |
| Q13 | NETWEB,APOLLO | 2 | `comparison` | FAIL | 3/3 | 16/16 | 8.8223 | Pending direct review (external LLM judge disabled) |
| Q14 | SOLARINDS,NETWEB,APOLLO | 3 | `comparison` | FAIL | 4/4 | 14/14 | 2.7063 | Pending direct review (external LLM judge disabled) |
| Q15 | SOLARINDS,APOLLO,NETWEB | 3 | `comparison` | FAIL | 1/3 | 44/44 | 19.6549 | Pending direct review (external LLM judge disabled) |
| Q16 | M&M,SOLARINDS,NETWEB | 3 | `comparison` | FAIL | 4/4 | 36/36 | 9.1765 | Pending direct review (external LLM judge disabled) |
| Q17 | M&M,PARAS,NETWEB | 3 | `comparison` | FAIL | — | 25/25 | 9.34 | Pending direct review (external LLM judge disabled) |
| Q18 | M&M,SOLARINDS,PARAS | 3 | `comparison` | FAIL | 2/3 | 18/18 | 7.4836 | Pending direct review (external LLM judge disabled) |
| Q19 | M&M,SOLARINDS,NETWEB | 3 | `comparison` | FAIL | — | 15/15 | 10.2243 | Pending direct review (external LLM judge disabled) |
| Q20 | M&M,PARAS,NETWEB,SOLARINDS | 4 | `comparison` | FAIL | — | 46/46 | 10.3856 | Pending direct review (external LLM judge disabled) |
| Q21 | M&M,SOLARINDS,PARAS,NETWEB | 4 | `comparison` | FAIL | — | 15/15 | 14.0489 | Pending direct review (external LLM judge disabled) |
| Q22 | SOLARINDS,PARAS,APOLLO,NETWEB | 4 | `comparison` | FAIL | — | 60/60 | 7.2637 | Pending direct review (external LLM judge disabled) |
| Q23 | M&M,SOLARINDS,PARAS,NETWEB | 4 | `comparison` | FAIL | — | 38/38 | 5.2602 | Pending direct review (external LLM judge disabled) |
| Q24 | SOLARINDS,PARAS | 2 | `unanswerable` | FAIL | — | — | 5.4957 | Pending direct review (external LLM judge disabled) |
| Q25 | NETWEB,M&M | 2 | `unanswerable` | FAIL | — | — | 5.7542 | Pending direct review (external LLM judge disabled) |
