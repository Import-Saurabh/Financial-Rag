# Multi-Company Concall + Annual Report Evaluation (`N = 25`, GEMINI)

- **Date**: 2027-01-01 08:35 UTC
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
| Numeric Exact Match | 84.9% (45/53) |
| Exact Page Citation Grounding | 100.0% (767/767) |
| Retrieval Latency p50 / p95 (s) | 2.14s / 2.658s |
| Total Latency p50 / p95 (s) | 6.293s / 9.053s |
| Avg Tokens / Query | 17098 |

## 2. Stage Ablation (BM25-only vs BM25 + LLM Tree Selection)

| Mode | Doc Recall@5 | Page Hit@5 | Page Recall@5 | p50 (ms) | p95 (ms) |
|---|---|---|---|---|---|
| BM25-only | 95.6% | 87.0% | 38.8% | 56.1 | 91.1 |
| BM25 + LLM Tree Selection | 96.5% | 95.7% | 53.4% | 1203.5 | 3868.3 |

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
| Q01 | SOLARINDS,NETWEB | 2 | `comparison` | FAIL | 3/3 | 26/26 | 4.373 | Pending direct review (external LLM judge disabled) |
| Q02 | SOLARINDS,M&M | 2 | `comparison` | FAIL | 4/4 | 20/20 | 14.053 | Pending direct review (external LLM judge disabled) |
| Q03 | SOLARINDS,NETWEB | 2 | `comparison` | FAIL | 4/4 | 21/21 | 6.3461 | Pending direct review (external LLM judge disabled) |
| Q04 | SOLARINDS,NETWEB | 2 | `comparison` | FAIL | 4/4 | 28/28 | 7.7977 | Pending direct review (external LLM judge disabled) |
| Q05 | SOLARINDS,PARAS | 2 | `comparison` | FAIL | — | 47/47 | 5.0459 | Pending direct review (external LLM judge disabled) |
| Q06 | SOLARINDS,APOLLO | 2 | `comparison` | FAIL | 2/3 | 54/54 | 5.6175 | Pending direct review (external LLM judge disabled) |
| Q07 | PARAS,APOLLO | 2 | `comparison` | FAIL | — | 33/33 | 5.7102 | Pending direct review (external LLM judge disabled) |
| Q08 | M&M,SOLARINDS | 2 | `comparison` | FAIL | 4/4 | 19/19 | 6.6332 | Pending direct review (external LLM judge disabled) |
| Q09 | M&M,NETWEB | 2 | `comparison` | FAIL | 3/3 | 35/35 | 7.0143 | Pending direct review (external LLM judge disabled) |
| Q10 | M&M,PARAS | 2 | `comparison` | FAIL | 2/3 | 47/47 | 5.8211 | Pending direct review (external LLM judge disabled) |
| Q11 | NETWEB,PARAS | 2 | `comparison` | FAIL | 0/3 | 32/32 | 6.2935 | Pending direct review (external LLM judge disabled) |
| Q12 | SOLARINDS,SOLARINDS | 2 | `comparison` | FAIL | 5/5 | 19/19 | 2.7126 | Pending direct review (external LLM judge disabled) |
| Q13 | NETWEB,APOLLO | 2 | `comparison` | FAIL | 3/3 | 27/27 | 6.2961 | Pending direct review (external LLM judge disabled) |
| Q14 | SOLARINDS,NETWEB,APOLLO | 3 | `comparison` | FAIL | 4/4 | 25/25 | 3.8524 | Pending direct review (external LLM judge disabled) |
| Q15 | SOLARINDS,APOLLO,NETWEB | 3 | `comparison` | FAIL | 0/3 | 40/40 | 6.695 | Pending direct review (external LLM judge disabled) |
| Q16 | M&M,SOLARINDS,NETWEB | 3 | `comparison` | FAIL | 4/4 | 23/23 | 8.1039 | Pending direct review (external LLM judge disabled) |
| Q17 | M&M,PARAS,NETWEB | 3 | `comparison` | FAIL | — | 20/20 | 8.7657 | Pending direct review (external LLM judge disabled) |
| Q18 | M&M,SOLARINDS,PARAS | 3 | `comparison` | FAIL | 3/3 | 73/73 | 9.1254 | Pending direct review (external LLM judge disabled) |
| Q19 | M&M,SOLARINDS,NETWEB | 3 | `comparison` | FAIL | — | 31/31 | 8.1337 | Pending direct review (external LLM judge disabled) |
| Q20 | M&M,PARAS,NETWEB,SOLARINDS | 4 | `comparison` | FAIL | — | 50/50 | 8.1282 | Pending direct review (external LLM judge disabled) |
| Q21 | M&M,SOLARINDS,PARAS,NETWEB | 4 | `comparison` | FAIL | — | 21/21 | 6.1272 | Pending direct review (external LLM judge disabled) |
| Q22 | SOLARINDS,PARAS,APOLLO,NETWEB | 4 | `comparison` | FAIL | — | 49/49 | 5.9188 | Pending direct review (external LLM judge disabled) |
| Q23 | M&M,SOLARINDS,PARAS,NETWEB | 4 | `comparison` | FAIL | — | 27/27 | 5.5211 | Pending direct review (external LLM judge disabled) |
| Q24 | SOLARINDS,PARAS | 2 | `unanswerable` | FAIL | — | — | 5.7647 | Pending direct review (external LLM judge disabled) |
| Q25 | NETWEB,M&M | 2 | `unanswerable` | FAIL | — | — | 5.0901 | Pending direct review (external LLM judge disabled) |
