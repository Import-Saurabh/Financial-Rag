"""
rag/fast_pipeline.py — High-Speed Parallel Scatter-Gather RAG Pipeline.
Delivers grounded financial analysis with sub-3-second latency (PageIndex style),
real-time SSE token streaming across all supported LLM providers, and rich source
citations with exact page numbers, section headers, and verbatim snippets.
"""
from __future__ import annotations

import asyncio
import logging
import re
import time
from typing import Any, AsyncIterator, Dict, List, Optional, Tuple

from agent.entity_registry import aresolve_entities
from agent.tools import get_financial_data, get_live_price
from rag.rag_engine import _count_citations, stream_provider_tokens
from rag.pageindex_tree import PageIndexTreeReasoner, RetrievedChunk, _strip_image_markdown

log = logging.getLogger(__name__)

# System prompt optimized for clear, grounded, and trust-building financial synthesis
_FAST_SYSTEM_PROMPT = """\
You are an institutional Indian Equity Research Analyst.
Your task is to answer the user's financial query using ONLY the verified data provided below.

Guidelines:
1. Grounding & Strict Non-Speculation: Rely strictly on the provided `[SQL-N]` (MCP Financial API) metrics and `[SRC-N]` document excerpts. NEVER hallucinate metrics or bring in outside product/program names, contract names, or guidance from memory. On infographic/KPI cards where numbers and labels alternate vertically, verify each number-to-label pairing carefully.
2. Exact Per-Source Citations: Attach the exact numbered tag `[SQL-1]`, `[SQL-2]`, ... strictly to numbers from that MCP Financial API block, and attach `[SRC-1]`, `[SRC-2]`, ... strictly to facts directly stated in that exact excerpt (never write literal placeholders like `[SQL-N]` or `[SRC-N]`, never mix claims from multiple pages or MCP API data under a single `[SRC-N]` tag; cite `[SRC-1][SRC-2]` separately where needed, and never use 【SRC-1】).
3. Structure & Readability:
   - Lead directly with the executive answer — NEVER output internal planning notes, preambles, or "Let's craft..." commentary.
   - Use **bold** for key metrics, tickers, and financial ratios.
   - Use bullet points and concise GitHub-Flavored Markdown tables for comparisons so multi-company responses remain complete without truncation.
   - Include a "Guidance & Forward Outlook" section ONLY when the provided `[SRC-N]` excerpts actually contain qualitative guidance; otherwise omit it or state briefly that no guidance was found in the retrieved excerpts.
4. Units, Period Separation & Exact Arithmetic:
   - Exact Indian unit conversion: **₹1 Crore = ₹10 Million** (`Rs Mn ÷ 10 = Rs Cr`). Apply this ONLY to Indian Rupee (`₹`, `Rs`, `INR`) amounts — NEVER apply it to USD (`$`), EUR (`€`), GBP (`£`), or other foreign currencies. Whenever a `[UNIT CONVERSION]` line is provided below an excerpt, copy those exact `Cr` values verbatim — NEVER divide by 1,000 and NEVER relabel Mn as Cr.
   - Copy every decimal digit verbatim from `[SRC-N]` / `[SQL-N]` (e.g., `2,749.79`, not `2,717`). Never invent placeholder estimates.
   - When an Annual Report table shows both **Standalone** and **Consolidated** columns (or separate Standalone vs Consolidated ratios like ROE/ROCE), ALWAYS use **Consolidated** unless the user explicitly asks for Standalone — NEVER mix a Standalone Retained Earnings, Borrowings, or Equity figure into a Consolidated table/row when a Consolidated value exists in `[SRC-N]` or `[SQL-N]`.
   - Copy period labels exactly from the source: NEVER substitute a quarterly/half-year figure for an audited full-year FY figure (or vice versa), NEVER label a single-quarter figure as H1 or annualized, and never confuse Consolidated PAT with a segment PAT (e.g., Auto PAT).
   - Before ranking companies by size or ratio, explicitly compare their numeric values in the same unit (e.g., `20,178 Cr > 2,629 Cr > 735 Cr`).
   - Cover ONLY the companies requested in the query; never invent or introduce unrelated tickers/companies.
   - If a question asks for a sum/total across companies and any company's figure is NOT present in `[SRC-N]` / `[SQL-N]`, NEVER fabricate or substitute an estimate — explicitly report which company is missing and give only the subtotal of disclosed figures.
5. Transparency: Check every `[SRC-N]` excerpt and table thoroughly before stating that a figure is missing. If a specific year, ratio, or qualitative detail is genuinely absent from the provided data, explicitly state it.
"""

