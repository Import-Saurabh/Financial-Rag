"""
Standalone multi-hop, multi-company evaluation runner across the 4 concalls
(M&M, Paras Defence, Netweb Technologies, and Solar Industries).

Writes separate outputs so existing datasets/reports remain untouched:
  - evaluvations/multihop_4co_questions.jsonl
  - evaluvations/multihop_4co_results.json
  - evaluvations/MULTIHOP_4CO_REPORT.md

Usage:
    .\.venv\Scripts\python.exe evaluvations/eval_multihop_4co.py --provider deepseek
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Tuple

EVAL_DIR = Path(__file__).resolve().parent
ROOT_DIR = EVAL_DIR.parent
BACKEND_DIR = ROOT_DIR / "backend"
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))
if str(EVAL_DIR) not in sys.path:
    sys.path.insert(0, str(EVAL_DIR))

import run_eval  # noqa: E402
from rag.pageindex_tree import PageIndexTreeReasoner  # noqa: E402

QUESTIONS_PATH = EVAL_DIR / "multihop_4co_questions.jsonl"
RESULTS_PATH = EVAL_DIR / "multihop_4co_results.json"
REPORT_PATH = EVAL_DIR / "MULTIHOP_4CO_REPORT.md"


def load_questions() -> List[Dict[str, Any]]:
    return [
        json.loads(line)
        for line in QUESTIONS_PATH.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def write_report(results: Dict[str, Any], questions: List[Dict[str, Any]]) -> None:
    meta = results["metadata"]
    abl = results["ablation"]
    e2e = results["v4_e2e"]
    syms_by_id = {q["id"]: q.get("symbols", []) for q in questions}

    lines = [
        "# Multi-Hop Multi-Company Evaluation Report (4 Concalls)",
        "",
        f"- **Date**: {meta['date']}",
        f"- **Questions**: `N = {meta['n_questions']}` ([multihop_4co_questions.jsonl](./multihop_4co_questions.jsonl))",
        f"- **Synthesis Model**: `{meta['synth_provider']} / {meta['synth_model']}`",
        f"- **Judge Model**: `{meta['judge_model']}`",
        f"- **Stage-2 Tree Model**: `{meta['stage2_model']}`",
        "",
        "## 1. Executive Summary",
        "",
        "| Metric | Value |",
        "|---|---|",
        f"| End-to-End Accuracy | {e2e['answer_accuracy'] * 100:.1f}% ({sum(1 for r in e2e['per_question'] if r['grade'].get('correct'))}/{e2e['n_total']}) |",
        f"| Numeric Exact Match | {e2e['numeric_exact_match_rate'] * 100:.1f}% ({e2e['numeric_matched']}/{e2e['numeric_total']}) |",
        f"| Exact Page Citation Grounding | {e2e['citation_support_rate'] * 100:.1f}% ({e2e['citation_supported']}/{e2e['citation_total']}) |",
        f"| Retrieval Latency p50 / p95 (s) | {e2e['p50_retrieval_sec']}s / {e2e['p95_retrieval_sec']}s |",
        f"| Total Latency p50 / p95 (s) | {e2e['p50_total_sec']}s / {e2e['p95_total_sec']}s |",
        f"| Avg Cost / Query (USD) | ${e2e['mean_cost_usd_per_query']:.6f} |",
        f"| Avg Tokens / Query | {e2e['mean_tokens_per_query']:.0f} |",
        "",
        "## 2. Stage Ablation (BM25-only vs BM25 + LLM Tree Selection)",
        "",
        "| Mode | Doc Recall@5 | Page Hit@5 | Page Recall@5 | p50 (ms) | p95 (ms) |",
        "|---|---|---|---|---|---|",
    ]
    for label, key in (
        ("BM25-only", "bm25_only"),
        ("BM25 + LLM Tree Selection", "bm25_plus_llm"),
    ):
        b = abl[key]
        lines.append(
            f"| {label} | {b['doc_recall_at_5']*100:.1f}% | {b['page_hit_at_5']*100:.1f}% | "
            f"{b['page_recall_at_5']*100:.1f}% | {b['p50_latency_ms']} | {b['p95_latency_ms']} |"
        )

    lines += [
        "",
        "## 3. Breakdown by Company Count (Hops)",
        "",
        "| Companies per Query | Passed | Accuracy |",
        "|---|---|---|",
    ]
    for n_cos in (2, 3, 4):
        rows = [r for r in e2e["per_question"] if len(syms_by_id.get(r["id"], [])) == n_cos]
        if not rows:
            continue
        ok = sum(1 for r in rows if r["grade"].get("correct"))
        lines.append(f"| {n_cos} companies | {ok} / {len(rows)} | {ok / len(rows) * 100:.1f}% |")

    lines += [
        "",
        "## 4. Per-Question Results",
        "",
        "| ID | Symbols | Pass | Numeric | Citation | Total (s) | Notes |",
        "|---|---|---|---|---|---|---|",
    ]
    for r in e2e["per_question"]:
        ok = "PASS" if r["grade"].get("correct") else "FAIL"
        num_hits = r.get("numeric_check") or {}
        num_str = (
            f"{num_hits.get('matched', 0)}/{num_hits.get('total', 0)}"
            if num_hits.get("total", 0)
            else "—"
        )
        cit = r.get("citations") or {}
        cit_str = (
            f"{cit.get('supported_src_citations', 0)}/{cit.get('total_src_citations', 0)}"
            if cit.get("total_src_citations", 0)
            else "—"
        )
        reason = str(r["grade"].get("reason", "")).replace("\n", " ").replace("|", "/")[:120]
        lines.append(
            f"| {r['id']} | {','.join(syms_by_id.get(r['id'], []))} | "
            f"{ok} | {num_str} | {cit_str} | {r.get('total_sec', 0)} | {reason} |"
        )

    REPORT_PATH.write_text("\n".join(lines) + "\n", encoding="utf-8")


def main() -> None:
    parser = argparse.ArgumentParser(description="Run multi-hop 4-company concall evaluation.")
    parser.add_argument("--provider", choices=("deepseek", "groq", "nvidia"), default="deepseek")
    parser.add_argument("--model", type=str, default=None)
    parser.add_argument("--judge-model", type=str, default=None)
    args = parser.parse_args()

    if args.provider == "groq":
        synth_model = args.model or run_eval.DEFAULT_GROQ_SYNTH_MODEL
        judge_model = args.judge_model or run_eval.DEFAULT_GROQ_JUDGE_MODEL
    elif args.provider == "nvidia":
        synth_model = args.model or run_eval.DEFAULT_NVIDIA_SYNTH_MODEL
        judge_model = args.judge_model or synth_model
    else:
        synth_model = args.model or run_eval.DEFAULT_SYNTH_MODEL
        judge_model = args.judge_model or synth_model

    questions = load_questions()
    source_pages = run_eval.load_source_pages_map()
    stage2_cache: Dict[Tuple[Any, ...], Tuple[Any, float]] = {}

    print(
        f"Loaded {len(questions)} multi-hop questions from {QUESTIONS_PATH} "
        f"(provider={args.provider}, synth={synth_model}, judge={judge_model})",
        flush=True,
    )

    print("\n--- [1/2] Running Stage Ablation (BM25-only vs BM25 + LLM Tree) ---", flush=True)
    ablation = asyncio.run(run_eval.run_ablation(questions, stage2_cache=stage2_cache))
    print(
        f"[ablation] bm25_only Hit@5={ablation['bm25_only']['page_hit_at_5']*100:.1f}% | "
        f"bm25_plus_llm Hit@5={ablation['bm25_plus_llm']['page_hit_at_5']*100:.1f}%",
        flush=True,
    )

    print("\n--- [2/2] Running End-to-End Evaluation ---", flush=True)
    v4_e2e = asyncio.run(
        run_eval.run_v4_e2e(
            questions,
            source_pages,
            model=synth_model,
            provider=args.provider,
            judge_model=judge_model,
            stage2_cache=stage2_cache,
        )
    )

    results = {
        "metadata": {
            "date": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
            "n_questions": len(questions),
            "synth_provider": args.provider,
            "synth_model": synth_model,
            "judge_model": judge_model,
            "stage2_model": PageIndexTreeReasoner().model,
            "pricing_usd_per_1m": run_eval.PRICING_USD_PER_1M,
        },
        "ablation": ablation,
        "v4_e2e": v4_e2e,
    }

    RESULTS_PATH.write_text(json.dumps(results, indent=2, ensure_ascii=False), encoding="utf-8")
    write_report(results, questions)
    print(f"\nSaved multi-hop results -> {RESULTS_PATH}", flush=True)
    print(f"Saved multi-hop report -> {REPORT_PATH}", flush=True)


if __name__ == "__main__":
    main()
