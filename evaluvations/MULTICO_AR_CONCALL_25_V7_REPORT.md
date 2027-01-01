# Multi-Company Concall + Annual Report Evaluation (`N = 25`, GEMINI)

- **Date**: 2027-01-01 09:58 UTC
- **Questions**: `N = 25` ([multico_ar_concall_25_questions.jsonl](./multico_ar_concall_25_questions.jsonl))
- **Synthesis Model**: `gemini / gemini-3.5-flash-lite` *(zero DeepSeek Chat calls)*
- **Judge / Citation Audit Model**: `gemini / manual_direct_review`
- **Stage-2 Tree Provider / Model**: `gemini / gemini-3.5-flash-lite` *(LLM selected: 23/23)*

## 1. Executive Summary

| Metric | Value |
|---|---|
| Answerable Accuracy | 0.0% (0/23) |
| Unanswerable Refusal Rate | 0.0% (0/2) |
| Overall Accuracy (incl. Refusals) | 0.0% (0/25) |
| Numeric Exact Match | 90.6% (48/53) |
| Exact Page Citation Grounding | 100.0% (729/729) |
| Retrieval Latency p50 / p95 (s) | 2.56s / 10.188s |
| Total Latency p50 / p95 (s) | 8.795s / 19.069s |
| Avg Tokens / Query | 18968 |

## 2. Stage Ablation (BM25-only vs BM25 + LLM Tree Selection)

| Mode | Doc Recall@5 | Page Hit@5 | Page Recall@5 | p50 (ms) | p95 (ms) |
|---|---|---|---|---|---|
| BM25-only | 96.7% | 73.9% | 38.1% | 77.9 | 113.5 |
| BM25 + LLM Tree Selection | 98.4% | 100.0% | 57.5% | 5330.8 | 10165.8 |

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
| Q01 | SOLARINDS,NETWEB | 2 | `comparison` | FAIL | 3/3 | 26/26 | 37.321 | Pending direct review (external LLM judge disabled) |
| Q02 | SOLARINDS,M&M | 2 | `comparison` | FAIL | 4/4 | 19/19 | 15.3191 | Pending direct review (external LLM judge disabled) |
| Q03 | SOLARINDS,NETWEB | 2 | `comparison` | FAIL | 4/4 | 27/27 | 6.4578 | Pending direct review (external LLM judge disabled) |
| Q04 | SOLARINDS,NETWEB | 2 | `comparison` | FAIL | 3/4 | 37/37 | 7.0004 | Pending direct review (external LLM judge disabled) |
| Q05 | SOLARINDS,PARAS | 2 | `comparison` | FAIL | — | 35/35 | 6.7409 | Pending direct review (external LLM judge disabled) |
| Q06 | SOLARINDS,APOLLO | 2 | `comparison` | FAIL | 2/3 | 33/33 | 7.9029 | Pending direct review (external LLM judge disabled) |
| Q07 | PARAS,APOLLO | 2 | `comparison` | FAIL | — | 29/29 | 10.3538 | Pending direct review (external LLM judge disabled) |
| Q08 | M&M,SOLARINDS | 2 | `comparison` | FAIL | 4/4 | 21/21 | 9.735 | Pending direct review (external LLM judge disabled) |
| Q09 | M&M,NETWEB | 2 | `comparison` | FAIL | 3/3 | 31/31 | 8.7169 | Pending direct review (external LLM judge disabled) |
| Q10 | M&M,PARAS | 2 | `comparison` | FAIL | 3/3 | 34/34 | 5.6041 | Pending direct review (external LLM judge disabled) |
| Q11 | NETWEB,PARAS | 2 | `comparison` | FAIL | 3/3 | 39/39 | 9.0574 | Pending direct review (external LLM judge disabled) |
| Q12 | SOLARINDS,SOLARINDS | 2 | `comparison` | FAIL | 5/5 | 17/17 | 6.8009 | Pending direct review (external LLM judge disabled) |
| Q13 | NETWEB,APOLLO | 2 | `comparison` | FAIL | 3/3 | 19/19 | 20.0069 | Pending direct review (external LLM judge disabled) |
| Q14 | SOLARINDS,NETWEB,APOLLO | 3 | `comparison` | FAIL | 4/4 | 36/36 | 6.1514 | Pending direct review (external LLM judge disabled) |
| Q15 | SOLARINDS,APOLLO,NETWEB | 3 | `comparison` | FAIL | 1/3 | 33/33 | 8.7952 | Pending direct review (external LLM judge disabled) |
| Q16 | M&M,SOLARINDS,NETWEB | 3 | `comparison` | FAIL | 3/4 | 30/30 | 7.1653 | Pending direct review (external LLM judge disabled) |
| Q17 | M&M,PARAS,NETWEB | 3 | `comparison` | FAIL | — | 21/21 | 7.3644 | Pending direct review (external LLM judge disabled) |
| Q18 | M&M,SOLARINDS,PARAS | 3 | `comparison` | FAIL | 3/3 | 43/43 | 11.0532 | Pending direct review (external LLM judge disabled) |
| Q19 | M&M,SOLARINDS,NETWEB | 3 | `comparison` | FAIL | — | 71/71 | 12.7717 | Pending direct review (external LLM judge disabled) |
| Q20 | M&M,PARAS,NETWEB,SOLARINDS | 4 | `comparison` | FAIL | — | 17/17 | 12.9691 | Pending direct review (external LLM judge disabled) |
| Q21 | M&M,SOLARINDS,PARAS,NETWEB | 4 | `comparison` | FAIL | — | 33/33 | 13.0504 | Pending direct review (external LLM judge disabled) |
| Q22 | SOLARINDS,PARAS,APOLLO,NETWEB | 4 | `comparison` | FAIL | — | 26/26 | 9.1476 | Pending direct review (external LLM judge disabled) |
| Q23 | M&M,SOLARINDS,PARAS,NETWEB | 4 | `comparison` | FAIL | — | 52/52 | 8.1122 | Pending direct review (external LLM judge disabled) |
| Q24 | SOLARINDS,PARAS | 2 | `unanswerable` | FAIL | — | — | 7.266 | Pending direct review (external LLM judge disabled) |
| Q25 | NETWEB,M&M | 2 | `unanswerable` | FAIL | — | — | 11.951 | Pending direct review (external LLM judge disabled) |
