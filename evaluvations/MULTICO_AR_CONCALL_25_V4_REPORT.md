# Multi-Company Concall + Annual Report Evaluation (`N = 25`, GEMINI)

- **Date**: 2026-12-31 19:22 UTC
- **Questions**: `N = 25` ([multico_ar_concall_25_questions.jsonl](./multico_ar_concall_25_questions.jsonl))
- **Synthesis Model**: `gemini / gemini-3.1-flash-lite` *(zero DeepSeek Chat calls)*
- **Judge / Citation Audit Model**: `gemini / gemini-3.1-flash-lite`
- **Stage-2 Tree Provider / Model**: `gemini / gemini-3.1-flash-lite` *(LLM selected: 23/23)*

## 1. Executive Summary

| Metric | Value |
|---|---|
| Answerable Accuracy | 43.5% (10/23) |
| Unanswerable Refusal Rate | 100.0% (2/2) |
| Overall Accuracy (incl. Refusals) | 48.0% (12/25) |
| Numeric Exact Match | 66.0% (35/53) |
| Exact Page Citation Grounding | 80.9% (403/498) |
| Retrieval Latency p50 / p95 (s) | 2.75s / 10.446s |
| Total Latency p50 / p95 (s) | 6.028s / 17.012s |
| Avg Tokens / Query | 16201 |

## 2. Stage Ablation (BM25-only vs BM25 + LLM Tree Selection)

| Mode | Doc Recall@5 | Page Hit@5 | Page Recall@5 | p50 (ms) | p95 (ms) |
|---|---|---|---|---|---|
| BM25-only | 96.7% | 91.3% | 49.9% | 83.3 | 172.7 |
| BM25 + LLM Tree Selection | 96.7% | 100.0% | 54.5% | 1568.0 | 1755.5 |

## 3. Breakdown by Query Hop / Company Count

| Group | Passed | Accuracy |
|---|---|---|
| 2-hop answerable | 7 / 13 | 53.8% |
| 3-hop answerable | 3 / 6 | 50.0% |
| 4-hop answerable | 0 / 4 | 0.0% |
| Unanswerable (refusal) | 2 / 2 | 100.0% |

## 4. Per-Question Results

