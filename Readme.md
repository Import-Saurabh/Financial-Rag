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
| **Long Annual Reports (200+ pages)** | Top-k similarity retrieves noisy or duplicate sections. | **Two-Stage Tree Reasoning:** Stage 1 reasons over hierarchical TOC skeletons (LLM tree selection with deterministic heuristic fallback); Stage 2 drills down into only the selected nodes' pages. |
| **Verified Financial Ratios** | LLMs miscalculate multi-table margins, ROE, or EBITDA across conventions. | **Python Metric Computer (`backend/schema_bridge/metric_computer.py`):** Computes EBITDA, EBIT, ROE, ROCE, margins, Debt/Equity, and FCF Margin deterministically from audited statements. |
| **Zero-Cost Indexing Option** | Requires GPU/CPU embedding passes on every document update. | **Dual Ingestion Engines:** Index PDFs via **PageIndex Cloud API** (`PAGEINDEX_API_KEY`) or locally via **DeepSeek Flash API** / structural TOC extraction (`wiki/summaries/*.md`). |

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

    subgraph QualStream ["Qualitative Stream — Pure PageIndex"]
        Registry --> TreeReasoner["PageIndexTreeReasoner"]
        TreeReasoner --> PageDB[("pageindex.db + wiki/sources/*.json")]
        PageDB --> Drill["Exact Page Range Drilldown"]
    end

    subgraph Synthesis ["Prompt Synthesis, Citations & Streaming"]
        Metrics --> Providers["Multi-Provider LLM Synthesis (Groq / DeepSeek / Gemini / OpenRouter / NVIDIA / Ollama)"]
        Drill --> Providers
        Providers --> Response["Markdown + GFM Tables + Interactive [SRC]/[SQL] Citations"]
    end

    Response --> User
```

### Corpus & Knowledge Layout
Indexed documents live under `backend/data/openkb_wiki/`:
- `backend/data/openkb_wiki/.openkb/pageindex.db` — SQLite store containing hierarchical document tree structures and page-level content.
- `backend/data/openkb_wiki/wiki/sources/*.json` — Structured PageIndex JSON trees and page text (including `SOLARINDS`, `HFCL`, `RADICO`, `HAL`, `APOLLO`, and annual report parts).
- `backend/data/openkb_wiki/wiki/summaries/*.md` — Deterministic Markdown tree outlines used by `EntityRegistry`, the Admin Dashboard, and the side-drawer document viewer.

---

## Key Features

- **Direct PageIndex Ingestion (`backend/rag/openkb_pipeline.py`):**
  - Supports **PageIndex Cloud API** (`pageindex_api`) when `PAGEINDEX_API_KEY` is configured and **DeepSeek Flash API** (`deepseek_api`) for local tree building.
  - Streams live ingestion progress (queued, page count, tree building, indexing) to the Admin Dashboard and syncs with MinIO object storage.
- **Multi-Provider LLM Synthesis (`backend/rag/rag_engine.py`):**
  - Supports **Groq**, **DeepSeek**, **Google Gemini**, **OpenRouter**, **NVIDIA NIM**, and local **Ollama** autodiscovery with token-budgeted prompting and SSE streaming (`/query/stream`).
- **Modern React 19 + Vite UI (`frontend-app/`):**
  - **ChatView:** Real-time streaming responses with GitHub-Flavored Markdown tables (`react-markdown`, `remark-gfm`), provider selector, and clickable `[SRC-n]` / `[SQL-n]` citation drawers.
  - **AdminDashboard:** Pending MinIO document queue, PDF/Markdown upload, **PageIndex API vs DeepSeek API** engine toggle, live job progress bars, corporate calendar sync, and WhatsApp user quota management.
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

- **`v4.0.0` (Latest):** Pure vectorless **PageIndex-based RAG**, direct PageIndex Cloud & DeepSeek ingestion pipeline, Admin UI engine selector, and PageIndex corpus/test suites.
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
