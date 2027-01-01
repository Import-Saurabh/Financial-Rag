# Single-Doc Concall (No Multi-Hop) (`N = 10`)

- **Date**: 2027-01-01 11:18 UTC
- **Dataset**: [suite_single_doc_concall.jsonl](./suite_single_doc_concall.jsonl)
- **Models**: Synthesis `gemini-3.5-flash-lite` (live SSE stream) · Stage-2 / Backtrack `gemini-3.1-flash-lite` *(zero DeepSeek, zero external LLM judge)*

## 1. Latency & TTFT / TTFS

| Stage | p50 | p95 |
|---|---|---|
| Retrieval (Stage 0–3.5) | 3.285s | 8.178s |
| **TTFT / TTFS (End-to-End to 1st Token)** | **4.912s** | **9.830s** |
| LLM TTFT (after retrieval) | 1.236s | 2.395s |
| **Total Streaming Latency** | **6.098s** | **10.852s** |

## 2. Retrieval Recall, Precision & Stage Change (BM25-only → Full Pipeline)

| Metric | BM25-only | Full Pipeline | Change (Δ) |
|---|---|---|---|
| Doc Recall | 100.0% | **100.0%** | +0.0 pp |
| Doc Precision | 85.0% | **85.0%** | +0.0 pp |
| Page Hit | 100.0% | **100.0%** | +0.0 pp |
| Page Recall (doc-entry) | 100.0% | **100.0%** | +0.0 pp |
| Page Recall (micro) | 90.0% | **95.0%** (19/20) | +5.0 pp |
| Page Precision (micro) | 36.0% | **17.3%** (19/110) | -18.7 pp |

## 3. Groundedness, Numeric Match & Accuracy

| Metric | Value |
|---|---|
| Numeric Exact Match | **100.0%** (35/35) |
| Valid `[SRC-N]` Citations | **100.0%** (107/107) |
| Deterministic Numeric Claim Groundedness | **98.9%** (91/92) |
| Answer Accuracy (Direct Manual Review) | **10/10 (100.0%) core-correct · 10/10 (100.0%) strict zero-slip** |

## 4. Per-Question Results

| ID | Symbols | Ret (s) | TTFT (s) | Total (s) | Doc R / P | Page R (entry/micro) | Page P | Num | Grd | Manual | Misses / Notes |
|---|---|---|---|---|---|---|---|---|---|---|---|
| SC01 | M&M | 10.77 | 12.65 | 14.11 | 100% / 50% | 100% / 100% | 25% | 4/4 | 100% | PASS | — |
| SC02 | M&M | 4.06 | 6.38 | 6.77 | 100% / 50% | 100% / 100% | 18% | 4/4 | 100% | PASS | — |
| SC03 | M&M | 2.62 | 4.09 | 4.51 | 100% / 50% | 100% / 50% | 8% | 3/3 | 100% | PASS | — |
| SC04 | SOLARINDS | 2.21 | 4.66 | 5.67 | 100% / 100% | 100% / 100% | 12% | 3/3 | 100% | PASS | — |
| SC05 | SOLARINDS | 3.95 | 5.16 | 6.87 | 100% / 100% | 100% / 100% | 20% | 4/4 | 100% | PASS | — |
| SC06 | NETWEB | 4.01 | 5.22 | 6.53 | 100% / 100% | 100% / 100% | 27% | 4/4 | 94% | PASS | Uncited `100.0%` row-share baseline caused 94% deterministic check; all metrics exact |
| SC07 | NETWEB | 2.16 | 3.37 | 4.72 | 100% / 100% | 100% / 100% | 18% | 4/4 | 100% | PASS | — |
| SC08 | PARAS | 2.56 | 3.42 | 3.89 | 100% / 100% | 100% / 100% | 8% | 3/3 | 100% | PASS | — |
| SC09 | PARAS | 2.16 | 3.17 | 3.92 | 100% / 100% | 100% / 100% | 17% | 3/3 | 100% | PASS | — |
| SC10 | APOLLO | 5.01 | 6.27 | 6.71 | 100% / 100% | 100% / 100% | 18% | 3/3 | 100% | PASS | — |

*All 10 answers audited verbatim from [four_suites_answers_dump.txt](./four_suites_answers_dump.txt).*
