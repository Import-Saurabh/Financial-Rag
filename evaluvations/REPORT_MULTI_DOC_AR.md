# Multi-Doc Annual Report (`N = 10`)

- **Date**: 2027-01-01 11:23 UTC
- **Dataset**: [suite_multi_doc_ar.jsonl](./suite_multi_doc_ar.jsonl)
- **Models**: Synthesis `gemini-3.5-flash-lite` (live SSE stream) · Stage-2 / Backtrack `gemini-3.1-flash-lite` *(zero DeepSeek, zero external LLM judge)*

## 1. Latency & TTFT / TTFS

| Stage | p50 | p95 |
|---|---|---|
| Retrieval (Stage 0–3.5) | 3.040s | 7.310s |
| **TTFT / TTFS (End-to-End to 1st Token)** | **5.154s** | **9.172s** |
| LLM TTFT (after retrieval) | 1.764s | 2.934s |
| **Total Streaming Latency** | **9.198s** | **13.897s** |

## 2. Retrieval Recall, Precision & Stage Change (BM25-only → Full Pipeline)

| Metric | BM25-only | Full Pipeline | Change (Δ) |
|---|---|---|---|
| Doc Recall | 100.0% | **100.0%** | +0.0 pp |
| Doc Precision | 73.3% | **73.3%** | +0.0 pp |
| Page Hit | 70.0% | **100.0%** | +30.0 pp |
| Page Recall (doc-entry) | 48.3% | **76.7%** | +28.3 pp |
| Page Recall (micro) | 32.1% | **46.4%** (26/56) | +14.3 pp |
| Page Precision (micro) | 12.9% | **14.4%** (26/180) | +1.6 pp |

## 3. Groundedness, Numeric Match & Accuracy

| Metric | Value |
|---|---|
| Numeric Exact Match | **82.9%** (29/35) |
| Valid `[SRC-N]` Citations | **100.0%** (260/260) |
| Deterministic Numeric Claim Groundedness | **95.8%** (205/214) |
| Answer Accuracy (Direct Manual Review) | **7/10 (70.0%) core-correct · 6/10 (60.0%) strict zero-slip** |

## 4. Per-Question Results

| ID | Symbols | Ret (s) | TTFT (s) | Total (s) | Doc R / P | Page R (entry/micro) | Page P | Num | Grd | Manual | Misses / Notes |
|---|---|---|---|---|---|---|---|---|---|---|---|
| MA01 | SOLARINDS,APOLLO | 3.36 | 5.85 | 9.06 | 100% / 67% | 100% / 50% | 17% | 4/4 | 97% | PASS | — |
| MA02 | SOLARINDS,APOLLO | 3.04 | 6.30 | 9.19 | 100% / 67% | 100% / 33% | 11% | 4/4 | 100% | PASS | Solar `15,727` + Apollo `405` (`332/73`) exact |
| MA03 | SOLARINDS,APOLLO | 2.79 | 3.88 | 8.03 | 100% / 67% | 50% / 33% | 6% | 4/4 | 100% | PASS | Exact `40+`, `90+`, `55k / 40k / 350k` (`40+` found on `p.24` though `pp.9, 16` not in top-18) |
| MA04 | SOLARINDS,APOLLO | 3.04 | 5.58 | 10.04 | 100% / 67% | 100% / 71% | 28% | 2/2 | 94% | PASS | Pinaka, Nagastra-1 (`450`), IDL Explosives, Prachand all exact |
| MA05 | SOLARINDS,APOLLO | 5.93 | 7.66 | 13.03 | 100% / 67% | 50% / 33% | 6% | 2/3 | 83% | FAIL | `2025_Financial_Year_2025_from_bse_part2:[45]` — Solar NW/CAPEX/Borrowings exact; Apollo `₹50 Cr` NCD missed |
| MA06 | SOLARINDS,APOLLO | 2.93 | 4.35 | 9.20 | 100% / 67% | 50% / 33% | 6% | 0/3 | 85% | FAIL | `SOLARINDS_AR:[9, 16]` — cited BRSR R&D `₹2.40 Cr` (`0.07%`) instead of Highlights `₹12.16 Cr` FY26 / `₹51.03 Cr` 7-yr / `₹24.82 Cr` prod dev |
| MA07 | APOLLO | 2.66 | 3.94 | 5.68 | 100% / 100% | 50% / 17% | 8% | 3/4 | 90% | FAIL | `APOLLO_p2:[4, 21, 45]` — `405` (`332/73`), rev/EBITDA, and 3 plants exact; `₹50 Cr` NCD missed (honestly disclosed absent) |
| MA08 | SOLARINDS,APOLLO | 8.44 | 10.41 | 14.61 | 100% / 67% | 100% / 67% | 22% | 4/4 | 92% | PASS | — |
| MA09 | SOLARINDS,APOLLO | 3.25 | 4.41 | 10.15 | 100% / 100% | 67% / 56% | 28% | 4/4 | 100% | PASS | All numbers exact despite `APOLLO_p1:[6, 7]` miss |
| MA10 | SOLARINDS,APOLLO | 2.93 | 4.73 | 8.88 | 100% / 67% | 100% / 43% | 13% | 2/3 | 93% | PASS (slip) | Core global vs domestic alliances exact; slips: omitted `1985` & `₹2,634 Cr`, and wrote MIHAN SEZ `₹2,780 Cr` vs `SOLARINDS_AR p.6` text `12,780 Cr.` |

*All 10 answers audited verbatim from [four_suites_answers_dump.txt](./four_suites_answers_dump.txt).*
