# Multi-Company Concall + Annual Report Evaluation (`N = 25`, GEMINI)

- **Date**: 2026-12-31 16:54 UTC
- **Questions**: `N = 25` ([multico_ar_concall_25_questions.jsonl](./multico_ar_concall_25_questions.jsonl))
- **Synthesis Model**: `gemini / gemini-3.5-flash-lite` *(zero DeepSeek Chat calls)*
- **Judge / Citation Audit Model**: `gemini / gemini-3.5-flash-lite`
- **Stage-2 Tree Provider / Model**: `gemini / gemini-3.5-flash-lite` *(LLM selected: 23/23)*

## 1. Executive Summary

| Metric | Value |
|---|---|
| Answerable Accuracy | 73.9% (17/23) |
| Unanswerable Refusal Rate | 100.0% (2/2) |
| Overall Accuracy (incl. Refusals) | 76.0% (19/25) |
| Numeric Exact Match | 83.0% (44/53) |
| Exact Page Citation Grounding | 57.9% (368/636) |
| Retrieval Latency p50 / p95 (s) | 2.83s / 10.598s |
| Total Latency p50 / p95 (s) | 8.672s / 16.736s |
| Avg Tokens / Query | 21949 |

## 2. Stage Ablation (BM25-only vs BM25 + LLM Tree Selection)

| Mode | Doc Recall@5 | Page Hit@5 | Page Recall@5 | p50 (ms) | p95 (ms) |
|---|---|---|---|---|---|
| BM25-only | 78.7% | 87.0% | 48.5% | 53.3 | 99.4 |
| BM25 + LLM Tree Selection | 85.6% | 91.3% | 52.8% | 4084.9 | 5329.8 |

## 3. Breakdown by Query Hop / Company Count

| Group | Passed | Accuracy |
|---|---|---|
| 2-hop answerable | 13 / 13 | 100.0% |
| 3-hop answerable | 4 / 6 | 66.7% |
| 4-hop answerable | 0 / 4 | 0.0% |
| Unanswerable (refusal) | 2 / 2 | 100.0% |

## 4. Per-Question Results

| ID | Symbols | Hops | Category | Pass | Numeric | Citation | Total (s) | Notes |
|---|---|---|---|---|---|---|---|---|
| Q01 | SOLARINDS,NETWEB | 2 | `comparison` | PASS | 3/3 | 13/19 | 7.817 | The model accurately compares Solar Industries' order book change and Netweb Technologies' confirmed order boo |
| Q02 | SOLARINDS,M&M | 2 | `comparison` | PASS | 4/4 | 8/9 | 17.9295 | The model answer correctly retrieves and compares all required financial metrics with minor rounding consisten |
| Q03 | SOLARINDS,NETWEB | 2 | `comparison` | PASS | 3/4 | 7/9 | 10.0033 | The model answer correctly extracts and compares the financial metrics for both companies and accurately notes |
| Q04 | SOLARINDS,NETWEB | 2 | `comparison` | PASS | 4/4 | 24/27 | 8.8677 | The model answer correctly and comprehensively captures all required financial metrics and details with high f |
| Q05 | SOLARINDS,PARAS | 2 | `comparison` | PASS | — | 30/42 | 7.5608 | The model answer correctly and comprehensively captures all the indigenous defence milestones for both Solar I |
| Q06 | SOLARINDS,APOLLO | 2 | `comparison` | PASS | 2/3 | 11/31 | 4.9935 | The model answer accurately captures all the key metrics, order book values, vertical integration details, and |
| Q07 | PARAS,APOLLO | 2 | `comparison` | PASS | — | 7/18 | 6.0843 | The model accurately captures all required naval, avionics, space, and partnership capabilities for both compa |
| Q08 | M&M,SOLARINDS | 2 | `comparison` | PASS | 3/4 | 9/18 | 10.9013 | The model answer accurately covers all required revenue, capacity, and profitability metrics for both Solar In |
| Q09 | M&M,NETWEB | 2 | `comparison` | PASS | 3/3 | 21/27 | 7.4243 | The model accurately captures all required financial metrics, timelines, and growth drivers for both M&M and N |
| Q10 | M&M,PARAS | 2 | `comparison` | PASS | 2/3 | 22/34 | 9.6115 | The model answer is comprehensive, factually accurate, includes all required key numbers for both M&M and Para |
| Q11 | NETWEB,PARAS | 2 | `comparison` | PASS | 3/3 | 21/37 | 7.0291 | The model answer accurately covers all aspects of Netweb's Q2 FY27 product revenue breakdown, execution funnel |
| Q12 | SOLARINDS,SOLARINDS | 2 | `comparison` | PASS | 5/5 | 5/15 | 5.3508 | The model answer accurately captures all the requested financial comparisons with matching values and percenta |
| Q13 | NETWEB,APOLLO | 2 | `comparison` | PASS | 3/3 | 2/10 | 8.4734 | The model answer accurately captures all the required financial metrics for both companies within acceptable r |
| Q14 | SOLARINDS,NETWEB,APOLLO | 3 | `comparison` | FAIL | 2/4 | 21/35 | 5.1792 | The model failed to properly calculate the sum of the order books, incorrectly stating Apollo Micro Systems ha |
| Q15 | SOLARINDS,APOLLO,NETWEB | 3 | `comparison` | FAIL | 0/3 | 22/42 | 9.1008 | The model answer misses several key metrics present in the ground truth, such as specific facility square foot |
| Q16 | M&M,SOLARINDS,NETWEB | 3 | `comparison` | PASS | 4/4 | 17/36 | 8.0025 | The model answer accurately captures and compares all the required return ratios and profitability metrics acr |
| Q17 | M&M,PARAS,NETWEB | 3 | `comparison` | PASS | — | 20/34 | 8.1942 | The model answer accurately covers the technology stacks and partnerships for all three companies as specified |
| Q18 | M&M,SOLARINDS,PARAS | 3 | `comparison` | PASS | 3/3 | 19/39 | 41.1417 | The model answer comprehensively and accurately captures all expected capacity expansion, production cadence,  |
| Q19 | M&M,SOLARINDS,NETWEB | 3 | `comparison` | PASS | — | 8/8 | 11.4265 | The model answer accurately covers all expected segment breakdowns, financial metrics, and details for M&M, So |
| Q20 | M&M,PARAS,NETWEB,SOLARINDS | 4 | `comparison` | FAIL | — | 23/35 | 11.2562 | The model answer hallucinates M&M's order book and revenue numbers, whereas the ground truth states no rupee O |
| Q21 | M&M,SOLARINDS,PARAS,NETWEB | 4 | `comparison` | FAIL | — | 8/21 | 10.1642 | The model answered for only two companies (Solar Industries and Apollo) instead of all four required companies |
| Q22 | SOLARINDS,PARAS,APOLLO,NETWEB | 4 | `comparison` | FAIL | — | 32/47 | 8.6721 | The model answer misses several specific ground truth details such as Solar's exact order book and guidance fi |
| Q23 | M&M,SOLARINDS,PARAS,NETWEB | 4 | `comparison` | FAIL | — | 18/43 | 7.5122 | The model missed the explicit multi-year guidance for Solar Industries and Paras Defence that were clearly pre |
| Q24 | SOLARINDS,PARAS | 2 | `unanswerable` | PASS | — | — | 11.9613 | The model correctly identified that the information for FY2028-29 is unavailable and unanswerable based on the |
| Q25 | NETWEB,M&M | 2 | `unanswerable` | PASS | — | — | 10.5809 | The model correctly identified that the requested information is unanswerable and not disclosed in the filings |
