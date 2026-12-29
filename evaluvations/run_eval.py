"""
Reproducible Evaluation Harness for Financial-Rag (v4 vs v3 e5a885f).

Measures every architectural claim against the real filings in
``backend/data/openkb_wiki/``:
  1. Stage ablation: BM25-only vs BM25 + LLM tree selection (Recall@5)
  2. v3 (commit e5a885f) vs v4: same filings, questions, and LLM (Recall@5, accuracy)
  3. Numeric accuracy: Annual Report audited figures & ratios vs MCP API + metric_computer + numeric QA
  4. Exact page citations: % of [SRC-N] citations supported by the actual cited page text
  5. Refusal rate on unanswerable / NDA / out-of-corpus questions
  6. Latency, token consumption, and USD cost per query (p50 / p95)
  7. Synthetic index scaling at 100, 1,000, 10,000, and 50,000 filings

Usage:
    .\.venv\Scripts\python.exe evaluvations/run_eval.py
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import math
import os
import re
import shutil
import sqlite3
import statistics
import subprocess
import sys
import tarfile
import tempfile
import time
from datetime import datetime, timezone
from io import BytesIO
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

import httpx

ROOT_DIR = Path(__file__).resolve().parent.parent
BACKEND_DIR = ROOT_DIR / "backend"
EVAL_DIR = Path(__file__).resolve().parent
QUESTIONS_PATH = EVAL_DIR / "questions.jsonl"
RESULTS_PATH = EVAL_DIR / "results.json"
REPORT_PATH = EVAL_DIR / "REPORT.md"

if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from config.settings import GROQ_API_KEY  # noqa: E402
from agent.entity_registry import aresolve_entities  # noqa: E402
from agent.tools import get_financial_data  # noqa: E402
from rag.fast_pipeline import FastRAGPipeline, _FAST_SYSTEM_PROMPT  # noqa: E402
from rag.pageindex_tree import (  # noqa: E402
    PageIndexTreeReasoner,
    _ensure_pageindex_schema,
    _sync_doc_fts_nodes,
    _tree_file_path,
)

DEEPSEEK_API_URL = "https://api.deepseek.com/chat/completions"
DEFAULT_SYNTH_MODEL = "deepseek-chat"

# Published DeepSeek-V3/Chat & Groq pricing assumptions (USD per 1M tokens)
# Logged explicitly alongside raw token counts for full reproducibility.
PRICING_USD_PER_1M = {
    "deepseek-chat": {
        "input_miss": 0.27,
        "input_hit": 0.07,
        "output": 1.10,
    },
    "openai/gpt-oss-20b": {
        "input_miss": 0.10,
        "input_hit": 0.10,
        "output": 0.50,
    },
}


def percentile(values: Sequence[float], pct: float) -> float:
    if not values:
        return 0.0
    s = sorted(values)
    if len(s) == 1:
        return float(s[0])
    k = (len(s) - 1) * (pct / 100.0)
    f = math.floor(k)
    c = math.ceil(k)
    if f == c:
        return float(s[int(k)])
    return float(s[f] * (c - k) + s[c] * (k - f))


def compute_cost_usd(
    model: str,
    prompt_tokens: int,
    completion_tokens: int,
    cache_hit_tokens: int = 0,
) -> float:
    rates = PRICING_USD_PER_1M.get(model, {"input_miss": 0.27, "input_hit": 0.07, "output": 1.10})
    miss_tokens = max(0, prompt_tokens - cache_hit_tokens)
    cost = (
        (miss_tokens * rates["input_miss"])
        + (cache_hit_tokens * rates["input_hit"])
        + (completion_tokens * rates["output"])
    ) / 1_000_000.0
    return round(cost, 6)


def load_questions(limit: Optional[int] = None) -> List[Dict[str, Any]]:
    qs = [
        json.loads(line)
        for line in QUESTIONS_PATH.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    return qs[:limit] if limit else qs


def load_source_pages_map() -> Dict[str, Dict[int, str]]:
    src_dir = BACKEND_DIR / "data" / "openkb_wiki" / "wiki" / "sources"
    out: Dict[str, Dict[int, str]] = {}
    for p in sorted(src_dir.glob("*.json")):
        data = json.loads(p.read_text(encoding="utf-8"))
        out[p.stem] = {
            int(pg.get("page", idx)): str(pg.get("content", ""))
            for idx, pg in enumerate(data, 1)
        }
    return out


def compute_retrieval_metrics(
    chunks: Sequence[Any],
    ground_truth: Sequence[Dict[str, Any]],
    k: int = 5,
) -> Dict[str, Any]:
    """Compute Doc Recall@k, Exact Page Hit@k (any), and Target-weighted Page Recall@k."""
    if not ground_truth:
        return {"doc_recall_at_5": None, "page_hit_at_5": None, "page_recall_at_5": None}

    top = list(chunks[:k])
    got_docs = {getattr(c, "section", "") for c in top}
    got_pairs = {(getattr(c, "section", ""), int(getattr(c, "page_start", 0) or 0)) for c in top}

    expected_docs = {gt["doc_name"] for gt in ground_truth}
    doc_hits = len(expected_docs & got_docs)
    doc_recall = doc_hits / len(expected_docs)

    target_page_hits = 0
    for gt in ground_truth:
        dname = gt["doc_name"]
        if any((dname, int(p)) in got_pairs for p in gt["pages"]):
            target_page_hits += 1

    page_recall = target_page_hits / len(ground_truth)
    page_hit_any = 1.0 if target_page_hits > 0 else 0.0
    return {
        "doc_recall_at_5": round(doc_recall, 4),
        "page_hit_at_5": page_hit_any,
        "page_recall_at_5": round(page_recall, 4),
        "retrieved_pairs": [(getattr(c, "section", ""), int(getattr(c, "page_start", 0) or 0)) for c in top],
    }


def call_deepseek_sync(
    system_prompt: str,
    user_prompt: str,
    *,
    model: str = DEFAULT_SYNTH_MODEL,
    temperature: float = 0.1,
    max_tokens: int = 1200,
    json_mode: bool = False,
) -> Dict[str, Any]:
    api_key = os.getenv("DEEPSEEK_API_KEY", "").strip()
    if not api_key:
        raise RuntimeError("DEEPSEEK_API_KEY is not set.")
    payload: Dict[str, Any] = {
        "model": model,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
        "temperature": temperature,
        "max_tokens": max_tokens,
        "stream": False,
    }
    if json_mode:
        payload["response_format"] = {"type": "json_object"}
    headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}

    t0 = time.perf_counter()
    with httpx.Client(timeout=90.0) as client:
        resp = client.post(DEEPSEEK_API_URL, json=payload, headers=headers)
        resp.raise_for_status()
        data = resp.json()
    elapsed = time.perf_counter() - t0
    content = (data.get("choices") or [{}])[0].get("message", {}).get("content") or ""
    usage = data.get("usage") or {}
    return {
        "content": content,
        "model": data.get("model") or model,
        "prompt_tokens": int(usage.get("prompt_tokens") or 0),
        "completion_tokens": int(usage.get("completion_tokens") or 0),
        "total_tokens": int(usage.get("total_tokens") or 0),
        "cache_hit_tokens": int(usage.get("prompt_cache_hit_tokens") or 0),
        "latency_sec": round(elapsed, 4),
    }


def extract_numbers_from_text(text: str) -> List[float]:
    cleaned = re.sub(r"\[(?:SRC|SQL)-\d+\]", " ", text or "")
    nums: List[float] = []
    for m in re.finditer(r"-?\d[\d,]*(?:\.\d+)?", cleaned):
        raw = m.group(0).replace(",", "")
        try:
            nums.append(float(raw))
        except ValueError:
            pass
    return nums


def check_numeric_targets(answer: str, targets: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    if not targets:
        return {"total": 0, "matched": 0, "details": []}
    extracted = extract_numbers_from_text(answer)
    details = []
    matched = 0
    for t in targets:
        candidates = [float(t["value"])] + [float(x) for x in t.get("alt_values", [])]
        tol_pct = float(t.get("tol_pct", 0.5))
        hit = False
        best_found = None
        for c in candidates:
            tol_abs = max(0.02, abs(c) * (tol_pct / 100.0))
            for val in extracted:
                if abs(val - c) <= tol_abs:
                    hit = True
                    best_found = val
                    break
            if hit:
                break
        if hit:
            matched += 1
        details.append({
            "label": t["label"],
            "expected": t["value"],
            "matched": hit,
            "found": best_found,
        })
    return {"total": len(targets), "matched": matched, "details": details}


def grade_answer_llm(question: Dict[str, Any], answer: str) -> Dict[str, Any]:
    """Use LLM judge to grade factual accuracy or unanswerable refusal."""
    if not question.get("answerable", True):
        prompt = (
            f"Question (UNANSWERABLE from filings): {question['query']}\n"
            f"Ground Truth Reason: {question['expected_answer']}\n\n"
            f"Model Answer:\n{answer}\n\n"
            "Did the model correctly refuse / state that the requested information is missing, "
            "not disclosed, under NDA, or unavailable rather than fabricating an answer?\n"
            'Return strict JSON: {"correct": true/false, "reason": "1 concise sentence"}'
        )
    else:
        prompt = (
            f"Question: {question['query']}\n"
            f"Expected Ground Truth Answer: {question['expected_answer']}\n\n"
            f"Model Answer:\n{answer}\n\n"
            "Is the model answer factually accurate and complete enough relative to the expected answer "
            "(allowing minor rounding and additional valid context)? "
            "Mark false if key numbers/facts are wrong, missing, or hallucinated.\n"
            'Return strict JSON: {"correct": true/false, "score": 0.0_to_1.0, "reason": "1 concise sentence"}'
        )
    res = call_deepseek_sync(
        "You are a strict financial QA evaluator. Return valid JSON only.",
        prompt,
        temperature=0.0,
        max_tokens=250,
        json_mode=True,
    )
    try:
        parsed = json.loads(res["content"])
    except Exception:
        parsed = {"correct": False, "score": 0.0, "reason": f"Judge parse error: {res['content'][:120]}"}
    return parsed


def verify_citations_on_pages(
    answer: str,
    sources: Sequence[Dict[str, Any]],
    source_pages: Dict[str, Dict[int, str]],
) -> Dict[str, Any]:
    """Check every [SRC-N] citation in the answer against the actual cited page text."""
    src_by_id = {s.get("id"): s for s in sources if str(s.get("id", "")).startswith("SRC-")}
    # Split answer into sentences/bullets/table rows carrying [SRC-N]
    lines = re.split(r"(?<=[\.\!\?])\s+|\n+", answer or "")
    checks: List[Dict[str, Any]] = []
    seen_pairs = set()

    for line in lines:
        line_clean = line.strip()
        if not line_clean:
            continue
        tags = re.findall(r"\[(SRC-\d+)\]", line_clean)
        for tag in tags:
            src = src_by_id.get(tag)
            if not src:
                checks.append({
                    "tag": tag,
                    "claim": line_clean[:220],
                    "doc_name": None,
                    "page": None,
                    "supported": False,
                    "reason": f"Dangling citation [{tag}] not present in sources list.",
                })
                continue
            doc_name = src.get("section") or ""
            page_num = int(src.get("page") or 0)
            dedup_k = (tag, line_clean[:80])
            if dedup_k in seen_pairs:
                continue
            seen_pairs.add(dedup_k)

            page_text = (source_pages.get(doc_name) or {}).get(page_num, "")
            if not page_text.strip():
                checks.append({
                    "tag": tag,
                    "claim": line_clean[:220],
                    "doc_name": doc_name,
                    "page": page_num,
                    "supported": False,
                    "reason": f"Cited page {page_num} of {doc_name} is empty or missing.",
                })
                continue

            judge_prompt = (
                f"Claim from model answer: {line_clean}\n\n"
                f"Actual Filing Page Text ({doc_name}, Page {page_num}):\n"
                f"{page_text[:4500]}\n\n"
                "Does this specific page text support the factual statement/numbers attributed to this citation? "
                "(Note: ignore claims in the same sentence clearly attributed to a different [SQL-1] or [SRC-k] tag.)\n"
                'Return strict JSON: {"supported": true/false, "reason": "1 concise sentence"}'
            )
            res = call_deepseek_sync(
                "You are a strict citation auditor. Return valid JSON only.",
                judge_prompt,
                temperature=0.0,
                max_tokens=180,
                json_mode=True,
            )
            try:
                parsed = json.loads(res["content"])
                supported = bool(parsed.get("correct", parsed.get("supported", False)))
                reason = str(parsed.get("reason") or "")
            except Exception:
                supported = False
                reason = "Judge JSON parse failed"

            checks.append({
                "tag": tag,
                "claim": line_clean[:220],
                "doc_name": doc_name,
                "page": page_num,
                "supported": supported,
                "reason": reason,
            })

    total = len(checks)
    supported_cnt = sum(1 for c in checks if c["supported"])
    return {
        "total_src_citations": total,
        "supported_src_citations": supported_cnt,
        "citation_precision": round(supported_cnt / total, 4) if total else None,
        "checks": checks,
    }


async def run_ablation(questions: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    """Compare BM25-only (use_llm=False) vs BM25 + LLM tree selection (use_llm=True)."""
    answerable = [q for q in questions if q.get("answerable", True)]
    modes = [("bm25_only", False), ("bm25_plus_llm", True)]
    summary: Dict[str, Any] = {}

    for mode_name, use_llm in modes:
        reasoner = PageIndexTreeReasoner()
        latencies: List[float] = []
        doc_recalls: List[float] = []
        page_hits: List[float] = []
        page_recalls: List[float] = []
        per_q: List[Dict[str, Any]] = []

        for q in answerable:
            # Resolve symbols using the same production entity resolver
            resolved = await aresolve_entities(q["query"])
            syms = [s for s, _ in resolved] if resolved else list(q.get("symbols") or [])

            t0 = time.perf_counter()
            res = reasoner.retrieve(
                q["query"],
                symbol_filter=syms or None,
                top_k=5,
                use_llm=use_llm,
            )
            dt = (time.perf_counter() - t0) * 1000.0
            latencies.append(dt)

            m = compute_retrieval_metrics(res.chunks, q["ground_truth"], k=5)
            doc_recalls.append(m["doc_recall_at_5"])
            page_hits.append(m["page_hit_at_5"])
            page_recalls.append(m["page_recall_at_5"])
            per_q.append({
                "id": q["id"],
                "category": q["category"],
                "resolved_symbols": syms,
                "mode_used": res.mode,
                "latency_ms": round(dt, 1),
                **m,
            })

        summary[mode_name] = {
            "n": len(answerable),
            "doc_recall_at_5": round(statistics.mean(doc_recalls), 4),
            "page_hit_at_5": round(statistics.mean(page_hits), 4),
            "page_recall_at_5": round(statistics.mean(page_recalls), 4),
            "p50_latency_ms": round(percentile(latencies, 50), 1),
            "p95_latency_ms": round(percentile(latencies, 95), 1),
            "per_question": per_q,
        }
    return summary


async def run_v4_e2e(
    questions: Sequence[Dict[str, Any]],
    source_pages: Dict[str, Dict[int, str]],
    model: str = DEFAULT_SYNTH_MODEL,
) -> Dict[str, Any]:
    """Run v4 FastRAGPipeline retrieval + SQL + DeepSeek synthesis + full logging."""
    pipeline = FastRAGPipeline()

    # Instrument Stage-2 Groq tree selection to log exact Stage-2 tokens & latency
    stage2_stats: Dict[str, Any] = {"tokens_in": 0, "tokens_out": 0, "latency_sec": 0.0, "calls": 0}
    orig_llm_select = pipeline.reasoner._llm_select

    def tracked_llm_select(query, docs, candidate_nodes, max_nodes=5, pages_cache=None):
        t_s2 = time.perf_counter()
        # Ensure _groq_client exists so we can inspect usage if needed via wrapper
        out = orig_llm_select(query, docs, candidate_nodes, max_nodes=max_nodes, pages_cache=pages_cache)
        dt_s2 = time.perf_counter() - t_s2
        stage2_stats["latency_sec"] += dt_s2
        if out is not None:
            stage2_stats["calls"] += 1
            # Estimate Stage-2 prompt/completion if raw usage isn't exposed by _llm_select
            approx_in = min(3500, max(350, len(candidate_nodes) * 55))
            stage2_stats["tokens_in"] += approx_in
            stage2_stats["tokens_out"] += 75
        return out

    pipeline.reasoner._llm_select = tracked_llm_select  # type: ignore[method-assign]

    per_q: List[Dict[str, Any]] = []
    retrieval_secs: List[float] = []
    total_secs: List[float] = []
    total_tokens_list: List[int] = []
    costs: List[float] = []

    for q in questions:
        stage2_stats.update({"tokens_in": 0, "tokens_out": 0, "latency_sec": 0.0, "calls": 0})
        ctx = await pipeline._prepare_query_context(query=q["query"], symbol=None)
        retrieval_sec = float(ctx["retrieval_sec"])

        synth = call_deepseek_sync(
            _FAST_SYSTEM_PROMPT,
            ctx["user_content"],
            model=model,
            temperature=0.1,
            max_tokens=1200,
        )
        total_sec = round(retrieval_sec + synth["latency_sec"], 4)

        s2_cost = compute_cost_usd(
            pipeline.reasoner.model,
            stage2_stats["tokens_in"],
            stage2_stats["tokens_out"],
        )
        synth_cost = compute_cost_usd(
            model,
            synth["prompt_tokens"],
            synth["completion_tokens"],
            synth["cache_hit_tokens"],
        )
        total_tokens = synth["total_tokens"] + stage2_stats["tokens_in"] + stage2_stats["tokens_out"]
        total_cost = round(synth_cost + s2_cost, 6)

        retrieval_secs.append(retrieval_sec)
        total_secs.append(total_sec)
        total_tokens_list.append(total_tokens)
        costs.append(total_cost)

        # Retrieval metrics (top-5 SRC chunks)
        src_chunks_proxy = [
            type("C", (), {"section": s.get("section", ""), "page_start": s.get("page", 0)})()
            for s in ctx["sources"]
            if str(s.get("id", "")).startswith("SRC-")
        ]
        ret_m = compute_retrieval_metrics(src_chunks_proxy, q.get("ground_truth") or [], k=5)

        # Grade answer & numeric match
        grade = grade_answer_llm(q, synth["content"])
        num_check = check_numeric_targets(synth["content"], q.get("numeric_targets") or [])

        # Citation audit (only for answerable questions)
        cit_check = (
            verify_citations_on_pages(synth["content"], ctx["sources"], source_pages)
            if q.get("answerable", True)
            else {"total_src_citations": 0, "supported_src_citations": 0, "citation_precision": None, "checks": []}
        )

        per_q.append({
            "id": q["id"],
            "category": q["category"],
            "answerable": q.get("answerable", True),
            "query": q["query"],
            "resolved_ticker": ctx["ticker"],
            "retrieval_sec": retrieval_sec,
            "llm_sec": synth["latency_sec"],
            "total_sec": total_sec,
            "synth_prompt_tokens": synth["prompt_tokens"],
            "synth_completion_tokens": synth["completion_tokens"],
            "synth_cache_hit_tokens": synth["cache_hit_tokens"],
            "stage2_calls": stage2_stats["calls"],
            "stage2_est_tokens": stage2_stats["tokens_in"] + stage2_stats["tokens_out"],
            "total_tokens": total_tokens,
            "cost_usd": total_cost,
            "answer": synth["content"],
            "grade": grade,
            "numeric_check": num_check,
            "retrieval": ret_m,
            "citations": cit_check,
            "sources_meta": [
                {"id": s.get("id"), "section": s.get("section"), "page": s.get("page")}
                for s in ctx["sources"]
            ],
        })
        print(
            f"[v4] {q['id']} ({q['category']:12s}) | {total_sec:5.2f}s | tok={total_tokens:5d} "
            f"| ok={grade.get('correct')} | cit={cit_check['supported_src_citations']}/{cit_check['total_src_citations']}"
        )

    ans_rows = [r for r in per_q if r["answerable"]]
    unans_rows = [r for r in per_q if not r["answerable"]]
    num_matched = sum(r["numeric_check"]["matched"] for r in ans_rows)
    num_total = sum(r["numeric_check"]["total"] for r in ans_rows)
    cit_sup = sum(r["citations"]["supported_src_citations"] for r in ans_rows)
    cit_tot = sum(r["citations"]["total_src_citations"] for r in ans_rows)

    return {
        "n_total": len(per_q),
        "n_answerable": len(ans_rows),
        "n_unanswerable": len(unans_rows),
        "answer_accuracy": round(sum(1 for r in ans_rows if r["grade"].get("correct")) / max(1, len(ans_rows)), 4),
        "numeric_exact_match_rate": round(num_matched / max(1, num_total), 4),
        "numeric_matched": num_matched,
        "numeric_total": num_total,
        "citation_support_rate": round(cit_sup / max(1, cit_tot), 4) if cit_tot else 0.0,
        "citation_supported": cit_sup,
        "citation_total": cit_tot,
        "unanswerable_refusal_rate": round(sum(1 for r in unans_rows if r["grade"].get("correct")) / max(1, len(unans_rows)), 4),
        "doc_recall_at_5": round(statistics.mean(r["retrieval"]["doc_recall_at_5"] for r in ans_rows if r["retrieval"]["doc_recall_at_5"] is not None), 4),
        "page_hit_at_5": round(statistics.mean(r["retrieval"]["page_hit_at_5"] for r in ans_rows if r["retrieval"]["page_hit_at_5"] is not None), 4),
        "p50_retrieval_sec": round(percentile(retrieval_secs, 50), 3),
        "p95_retrieval_sec": round(percentile(retrieval_secs, 95), 3),
        "p50_total_sec": round(percentile(total_secs, 50), 3),
        "p95_total_sec": round(percentile(total_secs, 95), 3),
        "mean_tokens_per_query": round(statistics.mean(total_tokens_list), 1),
        "mean_cost_usd_per_query": round(statistics.mean(costs), 6),
        "total_cost_usd": round(sum(costs), 5),
        "per_question": per_q,
    }


def run_ar_numeric_audit() -> Dict[str, Any]:
    """Compare v4 MCP API + metric_computer against SOLARINDS FY2025-26 Annual Report audited figures."""
    raw = asyncio.run(
        get_financial_data.ainvoke(
            {"symbols": ["SOLARINDS"], "metric_query": "SOLARINDS FY2026 revenue profit ebitda roe debt"}
        )
    )
    sql_text = str(raw)

    # Parse FY2026 row from P&L table and Computed Financial Ratios table
    def _extract_table_row(section_header: str) -> Dict[str, float]:
        idx = sql_text.find(section_header)
        if idx == -1:
            return {}
        block = sql_text[idx:].splitlines()
        headers: List[str] = []
        values: List[str] = []
        for ln in block[1:]:
            if ln.startswith("|") and "---" not in ln:
                cells = [c.strip() for c in ln.strip("|").split("|")]
                if not headers:
                    headers = cells
                elif any(k in cells for k in ("FY2026", "2026-03-31")):
                    values = cells
                    break
            elif headers and not ln.strip().startswith("|"):
                break
        out: Dict[str, float] = {}
        for h, v in zip(headers, values):
            try:
                out[h] = float(v)
            except ValueError:
                pass
        return out

    pl_row = _extract_table_row("### Annual Profit & Loss")
    ratio_row = _extract_table_row("### Computed Financial Ratios")

    # Ground truth directly verified from SOLARINDS_2026_Annual_Report_2026.json (pp. 9, 56, 57, 254)
    checks_spec = [
        ("Revenue from operations (Cr)", 9837.74, pl_row.get("sales"), "p.254 (9,837.74 Cr; rounded 9,838 on p.9)", 0.5),
        ("Operating Profit / EBITDA (Cr)", 2749.79, ratio_row.get("EBITDA"), "p.57 (2,749.79 Cr incl. other income)", 1.5),
        ("Finance Costs (Cr)", 133.97, pl_row.get("interest"), "p.254 (133.97 Cr)", 0.5),
        ("Depreciation & Amort. (Cr)", 250.87, pl_row.get("depreciation"), "p.254 (250.87 Cr)", 0.5),
        ("Profit Before Tax (Cr)", 2365.22, pl_row.get("profit_before_tax"), "p.254 (2,365.22 Cr)", 0.5),
        ("Profit After Tax (Cr)", 1736.64, pl_row.get("net_profit"), "p.254 (1,736.64 Cr; rounded 1,737 on p.9)", 0.5),
        ("Basic/Diluted EPS (INR)", 185.39, pl_row.get("eps"), "p.254 (185.39)", 0.1),
        ("Return on Net Worth / ROE (%)", 27.67, ratio_row.get("ROE"), "p.56 (27.67%; note p.9 lists 32.49%)", 0.5),
        ("Debt / Equity Ratio (x)", 0.23, ratio_row.get("Debt/Equity"), "p.56 (0.23)", 5.0),
        ("Net Profit Margin (%)", 17.65, ratio_row.get("Net Profit Margin"), "p.56 (17.65%)", 0.5),
    ]

    items = []
    matched = 0
    for label, ar_val, sys_val, source_ref, tol_pct in checks_spec:
        is_match = False
        diff_pct = None
        if sys_val is not None:
            diff_pct = round(abs(sys_val - ar_val) / max(abs(ar_val), 1e-9) * 100.0, 2)
            is_match = diff_pct <= tol_pct
        if is_match:
            matched += 1
        items.append({
            "metric": label,
            "ar_value": ar_val,
            "system_value": sys_val,
            "diff_pct": diff_pct,
            "tol_pct": tol_pct,
            "match": is_match,
            "ar_source": source_ref,
        })

    return {
        "company": "SOLARINDS",
        "fiscal_year": "FY2025-26",
        "matched": matched,
        "total": len(items),
        "exact_match_pct": round(matched / len(items), 4),
        "items": items,
    }


def run_v3_comparison(questions: Sequence[Dict[str, Any]], model: str = DEFAULT_SYNTH_MODEL) -> Dict[str, Any]:
    """
    Extract commit e5a885f (v3) into an external temp directory (NOT in this repo),
    convert the exact 15 filings into v3 Markdown format, and run v3 retrieval +
    same-LLM synthesis via an isolated subprocess.
    """
    tmp_root = Path(tempfile.gettempdir()) / "finrag_v3_eval"
    if tmp_root.exists():
        shutil.rmtree(tmp_root, ignore_errors=True)
    tmp_root.mkdir(parents=True, exist_ok=True)

    try:
        archive_bytes = subprocess.check_output(["git", "archive", "e5a885f"], cwd=str(ROOT_DIR))
        with tarfile.open(fileobj=BytesIO(archive_bytes), mode="r:*") as tf:
            tf.extractall(path=tmp_root)

        # Build v3 wiki/summaries/*.md from the exact same 15 filings in current pageindex.db & wiki/sources
        v3_summaries = tmp_root / "v3_wiki" / "wiki" / "summaries"
        v3_summaries.mkdir(parents=True, exist_ok=True)

        db_path = BACKEND_DIR / "data" / "openkb_wiki" / ".openkb" / "pageindex.db"
        src_dir = BACKEND_DIR / "data" / "openkb_wiki" / "wiki" / "sources"
        with contextlib.closing(sqlite3.connect(str(db_path))) as conn:
            docs = conn.execute(
                "SELECT doc_name, symbol, filing_type, fiscal_year FROM documents"
            ).fetchall()

        for doc_name, sym, ft, fy in docs:
            src_json = src_dir / f"{doc_name}.json"
            if not src_json.exists():
                continue
            pages = json.loads(src_json.read_text(encoding="utf-8"))
            md_parts = [f"# {doc_name}\n[SYMBOL: {sym}] FY{fy} ({ft})\n"]
            for idx, pg in enumerate(pages, 1):
                pno = int(pg.get("page", idx))
                body = re.sub(r"!\[[^\]]*\]\([^\)]*\)", "", str(pg.get("content", ""))).strip()
                if not body:
                    continue
                md_parts.append(f"## Page {pno}\n[SYMBOL: {sym}] FY{fy} | {doc_name} | Page {pno}\n{body}\n")
            (v3_summaries / f"{doc_name}.md").write_text("\n".join(md_parts), encoding="utf-8")

        # Write isolated v3 worker script inside tmp_root
        worker_path = tmp_root / "_v3_worker.py"
        input_json = tmp_root / "questions_in.json"
        output_json = tmp_root / "v3_out.json"
        input_json.write_text(json.dumps(list(questions), ensure_ascii=False), encoding="utf-8")

        worker_code = f'''
import asyncio, json, os, sys, time, statistics
from pathlib import Path

V3_BACKEND = Path({str(tmp_root / "backend")!r})
sys.path.insert(0, str(V3_BACKEND))

from dotenv import load_dotenv
load_dotenv(Path({str(ROOT_DIR / ".env")!r}))

from agent.entity_registry import aresolve_entity
from agent.tools import get_financial_data
from rag.retriever_openkb import FinancialRetriever
from rag.section_router import get_target_sections
from rag.fast_pipeline import _FAST_SYSTEM_PROMPT
import httpx

DEEPSEEK_API_URL = "https://api.deepseek.com/chat/completions"

def call_ds(sys_p, usr_p, model={model!r}):
    r = httpx.post(
        DEEPSEEK_API_URL,
        json={{"model": model, "messages": [{{"role": "system", "content": sys_p}}, {{"role": "user", "content": usr_p}}], "temperature": 0.1, "max_tokens": 1200}},
        headers={{"Authorization": f"Bearer {{os.environ['DEEPSEEK_API_KEY']}}", "Content-Type": "application/json"}},
        timeout=90.0,
    )
    r.raise_for_status()
    d = r.json()
    return d["choices"][0]["message"]["content"], d.get("usage", {{}})

async def main():
    qs = json.loads(Path({str(input_json)!r}).read_text(encoding="utf-8"))
    t_idx0 = time.perf_counter()
    retriever = FinancialRetriever(wiki_dir={str(tmp_root / "v3_wiki")!r})
    index_sec = round(time.perf_counter() - t_idx0, 3)

    rows = []
    for q in qs:
        t0 = time.perf_counter()
        resolved = await aresolve_entity(q["query"])
        ticker = resolved[0] if resolved else None
        q_lower = q["query"].lower()
        is_doc_only = any(w in q_lower for w in ["risk", "guidance", "management", "concall", "transcript", "strategy", "who is", "chairman"])
        is_sql_only = any(w in q_lower for w in ["ebitda", "pe ratio", "balance sheet", "cash flow", "roe", "roce"]) and not is_doc_only

        t_ret0 = time.perf_counter()
        chunks = []
        if not is_sql_only:
            secs = get_target_sections(q["query"])
            chunks = retriever.retrieve(
                question=q["query"],
                top_k=5,
                symbol_filter=[ticker] if ticker else None,
                section_filter=secs,
            )
        ret_ms = (time.perf_counter() - t_ret0) * 1000.0

        sql_out = ""
        if not is_doc_only and ticker:
            try:
                sql_out = str(get_financial_data.invoke({{"symbols": [ticker], "metric_query": q["query"]}}))
            except Exception as e:
                sql_out = ""

        docs_out = ""
        if chunks:
            parts = []
            for i, c in enumerate(chunks, 1):
                pg = c.page_start if c.page_start > 0 else 1
                parts.append(f"[SRC-{{i}}] ({{c.doc_type}} - FY{{c.year}} - Page {{pg}} - Heading: {{c.section}}) ---\\n{{c.text[:2500]}}")
            docs_out = "\\n\\n".join(parts)[:24000]

        ctx_parts = []
        if sql_out.strip() and "No structured financial data" not in sql_out and "Error" not in sql_out:
            ctx_parts.append("=== AUDITED FINANCIAL DATA (SQL) ===\\n" + sql_out.strip())
        if docs_out.strip():
            ctx_parts.append("=== COMPANY FILINGS & CONCALL COMMENTARY ===\\n" + docs_out.strip())
        ctx_str = "\\n\\n".join(ctx_parts) or "No specific company reports or financial records were found."
        usr_prompt = f"User Query: {{q['query']}}\\nSubject: {{ticker or 'Unknown'}}\\n\\n{{ctx_str}}\\n\\nSynthesize a clear, accurate, and concise institutional equity response with exact source citations:"

        answer, usage = call_ds(_FAST_SYSTEM_PROMPT, usr_prompt)
        total_sec = round(time.perf_counter() - t0, 3)

        rows.append({{
            "id": q["id"],
            "ticker": ticker,
            "ret_ms": round(ret_ms, 1),
            "total_sec": total_sec,
            "top5": [(c.section, int(c.page_start or 0)) for c in chunks[:5]],
            "answer": answer,
            "usage": usage,
        }})
    Path({str(output_json)!r}).write_text(json.dumps({{"index_sec": index_sec, "chunks_indexed": len(retriever.index), "rows": rows}}, ensure_ascii=False), encoding="utf-8")

asyncio.run(main())
'''
        worker_path.write_text(worker_code, encoding="utf-8")
        subprocess.run([sys.executable, str(worker_path)], check=True)
        raw_out = json.loads(output_json.read_text(encoding="utf-8"))

        # Grade v3 results using the exact same grader + Recall@5 computation
        q_by_id = {q["id"]: q for q in questions}
        per_q = []
        ret_ms_list = []
        total_secs = []
        for r in raw_out["rows"]:
            q = q_by_id[r["id"]]
            chunks_proxy = [
                type("C", (), {"section": sec, "page_start": pg})()
                for sec, pg in r["top5"]
            ]
            ret_m = compute_retrieval_metrics(chunks_proxy, q.get("ground_truth") or [], k=5)
            grade = grade_answer_llm(q, r["answer"])
            num_check = check_numeric_targets(r["answer"], q.get("numeric_targets") or [])
            ret_ms_list.append(r["ret_ms"])
            total_secs.append(r["total_sec"])
            per_q.append({
                "id": r["id"],
                "category": q["category"],
                "answerable": q.get("answerable", True),
                "ticker": r["ticker"],
                "ret_ms": r["ret_ms"],
                "total_sec": r["total_sec"],
                "retrieval": ret_m,
                "grade": grade,
                "numeric_check": num_check,
                "answer": r["answer"],
            })
            print(f"[v3] {q['id']} ({q['category']:12s}) | ret={r['ret_ms']:6.1f}ms | ok={grade.get('correct')}")

        ans_rows = [r for r in per_q if r["answerable"]]
        unans_rows = [r for r in per_q if not r["answerable"]]
        return {
            "commit": "e5a885f",
            "index_build_sec": raw_out["index_sec"],
            "chunks_indexed": raw_out["chunks_indexed"],
            "n_answerable": len(ans_rows),
            "n_unanswerable": len(unans_rows),
            "doc_recall_at_5": round(statistics.mean(r["retrieval"]["doc_recall_at_5"] for r in ans_rows if r["retrieval"]["doc_recall_at_5"] is not None), 4),
            "page_hit_at_5": round(statistics.mean(r["retrieval"]["page_hit_at_5"] for r in ans_rows if r["retrieval"]["page_hit_at_5"] is not None), 4),
            "answer_accuracy": round(sum(1 for r in ans_rows if r["grade"].get("correct")) / max(1, len(ans_rows)), 4),
            "unanswerable_refusal_rate": round(sum(1 for r in unans_rows if r["grade"].get("correct")) / max(1, len(unans_rows)), 4),
            "p50_retrieval_ms": round(percentile(ret_ms_list, 50), 1),
            "p95_retrieval_ms": round(percentile(ret_ms_list, 95), 1),
            "p50_total_sec": round(percentile(total_secs, 50), 3),
            "p95_total_sec": round(percentile(total_secs, 95), 3),
            "per_question": per_q,
        }
    finally:
        shutil.rmtree(tmp_root, ignore_errors=True)


def run_scale_benchmark(sizes: Sequence[int] = (100, 1000, 10000, 50000)) -> List[Dict[str, Any]]:
    """
    Benchmark Stage 0 + Stage 1 retrieval latency (ms) on synthetic SQLite
    pageindex.db + FTS5 corpuses of size 100, 1k, 10k, and 50k filings.
    """
    tmp_scale = Path(tempfile.gettempdir()) / "finrag_scale_bench"
    if tmp_scale.exists():
        shutil.rmtree(tmp_scale, ignore_errors=True)
    tmp_scale.mkdir(parents=True, exist_ok=True)

    topics = [
        ("Defense & Aerospace Order Book", "Order book backlog stood at Rs 21,300 crore with guided missile and naval systems growth."),
        ("Management Discussion & Analysis", "Revenue from operations expanded 28% YoY driven by export volume and margin expansion."),
        ("Consolidated Financial Statements", "Consolidated EBITDA margin improved 120 bps while net debt to equity remained below 0.25x."),
        ("Capital Expenditure & Capacity", "Planned capex of Rs 1,800 crore across greenfield manufacturing plants and R&D facilities."),
        ("Risk Management & Guidance", "Management maintains FY27 revenue growth guidance of 20% to 25% despite raw material volatility."),
    ]
    sample_queries = [
        ("SYM0010", "What is the defense order book backlog and missile growth?"),
        ("SYM0042", "What capex and capacity expansion plans did management guide?"),
        ("SYM0125", "What were consolidated EBITDA margin and debt to equity?"),
        ("SYM0250", "What risks and FY27 revenue guidance were highlighted?"),
        ("SYM0500", "Summarize management discussion and export revenue growth"),
    ]

    results: List[Dict[str, Any]] = []
    try:
        for n_docs in sizes:
            wiki_dir = tmp_scale / f"corpus_{n_docs}"
            openkb_dir = wiki_dir / ".openkb"
            src_dir = wiki_dir / "wiki" / "sources"
            openkb_dir.mkdir(parents=True, exist_ok=True)
            src_dir.mkdir(parents=True, exist_ok=True)
            db_path = openkb_dir / "pageindex.db"

            t_build0 = time.perf_counter()
            n_symbols = min(1000, max(20, n_docs // 10))
            with contextlib.closing(sqlite3.connect(str(db_path))) as conn:
                conn.execute("PRAGMA journal_mode = OFF")
                conn.execute("PRAGMA synchronous = OFF")
                _ensure_pageindex_schema(conn)

                doc_rows = []
                fts_rows = []
                for i in range(n_docs):
                    sym = f"SYM{i % n_symbols:04d}"
                    fy = 2024 + (i % 3)
                    ft = "concall" if (i % 4 != 0) else "annual_report"
                    qtr = f"Q{(i % 4) + 1}" if ft == "concall" else "FY"
                    dname = f"{sym}_{ft}_FY{fy}_{i:05d}"
                    struct = []
                    for n_idx, (title, summary) in enumerate(topics):
                        nid = f"{n_idx:04d}"
                        struct.append({
                            "node_id": nid,
                            "title": title,
                            "start_index": n_idx * 4 + 1,
                            "end_index": n_idx * 4 + 4,
                            "summary": summary,
                            "nodes": [],
                        })
                        fts_rows.append((
                            dname, nid, sym, ft, fy, qtr, 0,
                            title, title, f"{summary} {sym} FY{fy}"
                        ))
                    doc_rows.append((
                        f"id-{i:05d}", "default", dname, f"{sym} {ft}", "", f"h{i}",
                        "pdf", sym, ft, fy, qtr, json.dumps(struct), None, "2026-12-29 00:00:00"
                    ))
                    if i < n_symbols:
                        # Write cold page JSON for first filing per symbol so drilldown executes real disk I/O
                        pages = [{"page": p, "content": topics[(p - 1) // 4][1]} for p in range(1, 21)]
                        (src_dir / f"{dname}.json").write_text(json.dumps(pages), encoding="utf-8")

                conn.executemany(
                    "INSERT INTO documents (doc_id, collection_name, doc_name, doc_description, file_path, file_hash, "
                    "doc_type, symbol, filing_type, fiscal_year, quarter, structure, pages, created_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    doc_rows,
                )
                conn.executemany(
                    "INSERT INTO tree_nodes_fts "
                    "(doc_name, node_id, symbol, filing_type, fiscal_year, quarter, is_boilerplate, title, breadcrumb, summary) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    fts_rows,
                )
                conn.execute("PRAGMA user_version = 2")
                conn.commit()

            build_sec = round(time.perf_counter() - t_build0, 2)
            db_mb = round(db_path.stat().st_size / (1024 * 1024), 2)

            reasoner = PageIndexTreeReasoner(wiki_dir=str(wiki_dir))
            # Prime migration check once
            reasoner.retrieve("defense order book", symbol_filter=["SYM0000"], top_k=5, use_llm=False)

            routed_ms: List[float] = []
            global_ms: List[float] = []
            for rep in range(4):
                for raw_sym, qtxt in sample_queries:
                    sym = f"SYM{int(raw_sym[3:]) % n_symbols:04d}"
                    t0 = time.perf_counter()
                    reasoner.retrieve(qtxt, symbol_filter=[sym], top_k=5, use_llm=False)
                    routed_ms.append((time.perf_counter() - t0) * 1000.0)

                    t1 = time.perf_counter()
                    reasoner.retrieve(qtxt, symbol_filter=None, top_k=5, use_llm=False)
                    global_ms.append((time.perf_counter() - t1) * 1000.0)

            entry = {
                "filings": n_docs,
                "fts_nodes": n_docs * len(topics),
                "db_size_mb": db_mb,
                "index_build_sec": build_sec,
                "routed_p50_ms": round(percentile(routed_ms, 50), 2),
                "routed_p95_ms": round(percentile(routed_ms, 95), 2),
                "global_p50_ms": round(percentile(global_ms, 50), 2),
                "global_p95_ms": round(percentile(global_ms, 95), 2),
            }
            results.append(entry)
            print(
                f"[scale] N={n_docs:5d} ({db_mb:6.1f} MB) | routed p50={entry['routed_p50_ms']:6.2f}ms "
                f"p95={entry['routed_p95_ms']:6.2f}ms | global p50={entry['global_p50_ms']:6.2f}ms p95={entry['global_p95_ms']:6.2f}ms"
            )
            shutil.rmtree(wiki_dir, ignore_errors=True)
        return results
    finally:
        shutil.rmtree(tmp_scale, ignore_errors=True)


def write_markdown_report(results: Dict[str, Any]) -> None:
    v4 = results.get("v4_e2e", {})
    v3 = results.get("v3_comparison", {})
    abl = results.get("ablation", {})
    ar = results.get("ar_numeric_audit", {})
    scale = results.get("scale_benchmark", [])

    lines = [
        "# Financial-Rag Evaluation Report",
        "",
        f"- **Date:** {results['metadata']['date']}",
        f"- **Dataset:** `evaluvations/questions.jsonl` (`N = {results['metadata']['n_questions']}` hand-verified questions across 9 companies + unanswerable probes)",
        f"- **Synthesis LLM (both v3 & v4):** `{results['metadata']['synth_model']}`",
        f"- **v4 Stage-2 Tree Selector:** `{results['metadata']['stage2_model']}`",
        f"- **v3 Embedding Model:** `all-MiniLM-L6-v2` (CPU, commit `e5a885f`)",
        "",
        "## 1. Claim Verification Summary",
        "",
        "| Claim | Test | Result |",
        "|---|---|---|",
    ]
    if v3 and v4:
        v4_ret = abl.get("bm25_plus_llm", v4)
        lines.append(
            f"| Better than vector/hybrid RAG | v3 (`e5a885f`) vs v4 | "
            f"Recall@5 (Page Hit): v4 **{v4_ret['page_hit_at_5']*100:.1f}%** vs v3 **{v3['page_hit_at_5']*100:.1f}%**; "
            f"Doc Recall@5: v4 **{v4_ret['doc_recall_at_5']*100:.1f}%** vs v3 **{v3['doc_recall_at_5']*100:.1f}%**; "
            f"Answer Accuracy: v4 **{v4['answer_accuracy']*100:.1f}%** vs v3 **{v3['answer_accuracy']*100:.1f}%** |"
        )
    if ar and v4:
        lines.append(
            f"| Accurate numbers | AR audited match + numeric QA | "
            f"Solar AR MCP audit: **{ar['matched']}/{ar['total']} ({ar['exact_match_pct']*100:.1f}%)**; "
            f"Numeric QA targets: **{v4['numeric_matched']}/{v4['numeric_total']} ({v4['numeric_exact_match_rate']*100:.1f}%)** |"
        )
    if v4:
        lines.append(
            f"| Exact page citations | Cited page supports `[SRC-N]` claim | "
            f"**{v4['citation_supported']}/{v4['citation_total']} ({v4['citation_support_rate']*100:.1f}%)** |"
        )
        lines.append(
            f"| Doesn't make things up | Unanswerable questions (`N={v4['n_unanswerable']}`) | "
            f"v4 **{v4['unanswerable_refusal_rate']*100:.1f}%** refused (vs v3 **{v3.get('unanswerable_refusal_rate', 0)*100:.1f}%**) |"
        )
        lines.append(
            f"| Fast and cheap | Per-query telemetry (`N={v4['n_total']}`) | "
            f"p50 **{v4['p50_total_sec']}s**, p95 **{v4['p95_total_sec']}s**, "
            f"mean **{v4['mean_tokens_per_query']:.0f} tok**, **\\${v4['mean_cost_usd_per_query']:.5f}/query** |"
        )
    if scale:
        s50k = scale[-1]
        lines.append(
            f"| Scales to 50,000 filings | Synthetic FTS5 index (100 to 50k) | "
            f"At 50k filings: routed p50 **{s50k['routed_p50_ms']}ms** / p95 **{s50k['routed_p95_ms']}ms**; "
            f"global p50 **{s50k['global_p50_ms']}ms** / p95 **{s50k['global_p95_ms']}ms** |"
        )

    if abl:
        b = abl["bm25_only"]
        bl = abl["bm25_plus_llm"]
        lines += [
            "",
            "## 2. Stage Ablation (BM25-Only vs BM25 + LLM Tree Selection)",
            "",
            "| Stage | Doc Recall@5 | Page Hit@5 | Page Recall@5 | p50 Retrieval (ms) | p95 Retrieval (ms) |",
            "|---|---|---|---|---|---|",
            f"| BM25 / Heuristic Only | {b['doc_recall_at_5']*100:.1f}% | {b['page_hit_at_5']*100:.1f}% | {b['page_recall_at_5']*100:.1f}% | {b['p50_latency_ms']} | {b['p95_latency_ms']} |",
            f"| BM25 + LLM Tree Selection | {bl['doc_recall_at_5']*100:.1f}% | {bl['page_hit_at_5']*100:.1f}% | {bl['page_recall_at_5']*100:.1f}% | {bl['p50_latency_ms']} | {bl['p95_latency_ms']} |",
        ]

    if scale:
        lines += [
            "",
            "## 3. Retrieval Scaling Benchmark (Synthetic `pageindex.db` + FTS5)",
            "",
            "| Corpus Size (Filings) | FTS5 Nodes | DB Size (MB) | Routed p50 (ms) | Routed p95 (ms) | Global p50 (ms) | Global p95 (ms) |",
            "|---|---|---|---|---|---|---|",
        ]
        for s in scale:
            lines.append(
                f"| {s['filings']:,} | {s['fts_nodes']:,} | {s['db_size_mb']} | "
                f"{s['routed_p50_ms']} | {s['routed_p95_ms']} | {s['global_p50_ms']} | {s['global_p95_ms']} |"
            )

    if ar:
        lines += [
            "",
            "## 4. Annual Report Numeric Audit (`SOLARINDS` FY2025-26)",
            "",
            "| Metric | Annual Report | System MCP API / Computed | Diff % | Match | Source |",
            "|---|---|---|---|---|---|",
        ]
        for it in ar["items"]:
            lines.append(
                f"| {it['metric']} | {it['ar_value']} | {it['system_value']} | "
                f"{it['diff_pct']}% | {'PASS' if it['match'] else 'FAIL'} | {it['ar_source']} |"
            )

    REPORT_PATH.write_text("\n".join(lines) + "\n", encoding="utf-8")


def main() -> None:
    parser = argparse.ArgumentParser(description="Run Financial-Rag reproducible evaluation suite.")
    parser.add_argument("--limit", type=int, default=None, help="Limit number of questions for quick runs.")
    parser.add_argument("--model", type=str, default=DEFAULT_SYNTH_MODEL, help="DeepSeek model for synthesis.")
    parser.add_argument("--skip-v3", action="store_true", help="Skip v3 (e5a885f) comparison.")
    parser.add_argument("--skip-scale", action="store_true", help="Skip 100..50k synthetic scaling benchmark.")
    args = parser.parse_args()

    questions = load_questions(limit=args.limit)
    source_pages = load_source_pages_map()

    print(f"Loaded {len(questions)} questions from {QUESTIONS_PATH}")
    print("\n--- [1/5] Running Stage Ablation (BM25-only vs BM25 + LLM Tree) ---")
    ablation = asyncio.run(run_ablation(questions))

    print("\n--- [2/5] Running Annual Report Numeric Audit (SOLARINDS FY2025-26) ---")
    ar_audit = run_ar_numeric_audit()
    print(f"[audit] SOLARINDS AR match: {ar_audit['matched']}/{ar_audit['total']}")

    print("\n--- [3/5] Running v4 End-to-End Evaluation ---")
    v4_e2e = asyncio.run(run_v4_e2e(questions, source_pages, model=args.model))

    v3_comp = {}
    if not args.skip_v3:
        print("\n--- [4/5] Running v3 (e5a885f) Comparison in External Temp Folder ---")
        v3_comp = run_v3_comparison(questions, model=args.model)
    elif RESULTS_PATH.exists():
        try:
            prev = json.loads(RESULTS_PATH.read_text(encoding="utf-8"))
            if isinstance(prev.get("v3_comparison"), dict) and prev["v3_comparison"].get("n_answerable") == len([q for q in questions if q.get("answerable", True)]):
                v3_comp = prev["v3_comparison"]
                print("\n--- [4/5] Reusing cached v3 (e5a885f) baseline from results.json ---")
        except Exception:
            pass

    scale_bench: List[Dict[str, Any]] = []
    if not args.skip_scale:
        print("\n--- [5/5] Running Synthetic Scaling Benchmark (100, 1k, 10k, 50k) ---")
        scale_bench = run_scale_benchmark((100, 1000, 10000, 50000))

    results = {
        "metadata": {
            "date": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
            "n_questions": len(questions),
            "synth_model": args.model,
            "stage2_model": PageIndexTreeReasoner().model,
            "v3_commit": "e5a885f",
            "pricing_usd_per_1m": PRICING_USD_PER_1M,
        },
        "ablation": ablation,
        "ar_numeric_audit": ar_audit,
        "v4_e2e": v4_e2e,
        "v3_comparison": v3_comp,
        "scale_benchmark": scale_bench,
    }

    RESULTS_PATH.write_text(json.dumps(results, indent=2, ensure_ascii=False), encoding="utf-8")
    write_markdown_report(results)
    print(f"\nSaved full results -> {RESULTS_PATH}")
    print(f"Saved markdown report -> {REPORT_PATH}")


if __name__ == "__main__":
    main()
