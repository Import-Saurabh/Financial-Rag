# Single-Doc Annual Report (`N = 10`)

- **Date**: 2027-01-01 11:21 UTC
- **Dataset**: [suite_single_doc_ar.jsonl](./suite_single_doc_ar.jsonl)
- **Models**: Synthesis `gemini-3.5-flash-lite` (live SSE stream) · Stage-2 / Backtrack `gemini-3.1-flash-lite` *(zero DeepSeek, zero external LLM judge)*

## 1. Latency & TTFT / TTFS

| Stage | p50 | p95 |
|---|---|---|
| Retrieval (Stage 0–3.5) | 2.935s | 8.440s |
| **TTFT / TTFS (End-to-End to 1st Token)** | **5.127s** | **11.793s** |
| LLM TTFT (after retrieval) | 2.261s | 3.657s |
| **Total Streaming Latency** | **6.540s** | **13.093s** |

## 2. Retrieval Recall, Precision & Stage Change (BM25-only → Full Pipeline)

| Metric | BM25-only | Full Pipeline | Change (Δ) |
|---|---|---|---|
| Doc Recall | 100.0% | **100.0%** | +0.0 pp |
| Doc Precision | 75.0% | **75.0%** | +0.0 pp |
| Page Hit | 100.0% | **100.0%** | +0.0 pp |
| Page Recall (doc-entry) | 100.0% | **100.0%** | +0.0 pp |
| Page Recall (micro) | 51.7% | **82.8%** (24/29) | +31.0 pp |
| Page Precision (micro) | 30.0% | **17.4%** (24/138) | -12.6 pp |

## 3. Groundedness, Numeric Match & Accuracy

| Metric | Value |
|---|---|
| Numeric Exact Match | **100.0%** (28/28) |
| Valid `[SRC-N]` Citations | **100.0%** (137/137) |
| Deterministic Numeric Claim Groundedness | **100.0%** (68/68) |
| Answer Accuracy (Direct Manual Review) | **10/10 (100.0%) core-correct · 10/10 (100.0%) strict zero-slip** |

## 4. Per-Question Results

| ID | Symbols | Ret (s) | TTFT (s) | Total (s) | Doc R / P | Page R (entry/micro) | Page P | Num | Grd | Manual | Misses / Notes |
|---|---|---|---|---|---|---|---|---|---|---|---|
| SA01 | SOLARINDS | 3.46 | 5.11 | 6.67 | 100% / 100% | 100% / 100% | 21% | 4/4 | 100% | PASS | — |
| SA02 | SOLARINDS | 2.43 | 3.68 | 4.91 | 100% / 100% | 100% / 100% | 36% | 3/3 | 100% | PASS | — |
| SA03 | SOLARINDS | 5.69 | 8.52 | 10.88 | 100% / 100% | 100% / 100% | 15% | 4/4 | 100% | PASS | Consolidated `₹6,277.20 / ₹1,467.84 / ₹4,976.92 Cr / 2.06 / 0.23 / 20.10` + separate Standalone column |
| SA04 | SOLARINDS | 2.61 | 4.51 | 6.23 | 100% / 100% | 100% / 50% | 14% | 3/3 | 100% | PASS | — |
| SA05 | SOLARINDS | 3.08 | 5.14 | 6.41 | 100% / 100% | 100% / 67% | 14% | 3/3 | 100% | PASS | — |
| SA06 | APOLLO | 2.80 | 6.30 | 8.03 | 100% / 50% | 100% / 67% | 14% | 3/3 | 100% | PASS | — |
| SA07 | APOLLO | 2.46 | 3.44 | 4.82 | 100% / 50% | 100% / 100% | 7% | 3/3 | 100% | PASS | — |
| SA08 | APOLLO | 2.34 | 4.80 | 5.12 | 100% / 50% | 100% / 100% | 29% | 1/1 | 100% | PASS | — |
| SA09 | APOLLO | 10.69 | 14.47 | 14.90 | 100% / 50% | 100% / 67% | 15% | 3/3 | 100% | PASS | — |
| SA10 | APOLLO | 3.07 | 6.44 | 7.05 | 100% / 50% | 100% / 100% | 7% | 1/1 | 100% | PASS | — |

*All 10 answers audited verbatim from [four_suites_answers_dump.txt](./four_suites_answers_dump.txt): `28/28` numeric, `137/137` valid `[SRC-N]`, `68/68` deterministic groundedness, `10/10` strict.*
