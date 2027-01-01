# Financial-Rag — Vectorless PageIndex & MCP Quantitative Research Platform

[![Python 3.10+](https://img.shields.io/badge/python-3.10+-blue.svg)](https://www.python.org/downloads/)
[![FastAPI](https://img.shields.io/badge/FastAPI-0.110+-009688.svg)](https://fastapi.tiangolo.com/)
[![LangGraph](https://img.shields.io/badge/LangGraph-ReAct_Agent-blueviolet.svg)](https://github.com/langchain-ai/langgraph)
[![PageIndex](https://img.shields.io/badge/Retrieval-PageIndex_Vectorless-ff6600.svg)](#retrieval-architecture)
[![MCP](https://img.shields.io/badge/MCP-FastMCP_Enabled-green.svg)](https://modelcontextprotocol.io/)
[![React](https://img.shields.io/badge/Frontend-React_19_+_Vite-61dafb.svg)](https://react.dev/)

An Indian equity research platform combining **vectorless PageIndex tree reasoning** over corporate filings with **deterministic MCP quantitative APIs** (FastMCP tools backed by AWS Lambda + Cloud MySQL REST endpoints). Responses stream with `[SRC-n]` page-level PDF citations and `[SQL-n]` MCP API references—without vector databases or embedding models.

![Financial-Rag Platform Preview](demo1.png)

---

## Retrieval Architecture

Traditional vector RAG chunks filings into fixed windows and ranks by embedding similarity, which frequently splits multi-page tables and blurs fiscal periods. Starting in **v4.0.0**, Financial-Rag replaces dense embeddings (`SentenceTransformer`, `embeddings.npy`) with **`PageIndexTreeReasoner`** (`backend/rag/pageindex_tree.py`) paired with deterministic MCP financial tools (`backend/mcp_server.py` + `backend/schema_bridge/metric_computer.py`).

| Component | Design |
| :--- | :--- |
| **Quantitative Stream (MCP → APIs)** | `mcp_server.py` queries AWS Lambda REST APIs (Cloud MySQL `ai_hedge_fund`) for P&L, Balance Sheet, Cash Flow, Quarterly Results, and Growth metrics; `metric_computer.py` computes EBITDA, EBIT, ROE, ROCE, margins, Debt/Equity, and FCF Margin deterministically in Python. |
| **Stage 0 — Partition & Period Routing** | Indexed SQLite table `documents(symbol, filing_type, fiscal_year DESC, quarter)` (`idx_docs_route`) with default recency caps (`1` Annual Report + `3` Concalls when no period is specified). |
| **Stage 1 — FTS5 BM25 + Local Dense Hybrid Pre-Filter** | SQLite FTS5 (`tree_nodes_fts`, `user_version = 3`, `porter unicode61`, no hardcoded synonym dicts) indexes leaf titles, breadcrumbs, and page text (`max_chars = 16,000`); large annual reports (`> 80` leaves) fuse FTS5 BM25 with local `all-MiniLM-L6-v2` node embeddings (`backend/rag/pageindex_enrich.py`) via RRF. |
| **Stage 2 & 3.5 — Conditional LLM Tree Selection & Backtrack** | `_llm_select` selects winning leaf nodes from enriched outlines (`<= 80` leaves shown in full) + whole-doc IDF-centered snippets, followed by a cost-capped Stage-3.5 sufficiency backtrack (`max 1 call`), drilling down into intact `start_index..end_index` pages ranked with whole-doc IDF BM25 (`_bm25_rank_pages`). |
| **Multi-Company Comparisons** | `aresolve_entities` extracts multiple tickers in left-to-right order (`M&M`, `TVSMOTOR`, `PARAS`, etc.), allocates balanced per-symbol candidates, and interleaves retrieved pages round-robin. |
| **Ingestion Engines (`pageindex_pipeline.py`)** | Supports DeepSeek (default), NVIDIA NIM, Groq, OpenRouter, Gemini, Custom OpenAI-Compatible, PageIndex Cloud API, and `$0` local structural TOC extraction (`build_pageindex_structure`). |

```mermaid
flowchart TD
    User(["User Query (Web UI / WhatsApp / MCP Client)"]) --> API["FastAPI :5000 / FastMCP :8100"]

    subgraph Orchestration ["Orchestration"]
        API --> Mode{"Pipeline Mode"}
        Mode -->|Fast SSE Stream| Fast["FastRAGPipeline"]
        Mode -->|Tool-Calling Agent| ReAct["LangGraph ReAct Agent"]
        Fast & ReAct --> Registry["NSE/BSE EntityRegistry"]
    end

    subgraph QuantStream ["Quantitative Stream — MCP Tools → REST APIs"]
        Registry --> MCP["FastMCP Tools (mcp_server.py)"]
        MCP --> Lambda["AWS Lambda REST API"]
        Lambda --> MarketDB[("Cloud MySQL (ai_hedge_fund)")]
        MCP --> Metrics["metric_computer.py"]
    end

    subgraph QualStream ["Qualitative Stream — PageIndex + FTS5"]
        Registry --> TreeReasoner["PageIndexTreeReasoner (Stage 0 → 1 → 2)"]
        TreeReasoner --> FTS["SQLite idx_docs_route + tree_nodes_fts"]
        FTS --> TreeFiles["wiki/trees/{SYMBOL}/{type}/FY{year}/*.tree.json"]
        TreeFiles --> Drill["Lazy Page Drilldown (wiki/sources/*.json)"]
    end

    Metrics & Drill --> Providers["LLM Synthesis (DeepSeek / Groq / NIM / OpenRouter / Gemini)"]
    Providers --> Response["Markdown + GFM Tables + [SRC-n] / [SQL-n] Citations"]
```

### Corpus Layout (`backend/data/openkb_wiki/`)
- `.openkb/pageindex.db` — SQLite metadata, `idx_docs_route`, `tree_nodes_fts`, and document trees.
- `.openkb/screener_ingested.json` — Persistent URL-hash tracker for Screener.in scraped filings.
- `wiki/trees/{SYMBOL}/{annual_reports|concalls}/FY{year}/[Q#/]*.tree.json` — Partitioned tree skeletons.
- `wiki/sources/*.json` — Cold page-level text lazy-loaded only for selected nodes.
- `wiki/summaries/*.md` — Markdown outlines for `EntityRegistry`, Admin UI, and source drawer previews.

---

## Design Goals: Scalability & Cost

The retrieval layer is **designed to scale** toward larger filing corpora by bounding SQLite lookups with `idx_docs_route` and `tree_nodes_fts` ($O(\log N)$ index lookup + lazy page reads for winning documents, cached in `_TREE_CACHE`) instead of scanning all `pages` blobs or embedding chunks on CPU. Unfiltered global queries (`symbol_filter=None`) cap fallback reads via FTS5 `max_docs=4` and `LIMIT 20`. *(Synthetic 50k scaling was excluded from the current evaluation run via `--skip-scale`.)*

---

## Evaluation & Benchmarks

All claims are tested reproducibly against the real ingested filings under [`evaluvations/`](evaluvations/) with no document re-ingestion during test runs.

### Latest Four-Suite Evaluation (`2027-01-01`, Live Gemini SSE, `N = 40`)

Evaluated across four separate filing regimes (**Single-Doc Concall**, **Multi-Hop Concall**, **Single-Doc Annual Report**, and **Multi-Doc Annual Report**) using `gemini-3.5-flash-lite` (live SSE synthesis) + `gemini-3.1-flash-lite` (Stage-2 tree routing & backtrack), with direct verbatim manual accuracy audits and zero external LLM judges:

- **Reproduce all 4 suites:**
  ```bash
  .\.venv\Scripts\python.exe evaluvations/eval_four_suites.py
  ```
- **Master Summary & Reports:** [`evaluvations/FOUR_SUITES_SUMMARY.md`](evaluvations/FOUR_SUITES_SUMMARY.md) · [`REPORT_SINGLE_DOC_CONCALL.md`](evaluvations/REPORT_SINGLE_DOC_CONCALL.md) · [`REPORT_MULTIHOP_CONCALL.md`](evaluvations/REPORT_MULTIHOP_CONCALL.md) · [`REPORT_SINGLE_DOC_AR.md`](evaluvations/REPORT_SINGLE_DOC_AR.md) · [`REPORT_MULTI_DOC_AR.md`](evaluvations/REPORT_MULTI_DOC_AR.md)

| Suite | N | TTFT/TTFS p50/p95 | Total p50/p95 | Ret p50/p95 | Doc R / P | Page Hit | Page R (entry / micro) | Page P | Δ Page R vs BM25 (entry / micro) | Numeric Match | Valid `[SRC-N]` | Num Grd | Manual Acc (core / strict) |
|---|---:|---|---|---|---|---|---|---|---|---|---|---|---|
| **Single-Doc Concall (No Multi-Hop)** | 10 | 4.91s / 9.83s | 6.10s / 10.85s | 3.29s / 8.18s | 100.0% / 85.0% | 100.0% | 100.0% / 95.0% (`19/20`) | 17.3% | +0.0 pp / +5.0 pp | **100.0%** (`35/35`) | 100.0% (`107/107`) | 98.9% (`91/92`) | **10/10 (100%) / 10/10 (100%)** |
| **Multi-Hop / Multi-Doc Concall** | 10 | 4.01s / 8.86s | 8.59s / 12.83s | 2.82s / 7.58s | 100.0% / 86.3% | 100.0% | 96.7% / 88.4% (`38/43`) | 22.6% | +8.3 pp / +11.6 pp | 91.7% (`33/36`) | 100.0% (`331/331`) | 98.3% (`414/421`) | **9/10 (90%) / 8/10 (80%)** |
| **Single-Doc Annual Report** | 10 | 5.13s / 11.79s | 6.54s / 13.09s | 2.94s / 8.44s | 100.0% / 75.0% | 100.0% | 100.0% / 82.8% (`24/29`) | 17.4% | +0.0 pp / +31.0 pp | **100.0%** (`28/28`) | 100.0% (`137/137`) | **100.0%** (`68/68`) | **10/10 (100%) / 10/10 (100%)** |
| **Multi-Doc Annual Report** | 10 | 5.15s / 9.17s | 9.20s / 13.90s | 3.04s / 7.31s | 100.0% / 73.3% | **100.0%** | **76.7% / 46.4%** (`26/56`) | 14.4% | **+28.3 pp / +14.3 pp** | **82.9%** (`29/35`) | 100.0% (`260/260`) | **95.8%** (`205/214`) | **7/10 (70%) / 6/10 (60%)** |

*Key improvements shipped in `backend/rag/pageindex_enrich.py`, `pageindex_tree.py`, `pageindex_pipeline.py`, and `fast_pipeline.py` (re-enriching all `13/13` filings via `scripts/enrich_pageindex.py`):*
- Splitted oversized nodes (`<= 3` pp concall/PPT, `<= 4` pp AR), repaired inverted `end_index < start_index` spans (`5 -> 0`), added batched Gemini leaf summaries (`tree_enrichment`), and Vision/rupee-glyph repair (`page_repairs`).
- Fixed FTS5 parent-container shadowing (`leaves_only=True`), added whole-doc IDF & dynamic entity framing-token damping in snippet/page BM25, added ranked IDF-snippet-aware Stage-3.5 backtracking (`Standalone` demoted unless requested), and fixed silent `max_chars` chunk truncation in `FastRAGPipeline` (`Single-Doc AR` strict accuracy `8/10 -> 10/10`, `Multi-Doc AR` Page Hit `90% -> 100%` & core accuracy `6/10 -> 7/10`).
- **Remaining open misses in Multi-Doc Suites:** `MC07` missed `2025_Aug_2025_Transcript:[5]` (`₹735 Cr` order book; honestly stated absent), `MA05`/`MA07` missed `2025_Financial_Year_2025_from_bse_part2:[45]` (`₹50 Cr` NCD), and `MA06` missed `SOLARINDS_AR:[9, 16]` (`₹12.16 Cr` FY26 / `₹51.03 Cr` 7-yr R&D).

### Earlier Benchmark (`N = 50`, `2026-12-29` / `2026-12-30`)

- **Dataset:** `N = 50` hand-verified questions ([`evaluvations/questions.jsonl`](evaluvations/questions.jsonl): `12` numeric, `10` narrative, `9` multi-company comparison, `10` paraphrased, `9` unanswerable/NDA)
- **Models:** `openai/gpt-oss-20b` (Stage-2 tree selector); `deepseek-chat` (last complete `N = 50` baseline, `2026-12-29 12:37 UTC`); `openai/gpt-oss-120b` + `qwen/qwen3.8-27b` (post-fix Groq verification, `2026-12-30`)
- **Reproduce:**
  ```bash
  python evaluvations/run_eval.py --skip-scale
  # Or with Groq free-tier pacing (8k TPM / 100 RPD per model):
  python evaluvations/run_eval.py --provider groq --skip-scale
  ```
  Full breakdown: [`evaluvations/REPORT.md`](evaluvations/REPORT.md), baseline raw JSON: [`evaluvations/results.json`](evaluvations/results.json).

### Post-Fix Retrieval & Audit Results (`2026-12-30`, Complete)

| Metric | Pre-Fix (`2026-12-29`) | Post-Fix (`2026-12-30`) | Change |
| :--- | :---: | :---: | :---: |
| **BM25-only Doc Recall@5** (`N=41`) | 90.2% | **95.9%** | **+5.7 pp** |
| **BM25-only Page Hit@5** (`N=41`) | 78.0% | **95.1%** | **+17.1 pp** |
| **BM25-only Page Recall@5** (`N=41`) | 65.8% | **81.7%** | **+15.9 pp** |
| **BM25 + LLM Page Hit@5** (`N=41`) | 73.2% (`37/41` LLM) | **97.6%** (`40/41` LLM) | **+24.4 pp** |
| **Solar AR MCP API Audit** (`10` metrics) | 10/10 (100.0%) | **10/10 (100.0%)** | — |
| **Unit Tests** | 62/62 OK | **64/64 OK** (`15.340s`) | +2 tests |

*(Fixes shipped on `2026-12-30`: purged 3 stub docs from `pageindex.db`, fixed `FY`/`Q` metadata, split `SOLARINDS` `0019` and rebuilt 17-node `HFCL` tree, grouped split `part1/part2` filings in Stage 0, added multi-company period fallback, preserved original query tokens first + banking-scoped synonyms, added Stage-1/Stage-2 RRF fusion with round-robin page drilldown & best-page previews, blocked `maiden`/`dollar` entity false positives, and aliased `TVSMOTOR → TVS` for MCP APIs.)*

### End-to-End QA Results (Baseline Complete + Post-Fix Partial)

| Claim / Run | Test Scope | Measured Result |
| :--- | :--- | :--- |
| **Pre-fix complete baseline** (`2026-12-29`, `deepseek-chat`) | `N = 50` (`41` answerable + `9` unanswerable) | **Answer Acc:** **70.7%** (`29/41`; `38/50 = 76.0%` all) · **Numeric QA:** **48/61 (78.7%)** · **Citations:** **603/658 (91.6%)** · **Refusals:** **9/9 (100.0%)** · **Latency:** `6.91s` p50 / `14.08s` p95 · **\$0.00221 / query** |
| **Post-fix DeepSeek partial** (`2026-12-30`, full context) | `Q01–Q13` *(stopped at `Q14`: `HTTP 402` balance)* | **11/13 (84.6%)** · `Q01–Q07` numeric: **7/7 (100.0%)** (`Q04` `TVSMOTOR` fixed to `ok=True \| cit=25/27`) |
| **Post-fix Groq partial** (`2026-12-30`, `gpt-oss-120b` + `qwen3.8-27b`) | `Q01–Q39` *(stopped at `Q40`: `HTTP 429` daily cap)* | **Answerable:** `23/33` (**69.7%**) · **`numeric`:** **10/11 (90.9%)** · **`paraphrased`:** **6/7 (85.7%)** · **`narrative`:** **7/10 (70.0%)** · **`unanswerable`:** **6/6 (100.0%)** · **`comparison`:** `0/5` (**0.0%**) |
| **Designed to scale** | Architectural goal (`idx_docs_route` + `tree_nodes_fts`) | **Not benchmarked** (`--skip-scale`) |

### Measured Limitations & Open Gaps
- **Upstream quota blocks on full post-fix `N = 50` E2E:** DeepSeek returned `HTTP 402` at `Q14`; Groq free tier (`8,000` TPM / daily token cap) stopped at `Q40` (`evaluvations/results.json` preserves the last complete `2026-12-29` `N = 50` run).
- **Groq comparison truncation (`0/5` on `Q14–Q18`):** Groq's `8,000` TPM cap forced proportional chunk truncation (`16.5k` chars total), dropping secondary sub-metrics on multi-company comparisons despite `97.6%` Page Hit@5 retrieval.
- **Groq citation formatting (`cit=0/0` on most rows):** Only `Q10 (3/3)`, `Q22 (4/4)`, and `Q39 (2/2)` emitted ASCII `[SRC-N]` tags under `gpt-oss-120b` (likely non-ASCII brackets/hyphens elsewhere). Full-context `deepseek-chat` remains recommended for production synthesis and citation auditing.

---

## Key Features

- **Visual PDF Page & Figure Citations (`backend/server.py`, `frontend-app/`):** Inline `doc.pdf p.N` pills, hover page preview cards, `GET /api/documents/view`, PyMuPDF page snapshots (`/api/documents/page-image`), extracted chart images (`/api/documents/extracted-image`), and `SourceDrawer` PDF iframe navigation.
- **Screener.in Fallback Scraper (`backend/rag/screener_scraper.py`):** Scrapes `#documents` for Annual Reports, Concalls, and PPTs when Lambda/MinIO lacks filings for a ticker, tracking ingested URLs in `.openkb/screener_ingested.json`.
- **Runtime Provider & Key Manager (`backend/config/provider_settings.py`):** Configure DeepSeek (primary), Groq, NVIDIA NIM, OpenRouter, Gemini, or custom OpenAI-compatible endpoints live from the Admin UI (`backend/data/provider_settings.json`).
- **28-Tool FastMCP Server (`backend/mcp_server.py`):** Exposes entity resolution, financial statements, `metric_computer.py` ratios, market/macro data, and `search_company_documents` over `stdio`, `--sse`, or `--http` (port `8100`) for IDEs and the LangGraph ReAct agent (`backend/agent/`).
- **Auth, Watchlists & WhatsApp Bot:** MySQL user/chat/watchlist persistence (`nifty_rag_users`, JSON fallback when local MySQL is absent), NSE/BSE alert feeds (`backend/alerts/`), and Meta WhatsApp Cloud API webhook (`/webhook/whatsapp`).

---

## Setup & Running Locally

See [SETUP_GUIDE.md](SETUP_GUIDE.md) and [deployment/DEPLOYMENT_GUIDE.md](deployment/DEPLOYMENT_GUIDE.md) for full environment and deployment details.

```bash
git clone https://github.com/Import-Saurabh/Financial-Rag.git
cd Financial-Rag

python -m venv .venv
.\.venv\Scripts\activate       # Windows (source .venv/bin/activate on macOS/Linux)
pip install -r Requirements.txt

cd frontend-app && npm install && cd ..
```

Configure [`.env`](.env.example):
```env
DEEPSEEK_API_KEY=your_deepseek_api_key
GROQ_API_KEY=your_groq_api_key
GEMINI_API_KEY=your_gemini_api_key
OPENROUTER_API_KEY=your_openrouter_api_key
NVIDIA_API_KEY=your_nvidia_api_key
FINRAG_PORT=5000
FINRAG_API_BASE=https://zhwbvtkibdyhjy42gubo3qbsxq0pifuv.lambda-url.ap-south-1.on.aws
```

Run backend (`http://localhost:5000`, Swagger at `/docs`) and optional frontend dev server:
```bash
python backend/server.py
# Optional dev UI:
cd frontend-app && npm run dev
```

Run unit tests (`86` tests passing):
```bash
.\.venv\Scripts\python.exe -m unittest discover -s tests -p "test_*.py" -v
```

Run MCP server standalone:
```bash
python backend/mcp_server.py          # stdio
python backend/mcp_server.py --sse    # SSE :8100
python backend/mcp_server.py --http   # Streamable HTTP :8100
```

---

## Release History

- **`v4.2.0`:** Visual exact-PDF-page & extracted-figure citations, page-span FTS5 indexing + Stage-2 LLM reasoning for concalls/PPTs, balanced multi-company routing, and reproducible evaluation suite (`evaluvations/`).
- **`v4.1.0`:** Partitioned `wiki/trees/` hierarchy with FTS5 BM25 routing, multi-sector synonyms, Screener.in scraper, runtime provider/key manager, and ingestion optimizations.
- **`v4.0.0`:** Vectorless `PageIndexTreeReasoner` replacing dense embeddings and cross-encoder rerankers.
- **`v3.0.0` (`e5a885f`):** Final Hybrid RAG milestone (vector + BM25 retrieval, MySQL user persistence, WhatsApp portfolio, citation dedup).
- **`v2.0.0`:** Initial OpenKB + PageIndex architecture release.

## Documentation

- [SETUP_GUIDE.md](SETUP_GUIDE.md) · [docs/HLD.md](docs/HLD.md) · [docs/LLD.md](docs/LLD.md) · [docs/MYSQL_USER_DB_SCHEMA_DESIGN.md](docs/MYSQL_USER_DB_SCHEMA_DESIGN.md) · [deployment/DEPLOYMENT_GUIDE.md](deployment/DEPLOYMENT_GUIDE.md)
