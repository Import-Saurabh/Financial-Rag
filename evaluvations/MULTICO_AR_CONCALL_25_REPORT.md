# Multi-Company Concall + Annual Report Evaluation (`N = 25`, NVIDIA NIM)

- **Date**: 2026-12-31 16:00 UTC
- **Questions**: `N = 25` ([multico_ar_concall_25_questions.jsonl](./multico_ar_concall_25_questions.jsonl))
- **Synthesis Model**: `nvidia / nvidia/nemotron-3.5-lightning-30b-a3b` *(zero DeepSeek Chat calls)*
- **Judge / Citation Audit Model**: `nvidia / nvidia/nemotron-3.5-lightning-30b-a3b`
- **Stage-2 Tree Model**: `openai/gpt-oss-20b`

## 1. Executive Summary

| Metric | Value |
|---|---|
| Answerable Accuracy | 60.9% (14/23) |
| Unanswerable Refusal Rate | 100.0% (2/2) |
| Overall Accuracy (incl. Refusals) | 64.0% (16/25) |
| Numeric Exact Match | 54.7% (29/53) |
| Exact Page Citation Grounding | 30.6% (91/297) |
| Retrieval Latency p50 / p95 (s) | 2.52s / 4.44s |
| Total Latency p50 / p95 (s) | 26.791s / 36.762s |
| Avg Tokens / Query | 16089 |

## 2. Stage Ablation (BM25-only vs BM25 + LLM Tree Selection)

| Mode | Doc Recall@5 | Page Hit@5 | Page Recall@5 | p50 (ms) | p95 (ms) |
|---|---|---|---|---|---|
| BM25-only | 75.0% | 91.3% | 44.9% | 95.5 | 180.5 |
| BM25 + LLM Tree Selection | 73.5% | 87.0% | 45.4% | 13102.2 | 16289.9 |

## 3. Breakdown by Query Hop / Company Count

| Group | Passed | Accuracy |
|---|---|---|
| 2-hop answerable | 8 / 13 | 61.5% |
| 3-hop answerable | 2 / 6 | 33.3% |
| 4-hop answerable | 4 / 4 | 100.0% |
| Unanswerable (refusal) | 2 / 2 | 100.0% |

## 4. Per-Question Results

