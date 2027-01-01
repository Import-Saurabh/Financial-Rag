# Master Summary — Four-Suite RAG Evaluation

- **Date**: 2027-01-01 11:23 UTC *(Unified clean 40-question run after all root-cause fixes)*
- **Models**: Synthesis `gemini-3.5-flash-lite` (live SSE) · Stage-2 / Backtrack `gemini-3.1-flash-lite` *(zero DeepSeek, zero Groq/OpenRouter fallback, zero external LLM judge)*
- **Raw Answers Audited Verbatim**: [four_suites_answers_dump.txt](./four_suites_answers_dump.txt)

| Suite | N | TTFT p50/p95 | Total p50/p95 | Ret p50/p95 | Doc R / P | Page Hit | Page R (entry/micro) | Page P | Δ Page R vs BM25 (entry / micro) | Numeric | Valid Cit | Num Grd | Manual Acc (core / strict) |
|---|---:|---|---|---|---|---|---|---|---|---|---|---|---|
| [Single-Doc Concall (No Multi-Hop)](./REPORT_SINGLE_DOC_CONCALL.md) | 10 | 4.91s / 9.83s | 6.10s / 10.85s | 3.29s / 8.18s | 100.0% / 85.0% | 100.0% | 100.0% / 95.0% (19/20) | 17.3% | +0.0 pp / +5.0 pp | 100.0% (35/35) | 100.0% (107/107) | 98.9% (91/92) | **10/10 (100%) / 10/10 (100%)** |
| [Multi-Hop / Multi-Doc Concall](./REPORT_MULTIHOP_CONCALL.md) | 10 | 4.01s / 8.86s | 8.59s / 12.83s | 2.82s / 7.58s | 100.0% / 86.3% | 100.0% | 96.7% / 88.4% (38/43) | 22.6% | +8.3 pp / +11.6 pp | 91.7% (33/36) | 100.0% (331/331) | 98.3% (414/421) | **9/10 (90%) / 8/10 (80%)** |
| [Single-Doc Annual Report](./REPORT_SINGLE_DOC_AR.md) | 10 | 5.13s / 11.79s | 6.54s / 13.09s | 2.94s / 8.44s | 100.0% / 75.0% | 100.0% | 100.0% / 82.8% (24/29) | 17.4% | +0.0 pp / +31.0 pp | **100.0% (28/28)** | 100.0% (137/137) | **100.0% (68/68)** | **10/10 (100%) / 10/10 (100%)** |
| [Multi-Doc Annual Report](./REPORT_MULTI_DOC_AR.md) | 10 | 5.15s / 9.17s | 9.20s / 13.90s | 3.04s / 7.31s | 100.0% / 73.3% | **100.0%** | **76.7% / 46.4% (26/56)** | 14.4% | **+28.3 pp / +14.3 pp** | **82.9% (29/35)** | 100.0% (260/260) | **95.8% (205/214)** | **7/10 (70%) / 6/10 (60%)** |

## Honest Audit Summary

- **Single-Doc Suites (`20/20` Strict Zero-Slip)**:
  - Both **Single-Doc Concall** and **Single-Doc Annual Report** achieved **10/10 (100%)** core & strict accuracy, **100%** Doc Recall, **100%** Page Hit, **100%** doc-entry Page Recall, **100%** Numeric Exact Match (`35/35` & `28/28`), **100%** valid `[SRC-N]` citations (`107/107` & `137/137`), and `98.9%–100.0%` groundedness.
- **Multi-Hop / Multi-Doc Concall (`9/10` Core · `8/10` Strict)**:
  - `MC06` (`Q1 FY27` slip) and `[VST]` tag slips from earlier were eliminated cleanly (`MC06` is now strict PASS; `MC08` added Auto PBIT `9.8%`).
  - Only `MC07` failed due to a Stage-2 miss on `2025_Aug_2025_Transcript:[5]` (`₹735 Cr` order book; model honestly stated Not Disclosed instead of fabricating a sum). `MC10` showed Netweb H1 breakdown in the table alongside Q2 AI `58.4%`.
- **Multi-Doc Annual Report (`7/10` Core · `6/10` Strict)**:
  - Compared with pre-fix baseline (`Page Hit 90% → 100%`, `PageR 71.7% / 41.1% → 76.7% / 46.4%`, `Numeric 80.0% → 82.9%`, `Grd 91.8% → 95.8%`), `MA02` (`15,727` + `405`), `MA03` (`40+`, `90+`, `55k/40k/350k`), and `MA04` (`Prachand`) all passed strictly.
  - Remaining misses: `MA05` & `MA07` missed `2025_Financial_Year_2025_from_bse_part2:[45]` (`₹50 Cr` NCD; `MA07` honestly disclosed it absent and got `405/332/73` + rev/EBITDA/plants right), `MA06` missed `SOLARINDS_AR:[9, 16]` (cited BRSR `₹2.40 Cr` instead of Highlights `₹12.16 Cr / ₹51.03 Cr / ₹24.82 Cr`), and `MA10` had minor omissions (`1985`, `₹2,634 Cr`) plus `₹2,780 Cr` vs `SOLARINDS_AR p.6` text `12,780 Cr.`.
