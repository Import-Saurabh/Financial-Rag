# Financial-Rag Evaluation Report

- **Last Complete `N = 50` Baseline Run:** `2026-12-29 12:37 UTC` (`deepseek-chat` synthesis & judge, `openai/gpt-oss-20b` Stage-2; raw output in `evaluvations/results.json`)
- **Post-Fix Verification Run:** `2026-12-30` (complete `N = 41` retrieval ablation & `10/10` AR MCP audit; partial E2E runs stopped by upstream API quotas—DeepSeek `HTTP 402` at `Q14`, Groq `HTTP 429` at `Q40`)
- **Dataset:** `evaluvations/questions.jsonl` (`N = 50` hand-verified questions across 9 ingested companies + unanswerable probes; `13` clean indexed filings)
- **Stage-2 Tree Selector:** `openai/gpt-oss-20b` (Groq)

## 1. Post-Fix Verification (`2026-12-30`) vs Pre-Fix Baseline (`2026-12-29`)

| Metric | Pre-Fix Complete (`2026-12-29`, `N=50`) | Post-Fix (`2026-12-30`) | Notes |
|---|---|---|---|
| **BM25-only Doc Recall@5** (`N=41`) | 90.2% | **95.9%** | Complete (`+5.7 pp`) |
| **BM25-only Page Hit@5** (`N=41`) | 78.0% | **95.1%** | Complete (`+17.1 pp`) |
| **BM25-only Page Recall@5** (`N=41`) | 65.8% | **81.7%** | Complete (`+15.9 pp`) |
| **BM25 + LLM Page Hit@5** (`N=41`) | 73.2% (`37/41` LLM) | **97.6%** (`40/41` LLM) | Complete (`+24.4 pp`; reproduced twice) |
| **Solar AR MCP API Audit** (`10`) | 10/10 (100.0%) | **10/10 (100.0%)** | Complete (`TVSMOTOR -> TVS` alias also verified `200 OK`) |
| **End-to-End Answer Accuracy** | 70.7% (`29/41` ans; `38/50` all) | **Partial** — DeepSeek `Q01–Q13`: `11/13` (`84.6%`); Groq `Q01–Q39`: `23/33` ans (`69.7%`), `6/6` unans (`100.0%`) | DeepSeek hit `402` at `Q14`; Groq hit `429` at `Q40` |
| **Numeric QA Category** | 9/12 (75.0%) | **Partial** — DeepSeek `Q01–Q07`: `7/7` (`100.0%`); Groq `Q01–Q34`: `10/11` (`90.9%`) | `Q04` (`TVSMOTOR`) & `Q33` (`NETWEB`) fixed to `True` |
| **Comparison Category** | 3/9 (33.3%) | **Partial (Groq truncated)** `Q14–Q18`: `0/5` (`0.0%`) | Groq `8k` TPM forced `16.5k`-char truncation across paired filings |
| **Unanswerable Refusals** | 9/9 (100.0%) | **Partial (Groq)** `Q25–Q30`: `6/6` (`100.0%`) | Zero hallucinations |
| **Unit Tests** | 62/62 OK | **64/64 OK** (`15.340s`) | Includes new query, split-filing, and entity tests |

### Post-Fix Partial Groq Breakdown (`task-839`, `Q01–Q39`, `openai/gpt-oss-120b` + `qwen/qwen3.8-27b`)
- **Completed:** `39 / 50` before `HTTP 429` daily cap on `openai/gpt-oss-120b` at `Q40`.
- **Category results:** `numeric` **10/11 (90.9%)**, `paraphrased` **6/7 (85.7%)**, `narrative` **7/10 (70.0%)** (`Q35` `APOLLO` split `part1/part2` fixed to `True`), `unanswerable` **6/6 (100.0%)**, `comparison` **0/5 (0.0%)** *(affected by `_compact_context_for_groq` truncating multi-company pages to fit `8,000` TPM)*.
- **Failures:** `Q09`, `Q13`, `Q14`, `Q15`, `Q16`, `Q17`, `Q18`, `Q20`, `Q34`, `Q36`.
- **Citations:** Only `Q10 (3/3)`, `Q22 (4/4)`, and `Q39 (2/2)` (`9/9`) emitted ASCII `[SRC-N]` tags; remaining rows logged `cit=0/0` (non-ASCII brackets/hyphens emitted by `gpt-oss-120b`).

### Post-Fix Partial DeepSeek Breakdown (`task-790`, `Q01–Q13`, `deepseek-chat`, full context)
- **Completed:** `13 / 50` before `HTTP 402 Payment Required` at `Q14`.
- **Results:** `11 / 13` (**84.6%**); `Q01–Q07` numeric **7/7 (100.0%)** (`Q04` `TVSMOTOR` fixed to `ok=True | cit=25/27`); `Q09` and `Q13` missed.