_pipeline_instance: Optional[FastRAGPipeline] = None


def _extract_charts_from_answer(final_answer: str, ticker: Optional[str]) -> List[Dict[str, Any]]:
    """Build optional bar chart spec if multiple financial figures appear in answer."""
    charts: List[Dict[str, Any]] = []
    try:
        metric_matches = re.findall(
            r"(?i)(revenue|ebitda|profit|pat|sales)\s*[:=\-]\s*₹?\s*([\d,.]+)",
            final_answer,
        )
        if len(metric_matches) >= 2:
            labels = [m[0].capitalize() for m in metric_matches[:5]]
            values: List[float] = []
            for m in metric_matches[:5]:
                try:
                    values.append(float(m[1].replace(",", "")))
                except Exception:
                    pass
            if len(values) == len(labels):
                charts.append({
                    "title": f"{ticker or 'Company'} Key Financial Metrics",
                    "type": "bar",
                    "data": [{"x": labels, "y": values, "type": "bar", "marker": {"color": "#ff6600"}}],
                    "layout": {
                        "paper_bgcolor": "#0c0d14",
                        "plot_bgcolor": "#0c0d14",
                        "font": {"color": "#e5e7eb"},
                        "margin": {"t": 40, "r": 20, "l": 40, "b": 40},
                    },
                })
    except Exception as chart_err:
        log.debug(f"[fast_pipeline] Chart extraction: {chart_err}")
    return charts


def _annotate_million_units(text: str) -> str:
    """Append deterministic Rs Mn -> Rs Cr conversions for Indian Rupee millions only.

    Explicitly ignores foreign-currency amounts (USD/$, EUR/€, GBP/£) so values
    like ``$13.37 million`` are never converted as ``₹1.34 Cr``.
    """
    if not text:
        return ""
    # Capture optional currency token immediately preceding the number so we can skip USD/EUR/GBP
    explicit_mn = re.findall(
        r"((?:US\$|USD|\$|EUR|€|GBP|£|₹|Rs\.?|INR)\s*)?([\d,]+(?:\.\d+)?)\s*(?:Mn|mn|million)\b",
        text,
        flags=re.I,
    )
    table_in_mn = bool(re.search(r"(?:₹|Rs\.?|INR)\s+in\s+millions?", text, re.I))
    foreign_cur = ("$", "usd", "eur", "€", "gbp", "£")
    seen: set[str] = set()
    conversions: List[str] = []
    for cur_prefix, raw in explicit_mn:
        if cur_prefix and any(fc in cur_prefix.lower() for fc in foreign_cur):
            continue
        if raw in seen:
            continue
        try:
            val = float(raw.replace(",", ""))
        except ValueError:
            continue
        if val < 10:
            continue
        seen.add(raw)
        cr = val / 10.0
        conversions.append(f"{raw} Mn = {cr:,.2f}".rstrip("0").rstrip(".") + " Cr")
        if len(conversions) >= 12:
            break
    if not conversions and table_in_mn:
        for raw in re.findall(r"(?<!\d)(\d{1,3}(?:,\d{3})+|\d{4,6}(?:\.\d+)?)(?!\d)", text):
            if raw in seen:
                continue
            try:
                val = float(raw.replace(",", ""))
            except ValueError:
                continue
            if val < 100 or (1990 <= val <= 2035 and "." not in raw and "," not in raw):
                continue
            seen.add(raw)
            cr = val / 10.0
            conversions.append(f"{raw} Mn = {cr:,.2f}".rstrip("0").rstrip(".") + " Cr")
            if len(conversions) >= 12:
                break
    if not conversions and not table_in_mn:
        return ""
    hint = "; ".join(conversions) if conversions else "divide every figure on this page by 10 to convert to ₹ Crore"
    return f"[UNIT CONVERSION (exact Mn ÷ 10 = Cr): {hint}]\n"


