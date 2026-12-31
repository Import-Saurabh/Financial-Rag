# Multi-Company Concall + Annual Report Evaluation (`N = 25`, GEMINI)

- **Date**: 2026-12-31 18:44 UTC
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
| Numeric Exact Match | 84.9% (45/53) |
| Exact Page Citation Grounding | 62.4% (376/603) |
| Retrieval Latency p50 / p95 (s) | 2.31s / 4.206s |
| Total Latency p50 / p95 (s) | 7.98s / 22.19s |
| Avg Tokens / Query | 16538 |

## 2. Stage Ablation (BM25-only vs BM25 + LLM Tree Selection)

| Mode | Doc Recall@5 | Page Hit@5 | Page Recall@5 | p50 (ms) | p95 (ms) |
|---|---|---|---|---|---|
| BM25-only | 90.7% | 91.3% | 51.6% | 80.7 | 160.8 |
| BM25 + LLM Tree Selection | 89.3% | 91.3% | 49.8% | 1477.7 | 1628.3 |

## 3. Breakdown by Query Hop / Company Count

| Group | Passed | Accuracy |
|---|---|---|
| 2-hop answerable | 11 / 13 | 84.6% |
| 3-hop answerable | 5 / 6 | 83.3% |
| 4-hop answerable | 1 / 4 | 25.0% |
| Unanswerable (refusal) | 2 / 2 | 100.0% |

## 4. Per-Question Results

| ID | Symbols | Hops | Category | Pass | Numeric | Citation | Total (s) | Notes |
|---|---|---|---|---|---|---|---|---|
| Q01 | SOLARINDS,NETWEB | 2 | `comparison` | PASS | 3/3 | 13/24 | 3.791 | The model answer accurately covers all aspects of the requested comparison with correct numbers and percentage |
| Q02 | SOLARINDS,M&M | 2 | `comparison` | FAIL | 3/4 | 6/9 | 14.4896 | The model provided incorrect numbers for Solar Industries' FY26 audited consolidated PAT (₹556 Cr instead of ₹ |
| Q03 | SOLARINDS,NETWEB | 2 | `comparison` | PASS | 3/4 | 0/9 | 8.2102 | The model answer accurately extracts and compares the financial metrics for both companies and correctly notes |
| Q04 | SOLARINDS,NETWEB | 2 | `comparison` | PASS | 4/4 | 23/23 | 9.5879 | The model accurately compares all requested balance sheet and profitability metrics for both companies, matchi |
| Q05 | SOLARINDS,PARAS | 2 | `comparison` | PASS | — | 12/12 | 4.656 | The model answer accurately captures all required defense milestones and financial figures for both Solar Indu |
| Q06 | SOLARINDS,APOLLO | 2 | `comparison` | PASS | 3/3 | 17/30 | 7.4655 | The model answer accurately covers all expected points including order books, vertical integration, and export |
| Q07 | PARAS,APOLLO | 2 | `comparison` | PASS | — | 13/26 | 6.5815 | The model answer accurately and comprehensively captures all expected ground truth facts and adds relevant con |
| Q08 | M&M,SOLARINDS | 2 | `comparison` | PASS | 3/4 | 23/36 | 9.41 | The model answer accurately covers all aspects of the requested comparison regarding Solar Industries and M&M  |
| Q09 | M&M,NETWEB | 2 | `comparison` | PASS | 2/3 | 14/32 | 10.0749 | The model answer accurately covers all required M&M EPS figures, Netweb Net Worth expansions, RoE metrics, and |
| Q10 | M&M,PARAS | 2 | `comparison` | FAIL | 2/3 | 20/32 | 7.7156 | The model answer misses specific commodity inflation percentages (steel, copper, rubber) and several key oppor |
| Q11 | NETWEB,PARAS | 2 | `comparison` | PASS | 3/3 | 7/18 | 9.3886 | The model answer comprehensively covers all required data points including Netweb's Q2 FY27 revenue, product b |
| Q12 | SOLARINDS,SOLARINDS | 2 | `comparison` | PASS | 5/5 | 15/22 | 24.1145 | The model accurately captures all required financial figures and percentages for FY26 and H1 FY27, matching th |
| Q13 | NETWEB,APOLLO | 2 | `comparison` | PASS | 3/3 | 18/19 | 7.9803 | The model accurately compares Netweb's FY26 PAT, cash conversion cycle, and gross fixed asset turnover against |
| Q14 | SOLARINDS,NETWEB,APOLLO | 3 | `comparison` | PASS | 4/4 | 37/42 | 6.2418 | The model accurately identified the individual order books, provided the correct sum of ~Rs 23,542 crore, and  |
| Q15 | SOLARINDS,APOLLO,NETWEB | 3 | `comparison` | FAIL | 0/3 | 18/23 | 8.2403 | The model answer hallucinates or misses several key ground truth data points regarding manufacturing facilitie |
| Q16 | M&M,SOLARINDS,NETWEB | 3 | `comparison` | PASS | 4/4 | 43/46 | 8.5418 | The model answer correctly extracts and compares all the requested return ratios and profitability metrics acr |
| Q17 | M&M,PARAS,NETWEB | 3 | `comparison` | PASS | — | 10/14 | 7.6072 | The model answer accurately covers all key points from the ground truth regarding M&M, Paras Defence, and Netw |
| Q18 | M&M,SOLARINDS,PARAS | 3 | `comparison` | PASS | 3/3 | 19/34 | 6.6228 | The model answer accurately covers all capacity expansion, production cadence, and trial/launch timelines for  |
| Q19 | M&M,SOLARINDS,NETWEB | 3 | `comparison` | PASS | — | 10/35 | 9.7606 | The model answer comprehensively and accurately details the segment mixes and financial metrics for all three  |
| Q20 | M&M,PARAS,NETWEB,SOLARINDS | 4 | `comparison` | FAIL | — | 14/38 | 9.1454 | The model answer hallucinates specific revenue and margin figures for M&M (e.g., FY2026 revenue of Rs 198,639  |
| Q21 | M&M,SOLARINDS,PARAS,NETWEB | 4 | `comparison` | FAIL | — | 16/26 | 6.3784 | The model only reviewed two companies instead of all four and missed critical ground truth data regarding M&M, |
| Q22 | SOLARINDS,PARAS,APOLLO,NETWEB | 4 | `comparison` | PASS | — | 2/22 | 34.0468 | The model accurately contrasts all four companies regarding their roles in India's defence ecosystem, incorpor |
| Q23 | M&M,SOLARINDS,PARAS,NETWEB | 4 | `comparison` | FAIL | — | 26/31 | 4.9353 | The model missed Paras Defence's quantitative targets and hallucinated/differed significantly on Solar Industr |
| Q24 | SOLARINDS,PARAS | 2 | `unanswerable` | PASS | — | — | 7.1324 | The model correctly identified that the requested FY2028-29 information is unanswerable and missing from the p |
| Q25 | NETWEB,M&M | 2 | `unanswerable` | PASS | — | — | 7.5151 | The model correctly identified that the requested confidential customer contract values and supplier-by-suppli |