---

## 2. Last Complete `N = 50` Baseline (`2026-12-29 12:37 UTC`, Pre-Fix, `evaluvations/results.json`)

| Claim | Test | Result |
|---|---|---|
| Retrieval & QA accuracy | Pre-fix RAG pipeline (`N=41` answerable) | Doc Recall@5 **93.5%**, Page Hit@5 **73.2%** (LLM tree used 37/41); End-to-End Answer Accuracy **70.7%** |
| Accurate numbers | AR audited match + numeric QA | Solar AR MCP API audit: **10/10 (100.0%)**; Numeric QA targets: **48/61 (78.7%)** |
| Exact page citations | Cited page supports `[SRC-N]` claim | **603/658 (91.6%)** |
| Doesn't make things up | Unanswerable questions (`N=9`) | **100.0%** refused |
| Fast and cheap | Per-query telemetry (`N=50`) | p50 **6.912s**, p95 **14.082s**, mean **7206 tok**, **\$0.00221/query** |

### Pre-Fix Stage Ablation (`BM25-Only` vs `BM25 + LLM Tree Selection`, `N = 41`)

*Stage-2 LLM mode succeeded on 37/41 queries; remaining 4 used `heuristic_tree` fallback.*

| Stage | Doc Recall@5 | Page Hit@5 | Page Recall@5 | p50 Retrieval (ms) | p95 Retrieval (ms) |
|---|---|---|---|---|---|
| BM25 / Heuristic Only | 90.2% | 78.0% | 65.8% | 19.7 | 32.5 |
| BM25 + LLM Tree Selection | 93.5% | 73.2% | 63.4% | 3799.4 | 14258.1 |

> **What changed after fixes (`2026-12-30`):** Fixing `pageindex.db` metadata/junk docs, splitting `SOLARINDS` `0019` and `HFCL` into 17 nodes, grouping split `part1/part2` filings in Stage 0, keeping original tokens first + banking-scoped synonyms in Stage 1, and fusing Stage-1 + Stage-2 via RRF with round-robin page drilldown & best-page previews flipped Stage-2 from **−4.8 pp** behind BM25-only to **+2.5 pp ahead** (`95.1%` BM25-only → **`97.6%`** BM25+LLM Page Hit@5).

### Pre-Fix End-to-End Breakdown by Category (`N = 50`)

| Category | Passed | Accuracy |
|---|---|---|
| `paraphrased` | 9 / 10 | 90.0% |
| `narrative` | 8 / 10 | 80.0% |
| `numeric` | 9 / 12 | 75.0% |
| `comparison` | 3 / 9 | 33.3% |
| `unanswerable` | 9 / 9 | 100.0% |
| **Answerable Subtotal** | **29 / 41** | **70.7%** |
| **Overall (incl. Refusals)** | **38 / 50** | **76.0%** |

## 3. Annual Report Numeric Audit (`SOLARINDS` FY2025-26)

| Metric | Annual Report | System MCP API / Computed | Diff % | Match | Source |
|---|---|---|---|---|---|
| Revenue from operations (Cr) | 9837.74 | 9838.0 | 0.0% | PASS | p.254 (9,837.74 Cr; rounded 9,838 on p.9) |
| Operating Profit / EBITDA (Cr) | 2749.79 | 2717.0 | 1.19% | PASS | p.57 (2,749.79 Cr incl. other income) |
| Finance Costs (Cr) | 133.97 | 134.0 | 0.02% | PASS | p.254 (133.97 Cr) |
| Depreciation & Amort. (Cr) | 250.87 | 251.0 | 0.05% | PASS | p.254 (250.87 Cr) |
| Profit Before Tax (Cr) | 2365.22 | 2365.0 | 0.01% | PASS | p.254 (2,365.22 Cr) |
| Profit After Tax (Cr) | 1736.64 | 1737.0 | 0.02% | PASS | p.254 (1,736.64 Cr; rounded 1,737 on p.9) |
| Basic/Diluted EPS (INR) | 185.39 | 185.38 | 0.01% | PASS | p.254 (185.39) |
| Return on Net Worth / ROE (%) | 27.67 | 27.67 | 0.0% | PASS | p.56 (27.67%; note p.9 lists 32.49%) |
| Debt / Equity Ratio (x) | 0.23 | 0.24 | 4.35% | PASS | p.56 (0.23) |
| Net Profit Margin (%) | 17.65 | 17.66 | 0.06% | PASS | p.56 (17.65%) |

## 4. Reproduce

```bash
# Full-context evaluation (requires funded DEEPSEEK_API_KEY + GROQ_API_KEY)
python evaluvations/run_eval.py --skip-scale

# Groq-only evaluation (rate-limited to 100 RPD / 8k TPM per model)
python evaluvations/run_eval.py --provider groq --skip-scale
```