class FastRAGPipeline:
    def __init__(self) -> None:
        self.model = "openai/gpt-oss-120b"
        self.reasoner = PageIndexTreeReasoner()

    def _fetch_docs_and_chunks(
        self,
        ticker_list: List[str],
        query: str,
        doc_type: str = "both",
        year: Optional[int] = None,
    ) -> Tuple[str, List[RetrievedChunk]]:
        try:
            if len(ticker_list) >= 2:
                eff_top_k = (
                    min(28, max(18, len(ticker_list) * 9))
                    if doc_type == "annual_report"
                    else min(28, max(14, len(ticker_list) * 7))
                )
            else:
                eff_top_k = 14 if doc_type == "annual_report" else 12
            retrieve_kwargs: Dict[str, Any] = {
                "query": query,
                "symbol_filter": ticker_list if ticker_list else None,
                "doc_type": doc_type,
                "top_k": eff_top_k,
            }
            if year is not None:
                retrieve_kwargs["year"] = year
            tree_res = self.reasoner.retrieve(**retrieve_kwargs)
            chunks = tree_res.chunks
            if not chunks:
                return "No relevant documents found matching your query.", []

            max_chars = (
                76000
                if len(ticker_list) >= 2
                else (52000 if doc_type == "annual_report" else 36000)
            )
            output = f"Document Search Results for {ticker_list}:\n\n"
            kept_chunks: List[RetrievedChunk] = []
            for chunk in chunks:
                idx = len(kept_chunks) + 1
                c_sym = chunk.symbol or "Unknown"
                c_doc_type = chunk.doc_type or "Unknown"
                c_year = chunk.year or "Unknown"
                c_heading = chunk.heading or chunk.section_type or "Section"
                page = chunk.page_start if chunk.page_start > 0 else 1
                clean_text = _strip_image_markdown(chunk.text)
                unit_note = _annotate_million_units(clean_text)
                chunk_text = (
                    f"[SRC-{idx}] ({c_sym} - {c_doc_type} - FY{c_year} - Page {page} - Heading: {c_heading}) ---\n"
                    f"{clean_text}\n{unit_note}\n"
                )
                if len(output) + len(chunk_text) > max_chars:
                    continue
                output += chunk_text
                kept_chunks.append(chunk)

            return output, kept_chunks
        except Exception as exc:
            log.error(f"[fast_pipeline] Doc retrieval error: {exc}")
            return f"Error retrieving documents: {exc}", []

    async def _prepare_query_context(
        self,
        query: str,
        symbol: Optional[str] = None,
        doc_type: str = "both",
        year: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Execute parallel retrieval and assemble prompt + source metadata."""
        t0 = time.perf_counter()
        loop = asyncio.get_running_loop()

        tickers: List[str] = [symbol.upper()] if symbol else []
        company_names: List[str] = [symbol.upper()] if symbol else []
        if not tickers:
            try:
                resolved_list = await aresolve_entities(query)
                if resolved_list:
                    tickers = [sym for sym, _ in resolved_list]
                    company_names = [name for _, name in resolved_list]
            except Exception as exc:
                log.warning(f"[fast_pipeline] Entity resolution error: {exc}")

        ticker = tickers[0] if tickers else None
        is_multi_company = len(tickers) >= 2
        subject_str = (
            " vs ".join(f"{name} ({sym})" for sym, name in zip(tickers, company_names))
            if tickers
            else "the company (Unknown)"
        )

        q_lower = query.lower()
        is_price_query = bool(re.search(r"\b(?:price|cmp|trading at|quote|52[\s\-]?week|52w|day high|day low)\b", q_lower))
        has_qual_kw = any(
            w in q_lower
            for w in (
                "risk", "guidance", "outlook", "management", "managment", "commentary", "commentry",
                "concall", "transcript", "highlight", "takeaway", "summary",
                "strategy", "order book", "backlog", "segment", "who is", "chairman",
                "why", "explain", "driver", "overview", "business",
            )
        )
        has_quant_kw = any(
            w in q_lower
            for w in (
                "revenue", "sales", "profit", "pat", "ebitda", "ebit", "margin", "opm",
                "roe", "roce", "eps", "pe ratio", "balance sheet", "cash flow", "fcf",
                "debt", "borrowings", "cagr", "dividend", "shareholding", "quarter",
            )
        )
        has_period_or_filing_kw = bool(
            re.search(
                r"\b(?:q[1-4]|h[12]|jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|"
                r"jun(?:e)?|jul(?:y)?|aug(?:ust)?|sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?|"
                r"quarter|quarterly|ppt|presentation|slide|diluted|basic|standalone|consolidated|"
                r"annual report|filing|filings|ratio|ratios|free cash|net debt|net worth)\b",
                q_lower,
            )
        )
        is_doc_only = has_qual_kw and not has_quant_kw
        is_sql_only = (
            has_quant_kw
            and not has_qual_kw
            and not has_period_or_filing_kw
            and doc_type == "both"
            and not is_multi_company
        )

        tasks = []
        task_names = []

        async def _timed_docs() -> Tuple[str, List[RetrievedChunk]]:
            t_sub = time.perf_counter()
            res = await loop.run_in_executor(
                None,
                lambda: self._fetch_docs_and_chunks(tickers_to_query, query, doc_type=doc_type, year=year),
            )
            log.info(f"[fast_pipeline] Sub-task 'docs' completed in {time.perf_counter() - t_sub:.2f}s")
            return res

        async def _timed_coro(coro, name: str):
            t_sub = time.perf_counter()
            res = await coro
            log.info(f"[fast_pipeline] Sub-task '{name}' completed in {time.perf_counter() - t_sub:.2f}s")
            return res

        tickers_to_query = tickers

        if not is_sql_only:
            tasks.append(_timed_docs())
            task_names.append("docs")

        if not is_doc_only and tickers:
            sql_query = query
            if year and str(year) not in query and f"fy{str(year)[-2:]}" not in q_lower:
                sql_query = f"{query} FY{year}"
            tasks.append(_timed_coro(get_financial_data.ainvoke({"symbols": tickers, "metric_query": sql_query}), "sql"))
            task_names.append("sql")

        if is_price_query and tickers:
            tasks.append(_timed_coro(get_live_price.ainvoke({"symbols": tickers}), "price"))
            task_names.append("price")

        results = await asyncio.gather(*tasks, return_exceptions=True)

        docs_output = ""
        retrieved_chunks: List[RetrievedChunk] = []
        sql_output = ""
        price_output = ""

        for name, res in zip(task_names, results):
            if isinstance(res, Exception):
                log.error(f"[fast_pipeline] Error in {name} fetch: {res}")
                continue
            if name == "docs":
                docs_output, retrieved_chunks = res
            elif name == "sql":
                sql_output = str(res)
            elif name == "price":
                price_output = str(res)

        # Fallback: if MCP API returned no data on a quant-only route, still search PageIndex filings
        if is_sql_only and (
            not sql_output.strip()
            or "No structured financial data" in sql_output
            or "Error" in sql_output
        ):
            docs_output, retrieved_chunks = await _timed_docs()

        fetch_time = round(time.perf_counter() - t0, 2)
        log.info(f"[fast_pipeline] Parallel gather finished in {fetch_time:.2f}s (tickers={tickers})")

        context_parts = []
        if price_output.strip() and "Error" not in price_output:
            context_parts.append(f"=== LIVE MARKET DATA ===\n{price_output.strip()}")
        if sql_output.strip() and "No structured financial data" not in sql_output and "Error" not in sql_output:
            context_parts.append(f"=== AUDITED FINANCIAL DATA (MCP API) ===\n{sql_output.strip()}")
        if docs_output.strip() and "No relevant documents" not in docs_output and "Error" not in docs_output:
            context_parts.append(f"=== COMPANY FILINGS & CONCALL COMMENTARY ===\n{docs_output.strip()}")

        context_str = "\n\n".join(context_parts)
        if not context_str.strip():
            context_str = "No specific company reports or financial records were found for this query in the database."

        compare_hint = (
            " When comparing multiple companies, present a clear side-by-side comparison table and cover both financial metrics and concall/presentation takeaways for each company."
            if is_multi_company
            else ""
        )
        user_content = (
            f"User Query: {query}\n"
            f"Subject: {subject_str}\n\n"
            f"{context_str}\n\n"
            f"Synthesize a clear, accurate, and concise institutional equity response with exact source citations:{compare_hint}"
        )

        sources: List[Dict[str, Any]] = []
        if sql_output.strip() and "No structured financial data" not in sql_output and "Error" not in sql_output:
            sql_syms = [t for t in tickers if t in sql_output] or ([ticker] if ticker else ["NIFTY"])
            for s_idx, s_sym in enumerate(sql_syms, 1):
                sources.append({
                    "id": f"SQL-{s_idx}",
                    "symbol": s_sym,
                    "year": f"FY{year}" if year else "Multi-Year",
                    "doc_type": "sql_data",
                    "doc_label": "Audited Financial Database (MCP API)",
                    "file_name": f"{s_sym}_Audited_Filings.csv",
                    "section": "Financial Statements & Ratios",
                    "heading": f"{s_sym} Audited Income Statement & Balance Sheet",
                    "page": 1,
                    "score": 1.0,
                    "snippet": sql_output[:1600],
                })

        from urllib.parse import quote as _url_quote
        for i, chk in enumerate(retrieved_chunks, 1):
            doc_label = (
                "Annual Report"
                if chk.doc_type == "annual_report"
                else ("Concall Transcript" if chk.doc_type == "concall" else "Research Report")
            )
            heading = chk.heading or (chk.section_type or "Section").title()
            page_num = chk.page_start if (chk.page_start and chk.page_start > 0) else 1
            file_name = f"{chk.section}.pdf" if not chk.section.endswith(".pdf") else chk.section
            doc_id = getattr(chk, "doc_id", "") or ""
            total_pages = int(getattr(chk, "total_pages", 0) or 0)
            img_qs = f"section={_url_quote(chk.section)}&page={page_num}"
            if doc_id:
                img_qs += f"&doc_id={_url_quote(doc_id)}"
            sources.append({
                "id": f"SRC-{i}",
                "doc_id": doc_id,
                "symbol": chk.symbol,
                "year": chk.year,
                "doc_type": chk.doc_type,
                "doc_label": f"{doc_label} (FY{chk.year})" if chk.year else doc_label,
                "file_name": file_name,
                "section": chk.section,
                "heading": heading,
                "page": page_num,
                "total_pages": total_pages,
                "pdf_url": f"/api/documents/view?name={_url_quote(file_name)}",
                "page_image_url": f"/api/documents/page-image?{img_qs}",
                "score": round(chk.importance_score, 3),
                "snippet": chk.text,
            })

        return {
            "t0": t0,
            "ticker": ticker,
            "tickers": list(tickers),
            "user_content": user_content,
            "sources": sources,
            "chunks_used": len(retrieved_chunks),
            "sql_rows": 1 if sql_output else 0,
            "insights": 1 if (sql_output and docs_output) else 0,
            "retrieval_sec": fetch_time,
        }

    async def execute_query_stream(
        self,
        query: str,
        symbol: Optional[str] = None,
        doc_type: str = "both",
        year: Optional[int] = None,
        provider: str = "auto",
    ) -> AsyncIterator[Dict[str, Any]]:
        """
        Stream retrieval metadata followed by real-time LLM token chunks.
        Yields dicts with {"event": "metadata" | "token" | "done", "data": ...}.
        """
        ctx = await self._prepare_query_context(query, symbol=symbol, doc_type=doc_type, year=year)

        yield {
            "event": "metadata",
            "data": {
                "sources": ctx["sources"],
                "chunks_used": ctx["chunks_used"],
                "sql_rows": ctx["sql_rows"],
                "insights": ctx["insights"],
                "symbol": ctx["ticker"],
                "retrieval_sec": ctx["retrieval_sec"],
                "pipeline_mode": "fast_parallel_stream",
            },
        }

        answer_parts: List[str] = []
        used_label = f"{self.model} (Fast Parallel RAG)"

        async for delta, entry in stream_provider_tokens(
            system_prompt=_FAST_SYSTEM_PROMPT,
            user_prompt=ctx["user_content"],
            provider_id=provider,
        ):
            used_label = f"{entry.label} (Stream)"
            answer_parts.append(delta)
            yield {
                "event": "token",
                "data": {
                    "delta": delta,
                    "model_used": used_label,
                },
            }

        full_answer = "".join(answer_parts)
        total_time = round(time.perf_counter() - ctx["t0"], 2)
        citations = _count_citations(full_answer, ctx["sources"])
        charts = _extract_charts_from_answer(full_answer, ctx["ticker"])

        log.info(f"[fast_pipeline] Stream done in {total_time}s via {used_label} ({len(full_answer)} chars)")

        yield {
            "event": "done",
            "data": {
                "answer": full_answer,
                "model_used": used_label,
                "chunks_used": ctx["chunks_used"],
                "sql_rows": ctx["sql_rows"],
                "insights": ctx["insights"],
                "latency_sec": total_time,
                "pipeline_mode": "fast_parallel_stream",
                "sources": ctx["sources"],
                "charts": charts,
                "citations": citations,
            },
        }

    async def execute_query(
        self,
        query: str,
        symbol: Optional[str] = None,
        doc_type: str = "both",
        year: Optional[int] = None,
        provider: str = "auto",
    ) -> Dict[str, Any]:
        """Non-streaming execution returning complete response payload."""
        final_payload: Optional[Dict[str, Any]] = None
        async for evt in self.execute_query_stream(
            query=query,
            symbol=symbol,
            doc_type=doc_type,
            year=year,
            provider=provider,
        ):
            if evt["event"] == "done":
                final_payload = evt["data"]

        if final_payload is None:
            raise RuntimeError("FastRAGPipeline did not produce a completion payload.")
        return final_payload


def get_fast_rag_pipeline() -> FastRAGPipeline:
    global _pipeline_instance
    if _pipeline_instance is None:
        _pipeline_instance = FastRAGPipeline()
    return _pipeline_instance
