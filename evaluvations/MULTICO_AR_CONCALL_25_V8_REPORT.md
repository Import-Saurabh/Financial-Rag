# Multi-Company Concall + Annual Report Evaluation (`N = 25`, GEMINI)

- **Date**: 2027-01-01 10:14 UTC
- **Questions**: `N = 25` ([multico_ar_concall_25_questions.jsonl](./multico_ar_concall_25_questions.jsonl))
- **Synthesis Model**: `gemini / gemini-3.5-flash-lite` *(zero DeepSeek Chat calls)*
- **Judge / Citation Audit Model**: `gemini / manual_direct_review`
- **Stage-2 Tree Provider / Model**: `gemini / gemini-3.1-flash-lite` *(LLM selected: 22/23)*

## 1. Executive Summary

| Metric | Value |
|---|---|
| Answerable Accuracy | 0.0% (0/23) |
| Unanswerable Refusal Rate | 0.0% (0/2) |
| Overall Accuracy (incl. Refusals) | 0.0% (0/25) |
| Numeric Exact Match | 92.5% (49/53) |
| Exact Page Citation Grounding | 100.0% (670/670) |
| Retrieval Latency p50 / p95 (s) | 2.2s / 3.312s |
| Total Latency p50 / p95 (s) | 6.455s / 10.173s |
| Avg Tokens / Query | 18825 |

## 2. Stage Ablation (BM25-only vs BM25 + LLM Tree Selection)

| Mode | Doc Recall@5 | Page Hit@5 | Page Recall@5 | p50 (ms) | p95 (ms) |
|---|---|---|---|---|---|
| BM25-only | 96.7% | 73.9% | 38.1% | 103.5 | 215.3 |
| BM25 + LLM Tree Selection | 97.5% | 95.7% | 57.8% | 2656.1 | 9207.0 |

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
| Q01 | SOLARINDS,NETWEB | 2 | `comparison` | FAIL | 3/3 | 22/22 | 4.322 | Pending direct review (external LLM judge disabled) |
| Q02 | SOLARINDS,M&M | 2 | `comparison` | FAIL | 4/4 | 20/20 | 14.4207 | Pending direct review (external LLM judge disabled) |
| Q03 | SOLARINDS,NETWEB | 2 | `comparison` | FAIL | 4/4 | 20/20 | 5.7511 | Pending direct review (external LLM judge disabled) |
| Q04 | SOLARINDS,NETWEB | 2 | `comparison` | FAIL | 3/4 | 16/16 | 6.6199 | Pending direct review (external LLM judge disabled) |
| Q05 | SOLARINDS,PARAS | 2 | `comparison` | FAIL | — | 55/55 | 5.9689 | Pending direct review (external LLM judge disabled) |
| Q06 | SOLARINDS,APOLLO | 2 | `comparison` | FAIL | 3/3 | 53/53 | 5.8512 | Pending direct review (external LLM judge disabled) |
| Q07 | PARAS,APOLLO | 2 | `comparison` | FAIL | — | 23/23 | 4.5979 | Pending direct review (external LLM judge disabled) |
| Q08 | M&M,SOLARINDS | 2 | `comparison` | FAIL | 4/4 | 27/27 | 6.6428 | Pending direct review (external LLM judge disabled) |
| Q09 | M&M,NETWEB | 2 | `comparison` | FAIL | 3/3 | 43/43 | 6.455 | Pending direct review (external LLM judge disabled) |
| Q10 | M&M,PARAS | 2 | `comparison` | FAIL | 2/3 | 25/25 | 5.8408 | Pending direct review (external LLM judge disabled) |
| Q11 | NETWEB,PARAS | 2 | `comparison` | FAIL | 3/3 | 20/20 | 7.0225 | Pending direct review (external LLM judge disabled) |
| Q12 | SOLARINDS,SOLARINDS | 2 | `comparison` | FAIL | 5/5 | 20/20 | 5.3466 | Pending direct review (external LLM judge disabled) |
| Q13 | NETWEB,APOLLO | 2 | `comparison` | FAIL | 3/3 | 19/19 | 5.7264 | Pending direct review (external LLM judge disabled) |
| Q14 | SOLARINDS,NETWEB,APOLLO | 3 | `comparison` | FAIL | 4/4 | 36/36 | 5.8719 | Pending direct review (external LLM judge disabled) |
| Q15 | SOLARINDS,APOLLO,NETWEB | 3 | `comparison` | FAIL | 1/3 | 49/49 | 8.7762 | Pending direct review (external LLM judge disabled) |
| Q16 | M&M,SOLARINDS,NETWEB | 3 | `comparison` | FAIL | 4/4 | 33/33 | 6.6494 | Pending direct review (external LLM judge disabled) |
| Q17 | M&M,PARAS,NETWEB | 3 | `comparison` | FAIL | — | 31/31 | 8.2645 | Pending direct review (external LLM judge disabled) |
| Q18 | M&M,SOLARINDS,PARAS | 3 | `comparison` | FAIL | 3/3 | 53/53 | 8.4135 | Pending direct review (external LLM judge disabled) |
| Q19 | M&M,SOLARINDS,NETWEB | 3 | `comparison` | FAIL | — | 18/18 | 9.3823 | Pending direct review (external LLM judge disabled) |
| Q20 | M&M,PARAS,NETWEB,SOLARINDS | 4 | `comparison` | FAIL | — | 11/11 | 7.7142 | Pending direct review (external LLM judge disabled) |
| Q21 | M&M,SOLARINDS,PARAS,NETWEB | 4 | `comparison` | FAIL | — | 18/18 | 10.3707 | Pending direct review (external LLM judge disabled) |
| Q22 | SOLARINDS,PARAS,APOLLO,NETWEB | 4 | `comparison` | FAIL | — | 25/25 | 7.4904 | Pending direct review (external LLM judge disabled) |
| Q23 | M&M,SOLARINDS,PARAS,NETWEB | 4 | `comparison` | FAIL | — | 33/33 | 6.4472 | Pending direct review (external LLM judge disabled) |
| Q24 | SOLARINDS,PARAS | 2 | `unanswerable` | FAIL | — | — | 4.852 | Pending direct review (external LLM judge disabled) |
| Q25 | NETWEB,M&M | 2 | `unanswerable` | FAIL | — | — | 6.2944 | Pending direct review (external LLM judge disabled) |
