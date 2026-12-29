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
| **Stage 1 — FTS5 BM25 Node Pre-Filter** | SQLite FTS5 (`tree_nodes_fts`, `user_version = 2`) indexes node titles, breadcrumbs, and page-span text with sector synonym expansion (`_SYNONYMS`) and boilerplate exclusion. |
| **Stage 2 — Conditional LLM Tree Selection** | `_llm_select` (Groq) selects candidate nodes from pruned outlines with 260-char page previews, then drills down into intact `start_index..end_index` pages from `wiki/sources/*.json` ranked via `_bm25_rank_pages`. |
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

The retrieval layer is **designed to scale** toward 50,000+ filings by bounding SQLite lookups with `idx_docs_route` and `tree_nodes_fts` ($O(\log N)$ index lookup + $O(1)$ lazy page reads for winning documents, cached in `_TREE_CACHE`) instead of scanning all `pages` blobs or embedding chunks on CPU. Unfiltered global queries (`symbol_filter=None`) cap fallback reads via FTS5 `max_docs=4` and `LIMIT 20`. See the synthetic scaling benchmark below for measured latencies up to 50,000 filings.

---

## Evaluation & Benchmarks

All claims are tested reproducibly under [`evaluvations/`](evaluvations/) against the 15 ingested filings (`SOLARINDS`, `M&M`, `TVSMOTOR`, `DATAPATTNS`, `HFCL`, `NETWEB`, `PARAS`, `RADICO`, `APOLLO`) and unanswerable probes.

- **Date:** `2026-12-29` (`2026-12-29 06:33 UTC`)
- **Sample Size:** `N = 30` hand-verified questions ([`evaluvations/questions.jsonl`](evaluvations/questions.jsonl): `7` numeric, `6` narrative, `5` multi-company comparison, `6` paraphrased, `6` unanswerable/NDA)
- **Models:** `deepseek-chat` (synthesis for both v3 & v4), `openai/gpt-oss-20b` via Groq (v4 Stage-2 tree selection), `all-MiniLM-L6-v2` on CPU (v3 `e5a885f`)
- **Reproduce:**
  ```bash
  python evaluvations/run_eval.py
  ```
  Raw per-query telemetry and failure analysis: [`evaluvations/results.json`](evaluvations/results.json), [`evaluvations/REPORT.md`](evaluvations/REPORT.md).

### Claim Verification Results

| Claim | Test | Measured Result |
| :--- | :--- | :--- |
| **Better than vector/hybrid RAG** | v3 (`e5a885f`) vs v4 (`PageIndex`), same 15 filings, questions & `deepseek-chat` LLM (`N=24` answerable) | **Page Hit@5:** v4 **79.2%** vs v3 **29.2%** · **Doc Recall@5:** v4 **95.1%** vs v3 **55.6%** · **Answer Accuracy:** v4 **62.5%** (`15/24`) vs v3 **25.0%** (`6/24`) |
| **Accurate numbers** | `SOLARINDS` FY26 AR MCP API audit (`10` metrics) + numeric QA (`30` targets) | **AR MCP Audit:** **10/10 (100.0%)** within rounding · **Numeric QA:** **25/30 (83.3%)** |
| **Exact page citations** | Every `[SRC-N]` claim audited against full cited page text (`N=420` citations) | **372/420 (88.6%)** supported by cited page |
| **Doesn't make things up** | Unanswerable, NDA, future-year (`FY2028-29`), and out-of-corpus (`INFY`) probes (`N=6`) | **6/6 (100.0%)** refused *(v3: 6/6 = 100.0%)* |
| **Fast and cheap** | Logged across all 30 queries (Stage-2 + Synthesis) | **p50:** `6.34s` · **p95:** `14.47s` · **Mean:** `5,950 tokens` · **\$0.00183 / query** |
| **Designed to scale to 50,000 filings** | Synthetic `pageindex.db` + FTS5 at 100, 1k, 10k, 50k filings (`use_llm=False`) | **Symbol-routed @ 50k:** `333.7 ms` p50 / `677.7 ms` p95 · **Global fallback @ 50k:** `551.2 ms` p50 / `977.5 ms` p95 |

### Stage Ablation (`BM25-Only` vs `BM25 + LLM Tree Selection`, `N = 24`)

| Stage | Doc Recall@5 | Page Hit@5 | Page Recall@5 | p50 Retrieval | p95 Retrieval |
| :--- | :---: | :---: | :---: | :---: | :---: |
| **BM25 / Heuristic Only** (`use_llm=False`) | 88.9% | 75.0% | 61.1% | `30.6 ms` | `99.3 ms` |
| **BM25 + LLM Tree Selection** (`use_llm=True`) | **95.1%** | **79.2%** | **67.4%** | `16,429 ms` | `32,186 ms` |

*(LLM tree selection added **+6.2 pp** Doc Recall@5 and **+4.2 pp** Page Hit@5 over BM25-only, while Groq free-tier `429` retry delays under back-to-back burst calls inflated Stage-2 p50 latency from `30.6 ms` to `16.4 s`.)*

### Synthetic Index Scaling (`100` to `50,000` Filings, `5` nodes/filing)

| Filings | FTS5 Nodes | DB Size | Routed p50 / p95 | Global p50 / p95 |
| :---: | :---: | :---: | :---: | :---: |
| 100 | 500 | 0.36 MB | `17.68 ms` / `25.28 ms` | `21.11 ms` / `29.44 ms` |
| 1,000 | 5,000 | 3.16 MB | `38.45 ms` / `67.90 ms` | `49.33 ms` / `71.09 ms` |
| 10,000 | 50,000 | 31.93 MB | `152.77 ms` / `250.05 ms` | `199.91 ms` / `316.53 ms` |
| 50,000 | 250,000 | 156.73 MB | `333.73 ms` / `677.74 ms` | `551.24 ms` / `977.53 ms` |

### Measured Limitations & Open Gaps
- **Answer accuracy (`62.5%`):** Remaining failures come from (a) Groq `429` retries falling back to heuristic selection (`Q13`, `Q22`, `Q24`), (b) misleading/coarse node titles hiding tables (e.g., `NETWEB` Balance Sheet inside `Profit & Loss Summary`; `SOLARINDS` AR `p.56` ratios behind `Risk Management`), (c) single-node concalls (`HFCL` `Q21` ranking Q&A over `p.5`), and (d) multi-company comparisons omitting 1–2 sub-facts across multi-document pairs (`Q14`, `Q16`, `Q17`, `Q18`).
- **Citation precision (`88.6%`):** `11.4%` (`48/420`) of `[SRC-N]` citations were flagged when sentences combined claims across multiple pages or blended MCP API numbers under a document citation tag.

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

Run unit tests (61 tests passing):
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
