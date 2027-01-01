"""
Unified streaming evaluator for 4 separate RAG benchmark suites:
  1. single_doc_concall  (N=10, 1 concall/PPT doc, no multi-hop)
  2. multihop_concall    (N=10, 2-4 concall/PPT docs, multi-hop)
  3. single_doc_ar       (N=10, 1 annual report, no multi-hop)
  4. multi_doc_ar        (N=10, multiple annual reports / AR parts)

Zero DeepSeek calls, zero external LLM judges.
Measures REAL live SSE TTFT/TTFS, Retrieval/TTFT/Total p50/p95 latency,
Doc Recall & Precision, Page Hit, Page Recall (doc-entry & micro),
Page Precision, Numeric Exact Match, Valid [SRC-N] Citation Rate,
and deterministic Claim-to-Excerpt Numeric Groundedness.

Usage:
    .\.venv\Scripts\python.exe evaluvations/eval_four_suites.py
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import statistics
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

from dotenv import load_dotenv

EVAL_DIR = Path(__file__).resolve().parent
ROOT_DIR = EVAL_DIR.parent
BACKEND_DIR = ROOT_DIR / "backend"
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))
if str(EVAL_DIR) not in sys.path:
    sys.path.insert(0, str(EVAL_DIR))

load_dotenv(ROOT_DIR / ".env")

import run_eval  # noqa: E402
from rag.fast_pipeline import FastRAGPipeline, _FAST_SYSTEM_PROMPT  # noqa: E402
from rag.pageindex_tree import PageIndexTreeReasoner  # noqa: E402
from rag.rag_engine import GEMINI_API_URL, ProviderEntry, _stream_gemini  # noqa: E402

SUITES: List[Tuple[str, str, str, str]] = [
    ("single_doc_concall", "Single-Doc Concall (No Multi-Hop)", "suite_single_doc_concall.jsonl", "REPORT_SINGLE_DOC_CONCALL.md"),
    ("multihop_concall", "Multi-Hop / Multi-Doc Concall", "suite_multihop_concall.jsonl", "REPORT_MULTIHOP_CONCALL.md"),
    ("single_doc_ar", "Single-Doc Annual Report", "suite_single_doc_ar.jsonl", "REPORT_SINGLE_DOC_AR.md"),
    ("multi_doc_ar", "Multi-Doc Annual Report", "suite_multi_doc_ar.jsonl", "REPORT_MULTI_DOC_AR.md"),
]

_SRC_TAG_RE = re.compile(r"\[SRC-(\d+)\]")
_CLAIM_NUM_RE = re.compile(r"(?:₹|Rs\.?|INR|\$)?\s*(\d{1,3}(?:,\d{2,3})+(?:\.\d+)?|\d+(?:\.\d+)?)(?:\s*(?:%|Cr|Crore|Crores|Mn|Million|k|K|x|X))?", re.I)


def _percentile(vals: List[float], pct: float) -> float:
    if not vals:
        return 0.0
    s = sorted(vals)
    if len(s) == 1:
        return round(s[0], 3)
    k = (len(s) - 1) * (pct / 100.0)
    lo = int(k)
    hi = min(lo + 1, len(s) - 1)
    frac = k - lo
    return round(s[lo] + (s[hi] - s[lo]) * frac, 3)


_ABBREV_DOT_RE = re.compile(
    r"\b(sq|ft|rs|cr|mn|bn|no|nos|ltd|pvt|mr|mrs|ms|dr|vs|eg|ie|etc|st|approx|incl|excl)\.",
    re.I,
)
_NEGATION_LINE_RE = re.compile(
    r"(?i)\b(?:not\s+(?:mentioned|disclosed|present|provided|specified|found|available|reported)|absent\s+from|no\s+mention)\b"
)


def _check_numeric_targets_clean(answer: str, targets: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Check numeric targets with Lakhs->Cr conversion (÷100) and negation-line filtering."""
    kept_lines = [
        ln for ln in (answer or "").splitlines()
        if not _NEGATION_LINE_RE.search(ln)
    ]
    clean_answer = "\n".join(kept_lines)
    # Append deterministic INR Lakhs -> Crore hints so e.g. '13,209.51 Lakhs' satisfies target 132 Cr
    lakh_extras: List[str] = []
    for m in re.finditer(r"([\d,]+(?:\.\d+)?)\s*lakhs?\b", clean_answer, re.I):
        try:
            v = float(m.group(1).replace(",", ""))
        except ValueError:
            continue
        if v >= 10:
            lakh_extras.append(f"{v / 100.0:.2f}")
    aug_answer = clean_answer + ("\n" + " ".join(lakh_extras) if lakh_extras else "")
    return run_eval.check_numeric_targets(aug_answer, targets)