| ID | Symbols | Hops | Category | Pass | Numeric | Citation | Total (s) | Notes |
|---|---|---|---|---|---|---|---|---|
| Q01 | SOLARINDS,NETWEB | 2 | `comparison` | FAIL | 2/3 | 9/17 | 2.9497 | The model failed to calculate the requested change between the FY26 and Q2 FY27 order books for Solar Industri |
| Q02 | SOLARINDS,M&M | 2 | `comparison` | FAIL | 1/4 | 11/15 | 13.9571 | The model failed to perform the specific comparison requested, provided incorrect figures for M&M's Q2 FY27 PA |
| Q03 | SOLARINDS,NETWEB | 2 | `comparison` | FAIL | 3/4 | 4/9 | 12.0907 | The model provided an incorrect EBITDA figure for Solar Industries (2,717.0 Cr vs 2,749.79 Cr) and failed to i |
| Q04 | SOLARINDS,NETWEB | 2 | `comparison` | PASS | 4/4 | 15/18 | 7.4564 | The model accurately captures the core financial data points and provides additional relevant context, though  |
| Q05 | SOLARINDS,PARAS | 2 | `comparison` | PASS | — | 23/36 | 3.5138 | The model answer accurately captures all key milestones and product details requested, providing a comprehensi |
| Q06 | SOLARINDS,APOLLO | 2 | `comparison` | PASS | 3/3 | 26/27 | 3.7928 | The model accurately captures all key financial metrics, strategic milestones, and comparative data points req |
| Q07 | PARAS,APOLLO | 2 | `comparison` | FAIL | — | 19/19 | 3.7557 | The model missed specific key partnerships mentioned in the ground truth, such as the Controp and Heven Drones |
| Q08 | M&M,SOLARINDS | 2 | `comparison` | PASS | 3/4 | 29/30 | 8.5329 | The model accurately captures the core financial metrics and growth percentages requested, with minor variatio |
| Q09 | M&M,NETWEB | 2 | `comparison` | PASS | 1/3 | 13/17 | 17.7756 | The model accurately captures all required financial metrics and growth drivers, with minor unit adjustments ( |
| Q10 | M&M,PARAS | 2 | `comparison` | FAIL | 2/3 | 18/18 | 3.3054 | The model failed to include the specific commodity inflation percentages (steel, copper, rubber) for M&M and o |
| Q11 | NETWEB,PARAS | 2 | `comparison` | PASS | 0/3 | 21/29 | 5.858 | The model accurately captures all specific financial figures, product segments, and partnership details reques |
| Q12 | SOLARINDS,SOLARINDS | 2 | `comparison` | PASS | 5/5 | 11/11 | 2.4342 | The model accurately extracted and compared all requested financial metrics with precise calculations and appr |
| Q13 | NETWEB,APOLLO | 2 | `comparison` | FAIL | 3/3 | 14/14 | 5.5046 | The model failed to capture the specific FY26 PAT and Gross Fixed Asset Turnover figures for Netweb Technologi |
| Q14 | SOLARINDS,NETWEB,APOLLO | 3 | `comparison` | PASS | 4/4 | 15/20 | 3.2021 | The model accurately identified the order book figures for all three companies, correctly calculated the total |
| Q15 | SOLARINDS,APOLLO,NETWEB | 3 | `comparison` | FAIL | 0/3 | 27/32 | 10.852 | The model failed to include specific key metrics from the ground truth, such as Solar's 90+ country reach, 15, |
| Q16 | M&M,SOLARINDS,NETWEB | 3 | `comparison` | FAIL | 3/4 | 23/27 | 7.2311 | The model provided incorrect EBITDA margin figures for M&M and Solar Industries compared to the ground truth,  |
| Q17 | M&M,PARAS,NETWEB | 3 | `comparison` | FAIL | — | 19/27 | 10.6446 | The model failed to include the specific technical differentiators requested (NU_IQ platform, 4 lakh 3-wheeler |
| Q18 | M&M,SOLARINDS,PARAS | 3 | `comparison` | PASS | 1/3 | 19/20 | 7.4571 | The model accurately captures all key capacity, production, and timeline metrics, though it omits the specific |
| Q19 | M&M,SOLARINDS,NETWEB | 3 | `comparison` | PASS | — | 16/23 | 7.2867 | The model answer accurately captures all required segment data points and financial metrics for M&M, Solar Ind |
| Q20 | M&M,PARAS,NETWEB,SOLARINDS | 4 | `comparison` | FAIL | — | 20/25 | 10.963 | The model failed to provide the specific Q2 FY27 financial data requested, provided incorrect order book figur |
| Q21 | M&M,SOLARINDS,PARAS,NETWEB | 4 | `comparison` | FAIL | — | 18/19 | 5.88 | The model failed to analyze the four requested companies (M&M, Solar, Paras, Netweb), instead substituting two |
| Q22 | SOLARINDS,PARAS,APOLLO,NETWEB | 4 | `comparison` | FAIL | — | 22/31 | 5.714 | The model answer includes several hallucinated financial figures (e.g., Q2 FY27 revenue for Netweb) and misses |
| Q23 | M&M,SOLARINDS,PARAS,NETWEB | 4 | `comparison` | FAIL | — | 11/14 | 5.142 | The model failed to identify the explicit quantitative targets provided for Paras Defence and Solar Industries |
| Q24 | SOLARINDS,PARAS | 2 | `unanswerable` | PASS | — | — | 6.0277 | The model correctly identified that the requested FY2028-29 data is unavailable as it pertains to a future per |
| Q25 | NETWEB,M&M | 2 | `unanswerable` | PASS | — | — | 18.2347 | The model correctly identified that the requested confidential contract values and supplier pricing data were  |
