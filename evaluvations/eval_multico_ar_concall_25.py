"""
Standalone 25-question multi-company / multi-query evaluation across the 4 concalls
(M&M, Paras Defence, Netweb Technologies, Solar Industries) plus Annual Reports
(Solar Industries FY26 AR, Apollo Micro Systems FY25 AR & Q1 FY26 concall).

Uses NVIDIA NIM exclusively for synthesis, judging, and batched citation auditing
(never calls DeepSeek Chat). Writes separate outputs:
  - evaluvations/multico_ar_concall_25_questions.jsonl
  - evaluvations/multico_ar_concall_25_results.json
  - evaluvations/MULTICO_AR_CONCALL_25_REPORT.md

Usage:
    .\.venv\Scripts\python.exe evaluvations/eval_multico_ar_concall_25.py
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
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

QUESTIONS_PATH = EVAL_DIR / "multico_ar_concall_25_questions.jsonl"
RESULTS_PATH = EVAL_DIR / "multico_ar_concall_25_v2_results.json"
REPORT_PATH = EVAL_DIR / "MULTICO_AR_CONCALL_25_V2_REPORT.md"


def load_questions() -> List[Dict[str, Any]]:
    return [
        json.loads(line)
        for line in QUESTIONS_PATH.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def write_report(results: Dict[str, Any], questions: List[Dict[str, Any]], report_path: Path = REPORT_PATH) -> None:
    meta = results["metadata"]
    abl = results["ablation"]
    e2e = results["v4_e2e"]
    q_by_id = {q["id"]: q for q in questions}

    ans_rows = [r for r in e2e["per_question"] if r["answerable"]]
    unans_rows = [r for r in e2e["per_question"] if not r["answerable"]]
    ans_ok = sum(1 for r in ans_rows if r["grade"].get("correct"))
    unans_ok = sum(1 for r in unans_rows if r["grade"].get("correct"))
    all_ok = ans_ok + unans_ok

    lines = [
        f"# Multi-Company Concall + Annual Report Evaluation (`N = 25`, {meta['synth_provider'].upper()})",
        "",
        f"- **Date**: {meta['date']}",
        f"- **Questions**: `N = {meta['n_questions']}` ([multico_ar_concall_25_questions.jsonl](./multico_ar_concall_25_questions.jsonl))",
        f"- **Synthesis Model**: `{meta['synth_provider']} / {meta['synth_model']}` *(zero DeepSeek Chat calls)*",
        f"- **Judge / Citation Audit Model**: `{meta['synth_provider']} / {meta['judge_model']}`",
        f"- **Stage-2 Tree Provider / Model**: `{meta.get('stage2_provider', 'auto')} / {meta['stage2_model']}` *(LLM selected: {abl['bm25_plus_llm'].get('llm_selected_count', 0)}/{abl['bm25_plus_llm'].get('n', 0)})*",
        "",
        "## 1. Executive Summary",
        "",
        "| Metric | Value |",
        "|---|---|",
        f"| Answerable Accuracy | {e2e['answer_accuracy'] * 100:.1f}% ({ans_ok}/{len(ans_rows)}) |",
        f"| Unanswerable Refusal Rate | {e2e['unanswerable_refusal_rate'] * 100:.1f}% ({unans_ok}/{len(unans_rows)}) |",
        f"| Overall Accuracy (incl. Refusals) | {all_ok / max(1, e2e['n_total']) * 100:.1f}% ({all_ok}/{e2e['n_total']}) |",
        f"| Numeric Exact Match | {e2e['numeric_exact_match_rate'] * 100:.1f}% ({e2e['numeric_matched']}/{e2e['numeric_total']}) |",
        f"| Exact Page Citation Grounding | {e2e['citation_support_rate'] * 100:.1f}% ({e2e['citation_supported']}/{e2e['citation_total']}) |",
        f"| Retrieval Latency p50 / p95 (s) | {e2e['p50_retrieval_sec']}s / {e2e['p95_retrieval_sec']}s |",
        f"| Total Latency p50 / p95 (s) | {e2e['p50_total_sec']}s / {e2e['p95_total_sec']}s |",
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
        "## 3. Breakdown by Query Hop / Company Count",
        "",
        "| Group | Passed | Accuracy |",
        "|---|---|---|",
    ]
    for hops in (2, 3, 4):
        rows = [
            r for r in ans_rows
            if q_by_id.get(r["id"], {}).get("hops") == hops
        ]
        if rows:
            ok = sum(1 for r in rows if r["grade"].get("correct"))
            lines.append(f"| {hops}-hop answerable | {ok} / {len(rows)} | {ok / len(rows) * 100:.1f}% |")
    if unans_rows:
        lines.append(
            f"| Unanswerable (refusal) | {unans_ok} / {len(unans_rows)} | {unans_ok / len(unans_rows) * 100:.1f}% |"
        )

    lines += [
        "",
        "## 4. Per-Question Results",
        "",
        "| ID | Symbols | Hops | Category | Pass | Numeric | Citation | Total (s) | Notes |",
        "|---|---|---|---|---|---|---|---|---|",
    ]
    for r in e2e["per_question"]:
        q = q_by_id.get(r["id"], {})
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
        reason = str(r["grade"].get("reason", "")).replace("\n", " ").replace("|", "/")[:110]
        lines.append(
            f"| {r['id']} | {','.join(q.get('symbols', []))} | {q.get('hops', '—')} | "
            f"`{r['category']}` | {ok} | {num_str} | {cit_str} | {r.get('total_sec', 0)} | {reason} |"
        )

    report_path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def main() -> None:
    parser = argparse.ArgumentParser(description="Run 25-question multi-company AR+concall eval without DeepSeek.")
    parser.add_argument("--provider", type=str, default="gemini", choices=("gemini", "nvidia", "groq"))
    parser.add_argument("--model", type=str, default=None, help="Optional synthesis model override.")
    parser.add_argument("--judge-model", type=str, default=None, help="Optional judge/citation audit model override.")
    parser.add_argument("--stage2-provider", type=str, default="gemini", choices=("auto", "gemini", "groq"))
    parser.add_argument("--stage2-model", type=str, default=None, help="Optional Stage-2 tree navigation model override (defaults to gemini-3.1-flash-lite on gemini).")
    parser.add_argument("--out-prefix", type=str, default="multico_ar_concall_25_v2", help="Output filename prefix.")
    parser.add_argument("--skip-llm-judge", action="store_true", help="Disable external LLM judge/citation auditor for direct manual grading.")
    args = parser.parse_args()

    out_results = EVAL_DIR / f"{args.out_prefix}_results.json"
    out_report = EVAL_DIR / f"{args.out_prefix.upper()}_REPORT.md"

    provider = args.provider.lower()
    os.environ["PAGEINDEX_PROVIDER"] = args.stage2_provider
    if args.stage2_model:
        os.environ["PAGEINDEX_GEMINI_MODEL"] = args.stage2_model
    elif args.stage2_provider == "gemini" and not os.getenv("PAGEINDEX_GEMINI_MODEL", "").strip():
        # Separate Stage-2/backtrack onto 3.1-flash-lite so it does not compete with 3.5-flash-lite synthesis RPM.
        os.environ["PAGEINDEX_GEMINI_MODEL"] = "gemini-3.1-flash-lite"
    if provider == "gemini":
        synth_model = args.model or os.getenv("GEMINI_MODEL", "").strip() or run_eval.DEFAULT_GEMINI_SYNTH_MODEL
        judge_model = args.judge_model or run_eval.DEFAULT_GEMINI_JUDGE_MODEL
    elif provider == "groq":
        synth_model = args.model or run_eval.DEFAULT_GROQ_SYNTH_MODEL
        judge_model = args.judge_model or run_eval.DEFAULT_GROQ_JUDGE_MODEL
    else:
        synth_model = args.model or os.getenv("NVIDIA_MODEL", "").strip() or "nvidia/nemotron-3-ultra-550b-a55b"
        judge_model = args.judge_model or synth_model
    if args.skip_llm_judge:
        judge_model = "manual_direct_review"

    questions = load_questions()
    source_pages = run_eval.load_source_pages_map()
    stage2_cache: Dict[Tuple[Any, ...], Tuple[Any, float]] = {}
    stage2_reasoner = PageIndexTreeReasoner()

    print(
        f"Loaded {len(questions)} questions from {QUESTIONS_PATH} "
        f"(provider={provider}, synth={synth_model}, judge={judge_model}, "
        f"stage2={args.stage2_provider}/{stage2_reasoner.model}, deepseek=DISABLED)",
        flush=True,
    )

    print("\n--- [1/2] Running Stage Ablation (BM25-only vs BM25 + LLM Tree) ---", flush=True)
    ablation = asyncio.run(run_eval.run_ablation(questions, stage2_cache=stage2_cache))
    print(
        f"[ablation] bm25_only Hit@5={ablation['bm25_only']['page_hit_at_5']*100:.1f}% | "
        f"bm25_plus_llm Hit@5={ablation['bm25_plus_llm']['page_hit_at_5']*100:.1f}% "
        f"(llm_selected={ablation['bm25_plus_llm']['llm_selected_count']}/{ablation['bm25_plus_llm']['n']})",
        flush=True,
    )

    print(f"\n--- [2/2] Running End-to-End Evaluation ({provider.upper()} only) ---", flush=True)
    ckpt_path = EVAL_DIR / f"{args.out_prefix}_checkpoint.json"
    v4_e2e = asyncio.run(
        run_eval.run_v4_e2e(
            questions,
            source_pages,
            model=synth_model,
            provider=provider,
            judge_model=judge_model,
            stage2_cache=stage2_cache,
            checkpoint_path=ckpt_path,
            skip_llm_judge=args.skip_llm_judge,
        )
    )

    results = {
        "metadata": {
            "date": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
            "n_questions": len(questions),
            "synth_provider": provider,
            "synth_model": synth_model,
            "judge_model": judge_model,
            "stage2_provider": args.stage2_provider,
            "stage2_model": stage2_reasoner.model,
            "pricing_usd_per_1m": run_eval.PRICING_USD_PER_1M,
        },
        "ablation": ablation,
        "v4_e2e": v4_e2e,
    }

    out_results.write_text(json.dumps(results, indent=2, ensure_ascii=False), encoding="utf-8")
    write_report(results, questions, report_path=out_report)
    print(f"\nSaved 25-question results -> {out_results}", flush=True)
    print(f"Saved 25-question report -> {out_report}", flush=True)


if __name__ == "__main__":
    main()