def _norm_num_set(text: str) -> Set[str]:
    nums: Set[str] = set()
    for m in re.finditer(r"\d{1,3}(?:,\d{2,3})+(?:\.\d+)?|\d+(?:\.\d+)?", text or ""):
        raw = m.group(0).replace(",", "")
        try:
            v = float(raw)
        except ValueError:
            continue
        nums.add(f"{v:.2f}".rstrip("0").rstrip("."))
        nums.add(f"{round(v)}")
        # Allow exact INR Mn->Cr conversion (÷10) and Lakhs->Cr conversion (÷100)
        if v >= 10:
            cr = v / 10.0
            nums.add(f"{cr:.2f}".rstrip("0").rstrip("."))
            nums.add(f"{round(cr)}")
            lakh_cr = v / 100.0
            nums.add(f"{lakh_cr:.2f}".rstrip("0").rstrip("."))
            nums.add(f"{round(lakh_cr)}")
    return nums


def compute_deterministic_groundedness(answer: str, sources: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Check valid [SRC-N] IDs and deterministic numeric claim grounding against cited snippets."""
    src_by_id = {s.get("id"): s for s in sources if str(s.get("id", "")).startswith("SRC-")}
    valid_ids = set(src_by_id.keys())
    all_tags = [f"SRC-{m.group(1)}" for m in _SRC_TAG_RE.finditer(answer or "")]
    valid_tags = sum(1 for t in all_tags if t in valid_ids)

    # Check numeric tokens in sentences/rows that carry explicit [SRC-N] tags (ignoring SQL-tagged rows)
    src_num_cache: Dict[str, Set[str]] = {
        sid: _norm_num_set(str(s.get("snippet", "")))
        for sid, s in src_by_id.items()
    }
    supported_claims = 0
    total_claims = 0
    # Mask common abbreviations ('sq. ft.', 'Rs.', 'Ltd.') so sentences aren't split away from [SRC-N]
    masked = _ABBREV_DOT_RE.sub(lambda m: m.group(1) + "\u2024", answer or "")
    for seg in re.split(r"(?<=[.\n])\s+", masked):
        if "[SQL-" in seg or "[SRC-" not in seg:
            continue
        tags = [f"SRC-{m.group(1)}" for m in _SRC_TAG_RE.finditer(seg) if f"SRC-{m.group(1)}" in valid_ids]
        if not tags:
            continue
        union_nums: Set[str] = set()
        for t in tags:
            union_nums |= src_num_cache.get(t, set())
        # Ignore small integers (list indices, dates <= 31, years 2020-2031)
        for m in _CLAIM_NUM_RE.finditer(seg):
            raw_num = m.group(1).replace(",", "")
            try:
                val = float(raw_num)
            except ValueError:
                continue
            if val <= 31 or (1980 <= val <= 2035 and "." not in raw_num):
                continue
            total_claims += 1
            tok_exact = f"{val:.2f}".rstrip("0").rstrip(".")
            tok_round = f"{round(val)}"
            if tok_exact in union_nums or tok_round in union_nums:
                supported_claims += 1

    return {
        "valid_src_citations": valid_tags,
        "total_src_citations": len(all_tags),
        "citation_valid_rate": (valid_tags / len(all_tags)) if all_tags else 1.0,
        "numeric_claims_supported": supported_claims,
        "numeric_claims_total": total_claims,
        "numeric_groundedness_rate": (supported_claims / total_claims) if total_claims else 1.0,
    }


def compute_retrieval_precision_recall(
    ground_truth: List[Dict[str, Any]],
    retrieved_pairs: List[Tuple[str, int]],
) -> Dict[str, Any]:
    gt_map = {e["doc_name"]: {int(p) for p in e.get("pages", [])} for e in ground_truth}
    gt_docs = set(gt_map.keys())
    ret_docs = {d for d, _ in retrieved_pairs if d}
    uniq_ret_pairs = set((d, int(p)) for d, p in retrieved_pairs if d and p is not None)

    doc_hits = len(gt_docs & ret_docs)
    doc_recall = doc_hits / len(gt_docs) if gt_docs else 1.0
    doc_precision = doc_hits / len(ret_docs) if ret_docs else 0.0

    doc_entry_hits = 0
    micro_gt_hit = 0
    micro_gt_tot = 0
    for dn, pset in gt_map.items():
        got_pages = {p for d, p in uniq_ret_pairs if d == dn}
        matched = pset & got_pages
        if matched:
            doc_entry_hits += 1
        micro_gt_hit += len(matched)
        micro_gt_tot += len(pset)

    matched_ret_pairs = sum(1 for d, p in uniq_ret_pairs if p in gt_map.get(d, set()))
    page_hit = 1.0 if doc_entry_hits > 0 else 0.0
    page_recall_entry = doc_entry_hits / len(gt_docs) if gt_docs else 1.0
    page_recall_micro = micro_gt_hit / micro_gt_tot if micro_gt_tot else 1.0
    page_precision = matched_ret_pairs / len(uniq_ret_pairs) if uniq_ret_pairs else 0.0

    return {
        "doc_recall": round(doc_recall, 4),
        "doc_precision": round(doc_precision, 4),
        "page_hit": page_hit,
        "page_recall_entry": round(page_recall_entry, 4),
        "page_recall_micro": round(page_recall_micro, 4),
        "page_precision": round(page_precision, 4),
        "doc_entry_hits": doc_entry_hits,
        "doc_entry_total": len(gt_docs),
        "micro_gt_hits": micro_gt_hit,
        "micro_gt_total": micro_gt_tot,
        "matched_ret_pairs": matched_ret_pairs,
        "total_ret_pairs": len(uniq_ret_pairs),
        "misses": [
            {"doc_name": dn, "expected": sorted(pset), "got": sorted(p for d, p in uniq_ret_pairs if d == dn)}
            for dn, pset in gt_map.items()
            if not (pset & {p for d, p in uniq_ret_pairs if d == dn})
        ],
    }


def _run_bm25_baseline(reasoner: PageIndexTreeReasoner, q: Dict[str, Any], top_k: int = 14) -> Dict[str, Any]:
    t0 = time.perf_counter()
    res = reasoner.retrieve(
        q["query"],
        symbol_filter=q.get("symbols") or None,
        doc_type=q.get("doc_type", "both"),
        top_k=top_k,
        use_llm=False,
    )
    lat = round(time.perf_counter() - t0, 3)
    pairs = [(c.section, int(c.page_start)) for c in res.chunks]
    m = compute_retrieval_precision_recall(q.get("ground_truth", []), pairs)
    m["latency_sec"] = lat
    return m


async def run_suite(
    suite_id: str,
    title: str,
    jsonl_name: str,
    report_name: str,
    *,
    synth_model: str,
    stage2_model: str,
) -> Dict[str, Any]:
    q_path = EVAL_DIR / jsonl_name
    questions = [json.loads(ln) for ln in q_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
    os.environ["GEMINI_MODEL"] = synth_model
    os.environ["PAGEINDEX_PROVIDER"] = "gemini"
    os.environ["PAGEINDEX_GEMINI_MODEL"] = stage2_model

    reasoner = PageIndexTreeReasoner()
    pipeline = FastRAGPipeline()

    print(f"\n=== [{suite_id}] {title} (N={len(questions)}, synth={synth_model}, stage2={stage2_model}) ===", flush=True)

    # 1. BM25-only baseline (for exact delta / Number Change)
    bm25_rows = [_run_bm25_baseline(reasoner, q, top_k=5 if q.get("hops", 1) == 1 else 14) for q in questions]

    # 2. Live streaming end-to-end strictly on Gemini SSE (real TTFT/TTFS, ZERO fallback to DeepSeek/Groq/OpenRouter)
    gemini_entry = ProviderEntry(
        id="gemini-eval",
        label=f"Gemini ({synth_model})",
        provider="gemini",
        model=synth_model,
        api_key=os.getenv("GEMINI_API_KEY", "").strip(),
        api_url=GEMINI_API_URL,
        context_note="1M ctx",
    )
    if not gemini_entry.api_key:
        raise RuntimeError("GEMINI_API_KEY is missing from .env")

    rows: List[Dict[str, Any]] = []
    for q in questions:
        t0 = time.perf_counter()
        ttft_sec: Optional[float] = None
        retrieval_sec = 0.0
        sources: List[Dict[str, Any]] = []
        answer_parts: List[str] = []
        model_used = f"Gemini ({synth_model}) (SSE)"
        err_msg = ""
        for attempt in range(4):
            try:
                t0 = time.perf_counter()
                ttft_sec = None
                answer_parts = []
                ctx = await pipeline._prepare_query_context(
                    q["query"],
                    symbol=None,
                    doc_type=q.get("doc_type", "both"),
                )
                retrieval_sec = float(ctx.get("retrieval_sec") or (time.perf_counter() - t0))
                sources = ctx.get("sources") or []
                async for delta in _stream_gemini(_FAST_SYSTEM_PROMPT, ctx["user_content"], gemini_entry):
                    if delta and ttft_sec is None:
                        ttft_sec = time.perf_counter() - t0
                    answer_parts.append(delta)
                if not answer_parts:
                    raise RuntimeError("Empty SSE response from Gemini")
                err_msg = ""
                break
            except Exception as exc:
                err_msg = str(exc)
                if ("429" in err_msg or "503" in err_msg or "quota" in err_msg.lower() or "Empty SSE" in err_msg) and attempt < 3:
                    sleep_s = 10.0 * (attempt + 1)
                    print(f"  [retry {attempt+1}] {q['id']} transient error, sleeping {sleep_s}s: {err_msg[:90]}", flush=True)
                    await asyncio.sleep(sleep_s)
                    continue
                break

        total_sec = round(time.perf_counter() - t0, 3)
        if ttft_sec is None:
            ttft_sec = total_sec
        ttft_sec = round(ttft_sec, 3)
        llm_ttft_sec = round(max(0.0, ttft_sec - retrieval_sec), 3)
        answer = "".join(answer_parts)

        ret_pairs = [
            (str(s.get("section") or ""), int(s.get("page") or 0))
            for s in sources
            if str(s.get("id", "")).startswith("SRC-")
        ]
        ret_metrics = compute_retrieval_precision_recall(q.get("ground_truth", []), ret_pairs)
        num_check = _check_numeric_targets_clean(answer, q.get("numeric_targets") or [])
        grd = compute_deterministic_groundedness(answer, sources)

        rows.append({
            "id": q["id"],
            "suite": suite_id,
            "symbols": q.get("symbols", []),
            "hops": q.get("hops", 1),
            "query": q["query"],
            "expected_answer": q.get("expected_answer", ""),
            "answer": answer,
            "model_used": model_used,
            "error": err_msg,
            "retrieval_sec": round(retrieval_sec, 3),
            "ttft_sec": ttft_sec,
            "llm_ttft_sec": llm_ttft_sec,
            "total_sec": total_sec,
            "retrieval": ret_metrics,
            "numeric_check": num_check,
            "groundedness": grd,
            "sources_meta": [
                {"id": s.get("id"), "section": s.get("section"), "page": s.get("page")}
                for s in sources
                if str(s.get("id", "")).startswith("SRC-")
            ],
            "manual_grade": None,
        })
        print(
            f"  [{q['id']}] {model_used[:24]} | TTFT={ttft_sec:.2f}s | ret={retrieval_sec:.2f}s | tot={total_sec:.2f}s "
            f"| DocR={ret_metrics['doc_recall']*100:.0f}% PageR={ret_metrics['page_recall_entry']*100:.0f}% "
            f"Prec={ret_metrics['page_precision']*100:.0f}% | Num={num_check.get('matched',0)}/{num_check.get('total',0)} "
            f"| Grd={grd['numeric_groundedness_rate']*100:.0f}%",
            flush=True,
        )
        await asyncio.sleep(0.5)

    def _avg(lst: List[float]) -> float:
        return round(sum(lst) / len(lst), 4) if lst else 0.0

    num_m = sum(r["numeric_check"].get("matched", 0) for r in rows)
    num_t = sum(r["numeric_check"].get("total", 0) for r in rows)
    cit_v = sum(r["groundedness"]["valid_src_citations"] for r in rows)
    cit_t = sum(r["groundedness"]["total_src_citations"] for r in rows)
    grd_s = sum(r["groundedness"]["numeric_claims_supported"] for r in rows)
    grd_t = sum(r["groundedness"]["numeric_claims_total"] for r in rows)
    mic_h = sum(r["retrieval"]["micro_gt_hits"] for r in rows)
    mic_t = sum(r["retrieval"]["micro_gt_total"] for r in rows)
    pr_h = sum(r["retrieval"]["matched_ret_pairs"] for r in rows)
    pr_t = sum(r["retrieval"]["total_ret_pairs"] for r in rows)

    summary = {
        "n": len(rows),
        "bm25_doc_recall": _avg([b["doc_recall"] for b in bm25_rows]),
        "bm25_doc_precision": _avg([b["doc_precision"] for b in bm25_rows]),
        "bm25_page_hit": _avg([b["page_hit"] for b in bm25_rows]),
        "bm25_page_recall_entry": _avg([b["page_recall_entry"] for b in bm25_rows]),
        "bm25_page_recall_micro": round(sum(b["micro_gt_hits"] for b in bm25_rows) / max(1, sum(b["micro_gt_total"] for b in bm25_rows)), 4),
        "bm25_page_precision": round(sum(b["matched_ret_pairs"] for b in bm25_rows) / max(1, sum(b["total_ret_pairs"] for b in bm25_rows)), 4),
        "doc_recall": _avg([r["retrieval"]["doc_recall"] for r in rows]),
        "doc_precision": _avg([r["retrieval"]["doc_precision"] for r in rows]),
        "page_hit": _avg([r["retrieval"]["page_hit"] for r in rows]),
        "page_recall_entry": _avg([r["retrieval"]["page_recall_entry"] for r in rows]),
        "page_recall_micro": round(mic_h / max(1, mic_t), 4),
        "page_precision": round(pr_h / max(1, pr_t), 4),
        "micro_gt_hits": mic_h,
        "micro_gt_total": mic_t,
        "matched_ret_pairs": pr_h,
        "total_ret_pairs": pr_t,
        "numeric_matched": num_m,
        "numeric_total": num_t,
        "numeric_exact_match": round(num_m / max(1, num_t), 4),
        "valid_src_citations": cit_v,
        "total_src_citations": cit_t,
        "citation_valid_rate": round(cit_v / max(1, cit_t), 4),
        "numeric_claims_supported": grd_s,
        "numeric_claims_total": grd_t,
        "numeric_groundedness_rate": round(grd_s / max(1, grd_t), 4),
        "retrieval_p50_sec": _percentile([r["retrieval_sec"] for r in rows], 50),
        "retrieval_p95_sec": _percentile([r["retrieval_sec"] for r in rows], 95),
        "ttft_p50_sec": _percentile([r["ttft_sec"] for r in rows], 50),
        "ttft_p95_sec": _percentile([r["ttft_sec"] for r in rows], 95),
        "llm_ttft_p50_sec": _percentile([r["llm_ttft_sec"] for r in rows], 50),
        "llm_ttft_p95_sec": _percentile([r["llm_ttft_sec"] for r in rows], 95),
        "total_p50_sec": _percentile([r["total_sec"] for r in rows], 50),
        "total_p95_sec": _percentile([r["total_sec"] for r in rows], 95),
        "mean_total_sec": round(statistics.mean([r["total_sec"] for r in rows]), 3) if rows else 0.0,
    }

    result = {
        "metadata": {
            "suite_id": suite_id,
            "title": title,
            "date": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
            "synth_provider": "gemini",
            "synth_model": synth_model,
            "stage2_model": stage2_model,
            "judge": "manual_direct_review + deterministic_groundedness",
            "dataset": jsonl_name,
        },
        "summary": summary,
        "bm25_baseline": bm25_rows,
        "per_question": rows,
    }

    out_json = EVAL_DIR / f"{suite_id}_results.json"
    out_json.write_text(json.dumps(result, indent=2, ensure_ascii=False), encoding="utf-8")
    write_suite_report(result, EVAL_DIR / report_name)
    return result


def write_suite_report(result: Dict[str, Any], path: Path) -> None:
    meta = result["metadata"]
    s = result["summary"]
    rows = result["per_question"]

    def _pp(a: float, b: float) -> str:
        d = (b - a) * 100.0
        sign = "+" if d >= 0 else ""
        return f"{sign}{d:.1f} pp"

    lines = [
        f"# {meta['title']} (`N = {s['n']}`)",
        "",
        f"- **Date**: {meta['date']}",
        f"- **Dataset**: [{meta['dataset']}](./{meta['dataset']})",
        f"- **Models**: Synthesis `{meta['synth_model']}` (live SSE stream) · Stage-2 / Backtrack `{meta['stage2_model']}` *(zero DeepSeek, zero external LLM judge)*",
        "",
        "## 1. Latency & TTFT / TTFS",
        "",
        "| Stage | p50 | p95 |",
        "|---|---|---|",
        f"| Retrieval (Stage 0–3.5) | {s['retrieval_p50_sec']:.3f}s | {s['retrieval_p95_sec']:.3f}s |",
        f"| **TTFT / TTFS (End-to-End to 1st Token)** | **{s['ttft_p50_sec']:.3f}s** | **{s['ttft_p95_sec']:.3f}s** |",
        f"| LLM TTFT (after retrieval) | {s['llm_ttft_p50_sec']:.3f}s | {s['llm_ttft_p95_sec']:.3f}s |",
        f"| **Total Streaming Latency** | **{s['total_p50_sec']:.3f}s** | **{s['total_p95_sec']:.3f}s** |",
        "",
        "## 2. Retrieval Recall, Precision & Stage Change (BM25-only → Full Pipeline)",
        "",
        "| Metric | BM25-only | Full Pipeline | Change (Δ) |",
        "|---|---|---|---|",
        f"| Doc Recall | {s['bm25_doc_recall']*100:.1f}% | **{s['doc_recall']*100:.1f}%** | {_pp(s['bm25_doc_recall'], s['doc_recall'])} |",
        f"| Doc Precision | {s['bm25_doc_precision']*100:.1f}% | **{s['doc_precision']*100:.1f}%** | {_pp(s['bm25_doc_precision'], s['doc_precision'])} |",
        f"| Page Hit | {s['bm25_page_hit']*100:.1f}% | **{s['page_hit']*100:.1f}%** | {_pp(s['bm25_page_hit'], s['page_hit'])} |",
        f"| Page Recall (doc-entry) | {s['bm25_page_recall_entry']*100:.1f}% | **{s['page_recall_entry']*100:.1f}%** | {_pp(s['bm25_page_recall_entry'], s['page_recall_entry'])} |",
        f"| Page Recall (micro) | {s['bm25_page_recall_micro']*100:.1f}% | **{s['page_recall_micro']*100:.1f}%** ({s['micro_gt_hits']}/{s['micro_gt_total']}) | {_pp(s['bm25_page_recall_micro'], s['page_recall_micro'])} |",
        f"| Page Precision (micro) | {s['bm25_page_precision']*100:.1f}% | **{s['page_precision']*100:.1f}%** ({s['matched_ret_pairs']}/{s['total_ret_pairs']}) | {_pp(s['bm25_page_precision'], s['page_precision'])} |",
        "",
        "## 3. Groundedness, Numeric Match & Accuracy",
        "",
        "| Metric | Value |",
        "|---|---|",
        f"| Numeric Exact Match | **{s['numeric_exact_match']*100:.1f}%** ({s['numeric_matched']}/{s['numeric_total']}) |",
        f"| Valid `[SRC-N]` Citations | **{s['citation_valid_rate']*100:.1f}%** ({s['valid_src_citations']}/{s['total_src_citations']}) |",
        f"| Deterministic Numeric Claim Groundedness | **{s['numeric_groundedness_rate']*100:.1f}%** ({s['numeric_claims_supported']}/{s['numeric_claims_total']}) |",
        "| Answer Accuracy (Direct Manual Review) | *Pending manual audit (see summary after grading)* |",
        "",
        "## 4. Per-Question Results",
        "",
        "| ID | Symbols | Ret (s) | TTFT (s) | Total (s) | Doc R / P | Page R (entry/micro) | Page P | Num | Grd | Misses |",
        "|---|---|---|---|---|---|---|---|---|---|---|",
    ]
    for r in rows:
        rm = r["retrieval"]
        nc = r["numeric_check"]
        gr = r["groundedness"]
        miss_str = "; ".join(f"{m['doc_name']}:{m['expected']}" for m in rm["misses"]) or "—"
        lines.append(
            f"| {r['id']} | {','.join(r['symbols'])} | {r['retrieval_sec']:.2f} | {r['ttft_sec']:.2f} | "
            f"{r['total_sec']:.2f} | {rm['doc_recall']*100:.0f}% / {rm['doc_precision']*100:.0f}% | "
            f"{rm['page_recall_entry']*100:.0f}% / {rm['page_recall_micro']*100:.0f}% | "
            f"{rm['page_precision']*100:.0f}% | {nc.get('matched',0)}/{nc.get('total',0)} | "
            f"{gr['numeric_groundedness_rate']*100:.0f}% | {miss_str} |"
        )
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


async def main_async(args: argparse.Namespace) -> None:
    all_results: List[Dict[str, Any]] = []
    dump_lines: List[str] = []
    selected = set(args.suites) if args.suites else {s[0] for s in SUITES}

    for suite_id, title, jsonl_name, report_name in SUITES:
        if suite_id not in selected:
            continue
        res = await run_suite(
            suite_id,
            title,
            jsonl_name,
            report_name,
            synth_model=args.model,
            stage2_model=args.stage2_model,
        )
        all_results.append(res)
        for r in res["per_question"]:
            dump_lines.append(f"\n==================== {r['id']} ({suite_id}) ====================")
            dump_lines.append(f"QUERY: {r['query']}")
            dump_lines.append(f"EXPECTED: {r['expected_answer']}")
            dump_lines.append(f"NUM: {r['numeric_check'].get('matched',0)}/{r['numeric_check'].get('total',0)} | misses={r['numeric_check'].get('misses',[])}")
            dump_lines.append(f"RET: DocR={r['retrieval']['doc_recall']} PageR={r['retrieval']['page_recall_entry']} Prec={r['retrieval']['page_precision']} Miss={r['retrieval']['misses']}")
            dump_lines.append(f"TTFT={r['ttft_sec']}s Total={r['total_sec']}s Grd={r['groundedness']['numeric_groundedness_rate']}")
            dump_lines.append("ANSWER:\n" + r["answer"])

    dump_path = Path(args.dump_path)
    dump_path.parent.mkdir(parents=True, exist_ok=True)
    dump_path.write_text("\n".join(dump_lines), encoding="utf-8")

    # Master summary markdown
    master_lines = [
        "# Master Summary — Four-Suite RAG Evaluation",
        "",
        f"- **Date**: {datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M UTC')}",
        f"- **Models**: Synthesis `{args.model}` (live SSE) · Stage-2 / Backtrack `{args.stage2_model}` *(zero DeepSeek, zero external LLM judge)*",
        "",
        "| Suite | N | TTFT p50/p95 | Total p50/p95 | Ret p50/p95 | Doc R / P | Page Hit | Page R (entry/micro) | Page P | Δ Page R (vs BM25) | Numeric | Valid Cit | Num Grd |",
        "|---|---|---|---|---|---|---|---|---|---|---|---|---|",
    ]
    for res in all_results:
        s = res["summary"]
        m = res["metadata"]
        delta_pr = (s["page_recall_entry"] - s["bm25_page_recall_entry"]) * 100.0
        sign = "+" if delta_pr >= 0 else ""
        master_lines.append(
            f"| [{m['title']}](./{next(rn for sid, _, _, rn in SUITES if sid == m['suite_id'])}) | {s['n']} | "
            f"{s['ttft_p50_sec']:.2f}s / {s['ttft_p95_sec']:.2f}s | {s['total_p50_sec']:.2f}s / {s['total_p95_sec']:.2f}s | "
            f"{s['retrieval_p50_sec']:.2f}s / {s['retrieval_p95_sec']:.2f}s | "
            f"{s['doc_recall']*100:.1f}% / {s['doc_precision']*100:.1f}% | {s['page_hit']*100:.1f}% | "
            f"{s['page_recall_entry']*100:.1f}% / {s['page_recall_micro']*100:.1f}% | {s['page_precision']*100:.1f}% | "
            f"{sign}{delta_pr:.1f} pp | {s['numeric_exact_match']*100:.1f}% ({s['numeric_matched']}/{s['numeric_total']}) | "
            f"{s['citation_valid_rate']*100:.1f}% | {s['numeric_groundedness_rate']*100:.1f}% |"
        )
    (EVAL_DIR / "FOUR_SUITES_SUMMARY.md").write_text("\n".join(master_lines) + "\n", encoding="utf-8")
    print(f"\nALL DONE. Master report -> {EVAL_DIR / 'FOUR_SUITES_SUMMARY.md'}", flush=True)
    print(f"Answer dump -> {dump_path}", flush=True)


def main() -> None:
    parser = argparse.ArgumentParser(description="Run all 4 separate RAG evaluation suites with real TTFT/TTFS.")
    parser.add_argument("--model", type=str, default="gemini-3.5-flash-lite")
    parser.add_argument("--stage2-model", type=str, default="gemini-3.1-flash-lite")
    parser.add_argument("--suites", nargs="*", default=None, help="Subset of suite IDs to run.")
    parser.add_argument(
        "--dump-path",
        type=str,
        default=str(EVAL_DIR / "four_suites_answers_dump.txt"),
    )
    args = parser.parse_args()
    asyncio.run(main_async(args))


if __name__ == "__main__":
    main()