| ID | Symbols | Hops | Category | Pass | Numeric | Citation | Total (s) | Notes |
|---|---|---|---|---|---|---|---|---|
| Q01 | SOLARINDS,NETWEB | 2 | `comparison` | PASS | 1/3 | 4/10 | 22.2901 | The model answer accurately reflects the expected ground truth: Solar's order book decreased by Rs 1,122 crore |
| Q02 | SOLARINDS,M&M | 2 | `comparison` | FAIL | 1/4 | 5/14 | 127.1346 | The model answer misinterprets the question by comparing M&M's Q2 FY27 PAT against Solar's Q2 FY27 PAT instead |
| Q03 | SOLARINDS,NETWEB | 2 | `comparison` | FAIL | 3/4 | 7/19 | 23.4763 | Model answer incorrectly states Solar FY26 EBITDA as ₹2,717 Cr and PAT as ₹1,737 Cr, while expected answer spe |
| Q04 | SOLARINDS,NETWEB | 2 | `comparison` | FAIL | 1/4 | 5/5 | 19.9982 | Model answer contains critical errors: Netweb's Net Worth is incorrectly reported as Rs 21,041 Cr instead of R |
| Q05 | SOLARINDS,PARAS | 2 | `comparison` | PASS | — | 5/10 | 27.4224 | The model answer accurately captures all specified milestones, financial figures, and product distinctions for |
| Q06 | SOLARINDS,APOLLO | 2 | `comparison` | PASS | 2/3 | 2/2 | 20.4303 | The model answer accurately captures the order book sizes, defense vertical integration focus, and export mile |
| Q07 | PARAS,APOLLO | 2 | `comparison` | PASS | — | 3/27 | 21.7787 | The model answer accurately captures the naval/underwater, avionics, and space capabilities and DRDO/ISRO part |
| Q08 | M&M,SOLARINDS | 2 | `comparison` | PASS | 2/4 | 4/22 | 32.8093 | The model answer accurately captures Solar's ~46% implied growth, M&M's ~27% capacity growth, and the H1 FY27  |
| Q09 | M&M,NETWEB | 2 | `comparison` | PASS | 2/3 | 5/9 | 25.8558 | The model answer accurately captures all key data points from the expected answer: M&M's EPS growth trajectory |
| Q10 | M&M,PARAS | 2 | `comparison` | PASS | 2/3 | 4/10 | 29.4737 | The model answer accurately captures M&M's pricing actions (+5% Auto, +4% Farm) and inflation headwinds (steel |
| Q11 | NETWEB,PARAS | 2 | `comparison` | PASS | 3/3 | 4/13 | 36.8054 | The model answer accurately captures Netweb's Q2 FY27 revenue breakdown (AI Systems 58.4%, HPC, Private Cloud) |
| Q12 | SOLARINDS,SOLARINDS | 2 | `comparison` | FAIL | 3/5 | 0/8 | 21.7893 | Model answer relies on placeholder data and assumptions (e.g., 'FY26 Finance Costs ~200 crores') rather than v |
| Q13 | NETWEB,APOLLO | 2 | `comparison` | FAIL | 2/3 | 4/12 | 32.012 | Model answer incorrectly states Netweb FY26 PAT as Rs 71.0 Cr; expected answer specifies Rs 205.8 Cr. Addition |
| Q14 | SOLARINDS,NETWEB,APOLLO | 3 | `comparison` | FAIL | 1/4 | 5/15 | 13.4057 | Model answer incorrectly converts Netweb's Rs 26,290 Mn to Rs 26.29 Cr instead of Rs 2,629 Cr, and ranks Netwe |
| Q15 | SOLARINDS,APOLLO,NETWEB | 3 | `comparison` | FAIL | 0/3 | 5/6 | 34.6526 | Model answer contains significant hallucinations and factual errors: Solar Industries FY26 AR data (40+ global |
| Q16 | M&M,SOLARINDS,NETWEB | 3 | `comparison` | PASS | 4/4 | 3/4 | 26.0471 | The model answer accurately captures the key RoE, ROCE, and margin figures for all three companies, with only  |
| Q17 | M&M,PARAS,NETWEB | 3 | `comparison` | PASS | — | 0/16 | 36.5895 | The model answer accurately captures the distinct technology stacks and partnerships of M&M (auto/EV), Paras D |
| Q18 | M&M,SOLARINDS,PARAS | 3 | `comparison` | FAIL | 2/3 | 5/8 | 27.8365 | Model answer contains significant hallucinations and inaccuracies: M&M F26 exit capacity stated as 64.5k units |
| Q19 | M&M,SOLARINDS,NETWEB | 3 | `comparison` | FAIL | — | 3/19 | 28.0786 | Model answer contains critical errors: M&M segment PAT percentages sum to ~86% instead of 100%, Auto PAT figur |
| Q20 | M&M,PARAS,NETWEB,SOLARINDS | 4 | `comparison` | PASS | — | 4/10 | 24.537 | All key data points from the expected answer are accurately captured in the model answer with correct figures  |
| Q21 | M&M,SOLARINDS,PARAS,NETWEB | 4 | `comparison` | PASS | — | 5/19 | 26.7906 | The model answer accurately captures the core exposure of all four companies to GoI policies, export patterns, |
| Q22 | SOLARINDS,PARAS,APOLLO,NETWEB | 4 | `comparison` | PASS | — | 4/31 | 24.5019 | The model answer accurately captures the defence exposure, key products, concall takeaways, revenue scales, or |
| Q23 | M&M,SOLARINDS,PARAS,NETWEB | 4 | `comparison` | PASS | — | 5/8 | 26.5104 | The model answer accurately identifies Solar Industries and M&M as the only companies with explicit quantitati |
| Q24 | SOLARINDS,PARAS | 2 | `unanswerable` | PASS | — | — | 29.6195 | The model correctly identified that FY2028-29 audited consolidated net profit figures are unavailable in the i |
| Q25 | NETWEB,M&M | 2 | `unanswerable` | PASS | — | — | 26.9085 | The model correctly identified that neither Netweb Technologies' nor Mahindra Mahindra's Q2 FY27 presentations |
