# Multi-Hop / Multi-Doc Concall (`N = 10`)

- **Date**: 2027-01-01 11:20 UTC
- **Dataset**: [suite_multihop_concall.jsonl](./suite_multihop_concall.jsonl)
- **Models**: Synthesis `gemini-3.5-flash-lite` (live SSE stream) · Stage-2 / Backtrack `gemini-3.1-flash-lite` *(zero DeepSeek, zero external LLM judge)*

## 1. Latency & TTFT / TTFS

| Stage | p50 | p95 |
|---|---|---|
| Retrieval (Stage 0–3.5) | 2.820s | 7.585s |
| **TTFT / TTFS (End-to-End to 1st Token)** | **4.006s** | **8.858s** |
| LLM TTFT (after retrieval) | 1.308s | 1.387s |
| **Total Streaming Latency** | **8.590s** | **12.831s** |

## 2. Retrieval Recall, Precision & Stage Change (BM25-only → Full Pipeline)

| Metric | BM25-only | Full Pipeline | Change (Δ) |
|---|---|---|---|
| Doc Recall | 100.0% | **100.0%** | +0.0 pp |
| Doc Precision | 86.3% | **86.3%** | +0.0 pp |
| Page Hit | 100.0% | **100.0%** | +0.0 pp |
| Page Recall (doc-entry) | 88.3% | **96.7%** | +8.3 pp |
| Page Recall (micro) | 76.7% | **88.4%** (38/43) | +11.6 pp |
| Page Precision (micro) | 23.9% | **22.6%** (38/168) | -1.3 pp |

## 3. Groundedness, Numeric Match & Accuracy

| Metric | Value |
|---|---|
| Numeric Exact Match | **91.7%** (33/36) |
| Valid `[SRC-N]` Citations | **100.0%** (331/331) |
| Deterministic Numeric Claim Groundedness | **98.3%** (414/421) |
| Answer Accuracy (Direct Manual Review) | **9/10 (90.0%) core-correct · 8/10 (80.0%) strict zero-slip** |

## 4. Per-Question Results

| ID | Symbols | Ret (s) | TTFT (s) | Total (s) | Doc R / P | Page R (entry/micro) | Page P | Num | Grd | Manual | Misses / Notes |
|---|---|---|---|---|---|---|---|---|---|---|---|
| MC01 | SOLARINDS,NETWEB | 2.54 | 3.94 | 6.93 | 100% / 100% | 100% / 100% | 21% | 2/2 | 100% | PASS | Exact values & explicit ranking (`20,178 Cr > 2,629 Cr`) |
| MC02 | M&M,SOLARINDS | 10.51 | 11.84 | 14.40 | 100% / 67% | 100% / 100% | 38% | 4/4 | 97% | PASS | — |
| MC03 | NETWEB,PARAS | 2.49 | 3.84 | 7.08 | 100% / 100% | 100% / 100% | 21% | 4/4 | 100% | PASS | — |
| MC04 | M&M,PARAS | 2.86 | 3.89 | 8.16 | 100% / 67% | 100% / 75% | 21% | 4/4 | 100% | PASS | — |
| MC05 | SOLARINDS,APOLLO | 2.47 | 3.65 | 7.14 | 100% / 100% | 100% / 100% | 21% | 3/3 | 100% | PASS | Side note quotes `₹234 Cr (+46% YoY from ₹91 Cr)` verbatim from source transcript typo (`2025_Aug_2025_Transcript p.3`) |
| MC06 | NETWEB,APOLLO | 4.01 | 5.21 | 8.66 | 100% / 100% | 100% / 67% | 14% | 3/3 | 100% | PASS | Clean: exact `31.4% / 38.6% / ₹2,629 Cr` & `13% (+400 bps) / 100–120 days` |
| MC07 | SOLARINDS,NETWEB,APOLLO | 2.60 | 3.85 | 8.84 | 100% / 100% | 67% / 75% | 17% | 2/4 | 90% | FAIL | `2025_Aug_2025_Transcript:[5]` — Solar `₹20,178 Cr` & Netweb `₹2,629 Cr` exact; Apollo `₹735 Cr` missed (honestly disclosed absent instead of hallucinating sum) |
| MC08 | M&M,SOLARINDS,NETWEB | 2.85 | 4.22 | 8.52 | 100% / 75% | 100% / 75% | 16% | 4/4 | 97% | PASS | M&M RoE `21.0%` + Auto Q2 PBIT `9.8%`, Solar `28.45%`, Netweb `31.4% / 38.6% / 14.9%` exact (minor `[SQL-N]` prose tag on `20.0%`) |
| MC09 | M&M,SOLARINDS,PARAS | 2.79 | 4.07 | 9.12 | 100% / 75% | 100% / 100% | 33% | 4/4 | 100% | PASS | — |
| MC10 | M&M,SOLARINDS,NETWEB,PARAS | 2.99 | 4.36 | 10.91 | 100% / 80% | 100% / 86% | 22% | 3/4 | 100% | PASS (slip) | M&M/Solar/Paras & Netweb AI `58.4%` exact; minor omission: Netweb table showed H1 `₹12,836 / 3,802 / 3,735 Mn` without Q2 `₹7,731 / 2,482 / 2,448 Mn` |

*All 10 answers audited verbatim from [four_suites_answers_dump.txt](./four_suites_answers_dump.txt).*
