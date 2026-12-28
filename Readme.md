# Financial-Rag — Vectorless PageIndex & Quantitative Equity Research Platform

[![Python 3.10+](https://img.shields.io/badge/python-3.10+-blue.svg)](https://www.python.org/downloads/)
[![FastAPI](https://img.shields.io/badge/FastAPI-0.110+-009688.svg)](https://fastapi.tiangolo.com/)
[![LangGraph](https://img.shields.io/badge/LangGraph-ReAct_Agent-blueviolet.svg)](https://github.com/langchain-ai/langgraph)
[![PageIndex](https://img.shields.io/badge/Retrieval-PageIndex_Vectorless-ff6600.svg)](#why-pageindex-vectorless-rag)
[![MCP](https://img.shields.io/badge/MCP-FastMCP_Enabled-green.svg)](https://modelcontextprotocol.io/)
[![React](https://img.shields.io/badge/Frontend-React_19_+_Vite-61dafb.svg)](https://react.dev/)

An institutional-grade Indian equity research and financial intelligence platform powered by **pure vectorless PageIndex tree reasoning** and **deterministic quantitative SQL**. It pairs audited financial statement metrics (via serverless AWS Lambda + Cloud MySQL APIs) with qualitative disclosures from annual reports, exchange filings, and earnings concall transcripts — with exact `[SRC-n]` / `[SQL-n]` page-level citations and zero vector databases or embedding models.

![Financial-Rag Platform Preview](demo1.png)

---

## Why PageIndex Vectorless RAG?

Traditional Vector RAG splits filings into fixed-size chunks and relies on approximate nearest-neighbor (ANN) embedding similarity. In financial filings, that routinely breaks multi-page tables, loses fiscal-year context, and floods prompts with redundant snippets.

As of **v4.0.0**, Financial-Rag removes all vector embeddings (`SentenceTransformer`, `embeddings.npy`) and Cross-Encoder rerankers in favor of **`PageIndexTreeReasoner`** (`backend/rag/pageindex_tree.py`):

| Challenge in Financial Documents | Vector RAG | Financial-Rag (`PageIndex` + Deterministic SQL) |
| :--- | :--- | :--- |
| **Multi-page Tables & Footnotes** | Arbitrary chunking cuts across rows and severs footnotes. | **Exact Node Page Ranges:** Tree nodes store `start_index..end_index` page boundaries and pull intact page content directly from `pageindex.db` / `wiki/sources/*.json`. |
| **Quantitative Accuracy** | Embeddings blur FY24 actuals vs. FY25 guidance or misread numeric rows. | **Deterministic SQL + MCP Tools:** Financial metrics, margins, and ratios bypass text search and query structured tables via `mcp_server.py` + `metric_computer.py`. |
| **Long Annual Reports (200+ pages)** | Top-k similarity retrieves noisy or duplicate sections. | **3-Stage Tree Reasoning:** Stage 0 routes by `(symbol, filing_type, FY, quarter)`; Stage 1 pre-filters via SQLite FTS5 BM25 (`tree_nodes_fts`); Stage 2 runs conditional LLM tree selection only on pruned annual-report candidates and drills down into exact `start_index..end_index` pages. |
| **Verified Financial Ratios** | LLMs miscalculate multi-table margins, ROE, or EBITDA across conventions. | **Python Metric Computer (`backend/schema_bridge/metric_computer.py`):** Computes EBITDA, EBIT, ROE, ROCE, margins, Debt/Equity, and FCF Margin deterministically from audited statements. |
| **Zero-Cost Indexing & Multi-Provider Choice** | Requires GPU/CPU embedding passes on every document update. | **Flexible Ingestion Engines:** Index PDFs via **DeepSeek** (default), **NVIDIA NIM**, **Groq**, **OpenRouter**, **Gemini**, **Custom OpenAI-Compat**, or **PageIndex Cloud API**, plus `$0` deterministic structural TOC extraction (`build_pageindex_structure`). |

---

## Architecture Overview

```mermaid
flowchart TD
    User(["User Query (Web UI / WhatsApp / MCP Client)"]) --> API["FastAPI Server :5000 / FastMCP Server :8100"]

    subgraph Orchestration ["Agentic & Streaming Orchestration"]
        API --> Mode{"Pipeline Mode"}
        Mode -->|Fast SSE Stream| Fast["FastRAGPipeline (Scatter-Gather)"]
        Mode -->|Tool-Calling Agent| ReAct["LangGraph ReAct Agent (ChatGroq)"]
        Fast & ReAct --> Registry["Multi-Sector NSE/BSE EntityRegistry"]
    end

    subgraph QuantStream ["Quantitative Stream — MCP Tools & SQL API"]
        Registry --> MCP["FastMCP Financial & Ratio Tools (mcp_server.py)"]
        MCP --> Lambda["AWS Lambda REST API"]
        Lambda --> MarketDB[("Cloud MySQL (ai_hedge_fund)")]
        MCP --> Metrics["Derived Ratios (metric_computer.py)"]
    end

    subgraph QualStream ["Qualitative Stream — Partitioned PageIndex + FTS5"]
        Registry --> TreeReasoner["PageIndexTreeReasoner (Stage 0 → 1 → 2)"]
        TreeReasoner --> FTS["SQLite Route Index + tree_nodes_fts (BM25)"]
        FTS --> TreeFiles["wiki/trees/{SYMBOL}/{type}/FY{year}/*.tree.json"]
        TreeFiles --> Drill["Lazy Page Drilldown (wiki/sources/*.json)"]
    end

    subgraph Synthesis ["Prompt Synthesis, Citations & Streaming"]
        Metrics --> Providers["Multi-Provider LLM Synthesis (DeepSeek Primary / Groq / NVIDIA NIM / OpenRouter / Gemini / Custom)"]
        Drill --> Providers
        Providers --> Response["Markdown + GFM Tables + Interactive [SRC]/[SQL] Citations"]
    end

    Response --> User
```

### Corpus & Knowledge Layout
Indexed documents live under `backend/data/openkb_wiki/`:
- `backend/data/openkb_wiki/.openkb/pageindex.db` — SQLite store with indexed `(symbol, filing_type, fiscal_year, quarter)` columns (`idx_docs_route`), `tree_nodes_fts` FTS5 BM25 node index, and document trees.
- `backend/data/openkb_wiki/.openkb/screener_ingested.json` — Persistent URL-hash & `doc_name` tracker for Screener.in scraped filings.
- `backend/data/openkb_wiki/wiki/trees/{SYMBOL}/{annual_reports|concalls}/FY{year}/[Q#/]*.tree.json` — Partitioned folder-of-trees skeletons (excluding heavy page text).
- `backend/data/openkb_wiki/wiki/sources/*.json` — Cold page-level JSON content lazy-loaded only for winning sections.
- `backend/data/openkb_wiki/wiki/summaries/*.md` — Deterministic Markdown tree outlines used by `EntityRegistry`, the Admin Dashboard, and the side-drawer document viewer.

---

## Scalability, Cost Optimization & Big-O Analysis

As a corpus scales from ~10 filings to **5,000+ NSE/BSE companies and 50,000+ filings**, naive monolithic tree retrieval breaks down in two ways:
1. **Linear I/O & Memory Bloat — $O(N \cdot \bar{P})$:** Scanning an unindexed `documents` table and loading every document's `pages` JSON blob into Python memory before filtering degrades latency and RAM linearly with total documents $N$ and average pages $\bar{P}$.
2. **Prompt Truncation & Token Waste:** Dumping all flattened tree nodes into an LLM prompt hits the `14,000`-character truncation cap, silently dropping older filings while wasting ~3,500–4,000 input tokens per query (plus an extra sequential LLM call even for short concalls).

### How We Optimized Retrieval & Ingestion (Big-O Complexity)

Let $N$ = total documents in corpus, $\bar{P}$ = average pages per document, $M$ = nodes per document, $K$ = documents matching a `(symbol, type, period)` partition, $C$ = top candidate nodes ($C \le 28$), and $V$ = FTS5 vocabulary size.

| Pipeline Stage | Legacy Bottleneck | Optimized Design | Complexity & Cost Impact |
| :--- | :--- | :--- | :--- |
| **Partition & Period Routing (Stage 0)** | Full table scan + Python filtering across all rows | Indexed SQLite composite B-tree `idx_docs_route(symbol, filing_type, fiscal_year DESC, quarter)` + default recency budget (`1` AR + `3` Concalls when period omitted) | **$O(\log N + K)$** with recency-capped $K \le 4 = O(1)$ for default queries; **$0$ LLM tokens** |
| **Tree Parsing & Flattening** | `json.loads()` + recursive flatten on every query | In-memory `_TREE_CACHE` keyed by `(db_path, doc_name, file_hash)` | **$O(1)$** amortized on cache hit (vs. $O(K \cdot M)$ per query) |
| **Node Pre-Filtering (Stage 1)** | Sent up to $80$ nodes/doc into a `14k`-char truncated LLM prompt; FTS5 blind on speaker-only concalls | SQLite FTS5 BM25 (`tree_nodes_fts`, schema `user_version = 2`) indexing node titles, breadcrumbs, **and page-span text** with multi-sector + overview `_SYNONYMS` & `is_boilerplate` exclusion | **$O(Q \cdot \log V + C)$** inverted-index lookup ($C \le 28$); **$0$ LLM tokens**; Q&A/slide topics searchable without LLM summaries; multi-company queries allocate balanced per-symbol candidates |
| **LLM Tree Reasoning (Stage 2)** | Unconditional extra call on trivial 1-node docs, or skipped completely on multi-node concalls/PPTs | Runs `_llm_select` with page-opening previews across Annual Reports, Investor PPTs, and multi-node Concalls (`\ge 2` candidates or overview queries), skipping LLM only on unambiguous 1-node concalls; enforces `>= 2` nodes/company in comparisons | **$O(1)$** bounded prompt (~400–800 tokens); sub-second Groq selection (`~0.86s` measured on `M&M` + `TVSMOTOR` comparison) |
| **Page Loading & Drilldown** | Loaded every document's full `pages` JSON into memory (`O(N · P̄)`) + single-company starvation | Lazy-loads `wiki/sources/<doc>.json` **only** for winning docs; ranks multi-page nodes with synonym-expanded BM25 (`_bm25_rank_pages`) and interleaves chunks round-robin across compared companies | **$O(m \cdot p)$** ($\le 3$ pages/node, `top_k` balanced across symbols $\Rightarrow O(1)$ I/O) instead of **$O(N \cdot \bar{P})$** |
| **Ingestion Cost & Speed (`pageindex_pipeline.py`)** | `20`-page sequential `find_toc_pages` scans + unthrottled thinking tokens + `120s` stalls | `toc_check_page_num=3` for concalls, `PAGEINDEX_DISABLE_THINKING=1` (`enable_thinking: False` for NVIDIA NIM / Nemotron), free-tier concurrency cap ($\le 4$), `45s` local timeout, `10s` lock fail-fast + `threading.Timer` watchdog | **~85% fewer** TOC-scan calls on concalls ($20 \to 3$); up to **26× faster** NIM calls (`44.4s` $\to$ `1.67s` measured on `nemotron-3.5-lightning-30b-a3b`) |

---

## Key Features

- **Direct PageIndex Ingestion (`backend/rag/pageindex_pipeline.py`):**
  - Replaces legacy OpenKB CLI compilation with direct `pageindex.PageIndexClient` execution, streaming live progress stages (`0–100%`) and recording the exact `ingest_mode` & `ingest_model` in job logs and `screener_ingested.json`.
  - Supports **DeepSeek** (default primary), **NVIDIA NIM**, **Groq**, **OpenRouter**, **Google Gemini**, **Custom OpenAI-Compatible**, and **PageIndex Cloud API** (`PAGEINDEX_API_KEY`).
- **Screener.in Fallback Scraper & Tracker (`backend/rag/screener_scraper.py`):**
  - When Lambda/MinIO lacks filings for a symbol (`mode=auto`), or via direct symbol/company search in the Admin Panel, scrapes Screener.in (`#documents`) for Annual Reports, Concall Transcripts, and PPTs (skipping `.mp3` audio), downloads validated `%PDF` bytes with BSE/NSE `Referer` headers, and tracks ingested URLs persistently in `.openkb/screener_ingested.json`.
- **Runtime Admin LLM Provider & Key Manager (`backend/config/provider_settings.py`, `backend/rag/rag_engine.py`):**
  - Manage API keys, model slugs, custom OpenAI-compatible Base URLs, and primary-provider ordering (`deepseek` primary by default) live from the **LLM Providers & Keys** tab in `AdminDashboard.jsx` (stored in gitignored `backend/data/provider_settings.json` with masked previews and live `/api/admin/providers/test` validation).
- **Multi-Company Comparison & Multi-Entity Routing (`backend/agent/entity_registry.py`, `backend/rag/fast_pipeline.py`):**
  - Resolves multiple companies in a single query via `resolve_entities()` / `aresolve_entities()` (e.g., `"compare TVS and Mahindra & Mahindra"`, `"compare HAL, BEL and Paras Defence"`) without leaking sibling names (`"Tech Mahindra"` stays `TECHM`), and runs parallel MCP SQL + balanced multi-company PageIndex reasoning with round-robin chunk coverage.
- **Visual PDF Page & Extracted Figure Citations (`backend/server.py`, `frontend-app/src/components/`):**
  - `GET /api/documents/view` serves inline `.openkb/files/default/<doc_id>.pdf` files directly for `#page=N` browser navigation; `GET /api/documents/page-image` renders cached PyMuPDF PNG page snapshots; `GET /api/documents/extracted-image` serves embedded slide/report charts safely; `GET /api/documents/content` returns `total_pages`, clean per-page text, PDF links, and embedded figure URLs.
- **Modern React 19 + Vite UI (`frontend-app/`):**
  - **ChatView & Inline Citations:** Real-time streaming responses with GitHub-Flavored Markdown tables (`react-markdown`, `remark-gfm`), clickable inline document/page pills (`<file>.pdf p.N` supporting both `[SRC-N]` and Unicode `【SRC‑N】`), a document-grouped **Sources** shelf, and hover preview popovers (`Page X of Y`, rendered PDF page thumbnail, verbatim excerpt, `Open page ↗`).
  - **SourceDrawer:** Live `Page X of Y` stepper, **Exact PDF Page View** snapshot with fullscreen zoom lightbox, **Embedded Page Figures** strip, embedded **Full Filing** `<iframe src="...#page=N">` PDF reader, and `Open page ↗` links.
  - **AdminDashboard:** Scrollable (`max-h-[420px]`) catalog tables with inline search, Screener.in Fallback & Document Scraper, PDF/Markdown upload, live job progress bars with exact model badges, corporate calendar sync, WhatsApp quotas, and runtime LLM Provider & Key configuration.
  - **WatchlistModal & Exchange Alerts:** Live NSE/BSE corporate announcements (`backend/alerts/`) and force-refresh watchlist alerts.
- **RBAC Auth & MySQL User Persistence (`backend/db/user_db.py`, `backend/auth.py`):**
  - Dedicated `nifty_rag_users` MySQL database storing user accounts, JWT revocation (`jti`), chat histories, watchlists, and WhatsApp subscriber quotas (with JSON fallback when local MySQL is absent).
- **WhatsApp Equity & Portfolio Bot (`backend/whatsapp/`):**
  - Meta WhatsApp Cloud API webhook (`/webhook/whatsapp`) with portfolio CRUD, live holdings PnL, watchlist alerts, and daily token quota guardrails.

---

## Model Context Protocol (MCP) Server

`backend/mcp_server.py` exposes 28 financial, ratio-computation, entity-resolution, and PageIndex document-search tools via **FastMCP** (`stdio`, `SSE`, and `streamable-http` transports) for Claude Desktop, Cursor, or Antigravity, and powers the internal LangGraph ReAct agent (`backend/agent/`):

- **Entity Resolution & Unified Summary:** `resolve_stock_symbol`, `get_financial_summary` (parallel P&L, Balance Sheet, Cash Flow, Growth CAGRs, and Python-computed EBITDA, EBIT, ROE, ROCE, margins, Debt/Equity, and FCF Margin)
- **Financial Statements (with Indian FY filtering):** `get_profit_loss`, `get_profit_loss_items`, `get_balance_sheet`, `get_balance_sheet_items`, `get_cash_flow`, `get_cash_flow_items`, `get_quarterly_results`, `get_quarterly_items`
- **Market, Ownership & Corporate Actions:** `get_price`, `get_technicals`, `get_live_market_data`, `get_shareholding`, `get_corporate_actions`, `list_stocks`, `get_stock`
- **Macro & Growth:** `get_growth_metrics`, `get_eps_trend`, `get_rbi_rates`, `get_market_indices`, `get_forex_commodities`, `get_macro_indicators`
- **Documents (RAG & Catalog) & Telemetry:** `search_company_documents` (PageIndex tree-reasoning search over Annual Reports & Concalls), `get_documents`, `get_health`, `get_etl_logs`, `get_quality_logs`

```bash
# stdio transport (default for IDE / desktop clients)
python backend/mcp_server.py

# SSE transport (port 8100)
python backend/mcp_server.py --sse

# Streamable HTTP transport (port 8100)
python backend/mcp_server.py --http
```

---

## Setup & Running Locally

> [!TIP]
> For detailed setup instructions, troubleshooting, RBAC defaults, and cloud deployment steps, see [SETUP_GUIDE.md](SETUP_GUIDE.md) and [deployment/DEPLOYMENT_GUIDE.md](deployment/DEPLOYMENT_GUIDE.md).

### 1. Install Dependencies

```bash
git clone https://github.com/Import-Saurabh/Financial-Rag.git
cd Financial-Rag

python -m venv .venv
.\.venv\Scripts\activate       # Windows
# source .venv/bin/activate    # macOS / Linux

pip install -r Requirements.txt
```

For the React frontend:
```bash
cd frontend-app
npm install
```

### 2. Configure Environment Variables

Copy [`.env.example`](.env.example) to `.env` and fill in your credentials:

```env
# LLM Providers (configure one or more)
GROQ_API_KEY=your_groq_api_key
DEEPSEEK_API_KEY=your_deepseek_api_key
GEMINI_API_KEY=your_gemini_api_key
OPENROUTER_API_KEY=your_openrouter_api_key
NVIDIA_API_KEY=your_nvidia_api_key

# PageIndex Ingestion
# Leave PAGEINDEX_API_KEY empty to run local DeepSeek tree building;
# set PAGEINDEX_API_KEY from dash.pageindex.ai to use PageIndex Cloud API
# PAGEINDEX_API_KEY=your_pageindex_api_key
# PAGEINDEX_MODEL=deepseek/deepseek-flash
# PAGEINDEX_NODE_SUMMARIES=0

# Backend & Quantitative API
FINRAG_PORT=5000
FINRAG_API_BASE=https://zhwbvtkibdyhjy42gubo3qbsxq0pifuv.lambda-url.ap-south-1.on.aws
```

### 3. Start Backend & Frontend

**Terminal 1 — FastAPI Backend (port `5000`):**
```bash
python backend/server.py
```
- API & built frontend: `http://localhost:5000`
- Swagger / OpenAPI docs: `http://localhost:5000/docs`
- Health check: `GET /health` (`mode: "pageindex"`)

**Terminal 2 — React Dev Server (optional during UI development):**
```bash
cd frontend-app
npm run dev
```

### 4. Run Unit Tests

```bash
.\.venv\Scripts\python.exe -m unittest discover -s tests -p "test_*.py" -v
```

---

## Release History

- **`v4.2.0` (Latest):** Visual exact-PDF-page & extracted-figure citations (`/api/documents/page-image`, `/api/documents/extracted-image`, inline `doc.pdf p.N` pills, hover page preview cards, `SourceDrawer` PDF page view & Full Filing iframe), page-span FTS5 indexing + Stage-2 LLM reasoning for concalls/PPTs, and balanced multi-company comparison routing (`resolve_entities`, round-robin node/chunk coverage across compared tickers).
- **`v4.1.0`:** Partitioned `wiki/trees/` hierarchy with SQLite FTS5 BM25 routing (`O(log N)` metadata lookup + `O(1)` lazy page drilldown), multi-sector synonyms, Screener.in fallback scraper & tracker, runtime Admin LLM Provider/Key manager (DeepSeek primary + NVIDIA NIM / Groq / OpenRouter / Gemini / Custom), and concall TOC/thinking cost optimizations.
- **`v4.0.0`:** Pure vectorless **PageIndex-based RAG**, direct PageIndex Cloud & DeepSeek ingestion pipeline, Admin UI engine selector, and PageIndex corpus/test suites.
- **`v3.0.0` (`e5a885f`):** Final **Hybrid RAG** milestone (vector + keyword/fusion retrieval, MySQL user persistence, WhatsApp portfolio, and citation dedup).
- **`v2.0.0`:** Initial OpenKB + PageIndex architecture release.

---

## Documentation

- [SETUP_GUIDE.md](SETUP_GUIDE.md) — End-to-end local setup, environment configuration, and verification.
- [docs/HLD.md](docs/HLD.md) — High-level architecture and system topology.
- [docs/LLD.md](docs/LLD.md) — Low-level design, data contracts, and module details.
- [docs/MYSQL_USER_DB_SCHEMA_DESIGN.md](docs/MYSQL_USER_DB_SCHEMA_DESIGN.md) — `nifty_rag_users` MySQL schema design.
- [docs/SYSTEM_AND_KNOWLEDGE_GRAPH_DEEP_DIVE.md](docs/SYSTEM_AND_KNOWLEDGE_GRAPH_DEEP_DIVE.md) — Deep dive into system and codebase graph structure.
- [deployment/DEPLOYMENT_GUIDE.md](deployment/DEPLOYMENT_GUIDE.md) — Production deployment guide (OCI + Caddy + WhatsApp webhook).
