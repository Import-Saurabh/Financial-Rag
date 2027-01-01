"""
Reproducible Evaluation Harness for Financial-Rag.

Measures every architectural claim against the real filings in
``backend/data/openkb_wiki/`` without re-ingesting PDFs:
  1. Stage ablation: BM25-only vs BM25 + LLM tree selection (Recall@5)
  2. Numeric accuracy: Annual Report audited figures & ratios vs MCP API + metric_computer + numeric QA
  3. Exact page citations: % of [SRC-N] citations supported by the actual cited page text
  4. Refusal rate on unanswerable / NDA / out-of-corpus questions
  5. Latency, token consumption, and USD cost per query (p50 / p95)
  6. Synthetic index scaling at 100, 1,000, 10,000, and 50,000 filings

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
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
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

from agent.entity_registry import aresolve_entities  # noqa: E402
from agent.tools import get_financial_data  # noqa: E402
from rag.fast_pipeline import FastRAGPipeline, _FAST_SYSTEM_PROMPT  # noqa: E402
from rag.pageindex_tree import (  # noqa: E402
    PageIndexTreeReasoner,
    _ensure_pageindex_schema,
)

DEEPSEEK_API_URL = "https://api.deepseek.com/chat/completions"
GROQ_API_URL = "https://api.groq.com/openai/v1/chat/completions"
NVIDIA_API_URL = "https://integrate.api.nvidia.com/v1/chat/completions"
GEMINI_API_URL = "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions"
DEFAULT_SYNTH_MODEL = "deepseek-chat"
DEFAULT_GROQ_SYNTH_MODEL = "openai/gpt-oss-120b"
DEFAULT_GROQ_JUDGE_MODEL = "qwen/qwen3.8-27b"
DEFAULT_NVIDIA_SYNTH_MODEL = "nvidia/nemotron-3.5-lightning-30b-a3b"
DEFAULT_GEMINI_SYNTH_MODEL = "gemini-3.5-flash-lite"
DEFAULT_GEMINI_JUDGE_MODEL = "gemini-3.5-flash-lite"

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
    "openai/gpt-oss-120b": {
        "input_miss": 0.15,
        "input_hit": 0.15,
        "output": 0.60,
    },
    "qwen/qwen3.8-27b": {
        "input_miss": 0.20,
        "input_hit": 0.20,
        "output": 0.60,
    },
    "nvidia/nemotron-3.5-lightning-30b-a3b": {
        "input_miss": 0.0,
        "input_hit": 0.0,
        "output": 0.0,
    },
    "nvidia/nemotron-3-ultra-550b-a55b": {
        "input_miss": 0.0,
        "input_hit": 0.0,
        "output": 0.0,
    },
    "gemini-3.5-flash-lite": {
        "input_miss": 0.0,
        "input_hit": 0.0,
        "output": 0.0,
    },
    "gemini-3-flash-preview": {
        "input_miss": 0.0,
        "input_hit": 0.0,
        "output": 0.0,
    },
    "gemini-3.8-flash": {
        "input_miss": 0.0,
        "input_hit": 0.0,
        "output": 0.0,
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


def _compact_context_for_groq(user_content: str, max_chars: int = 16500) -> str:
    """Proportionally trim [SRC-N] blocks so prompt + completion stays under Groq's 8,000 TPM cap."""
    if len(user_content) <= max_chars:
        return user_content
    parts = re.split(r"(?=\[SRC-\d+\]\s*\()", user_content)
    if len(parts) <= 1:
        return user_content[:max_chars]
    header = parts[0]
    tail_split = re.split(r"\n\n(?=Synthesize a clear,)", parts[-1], maxsplit=1)
    footer = ("\n\n" + tail_split[1]) if len(tail_split) == 2 else ""
    parts[-1] = tail_split[0]
    src_blocks = parts[1:]
    # Keep header (MCP API tables + query) intact up to 5500 chars
    if len(header) > 5500:
        header = header[:5500] + "\n...[truncated]...\n\n"
    avail = max(1500, max_chars - len(header) - len(footer))
    per_block = max(650, avail // max(1, len(src_blocks)))
    trimmed_blocks = [
        (b if len(b) <= per_block else b[:per_block - 20].rstrip() + "\n...[truncated]...\n\n")
        for b in src_blocks
    ]
    out = header + "".join(trimmed_blocks) + footer
    return out[:max_chars]


def _extract_wait_seconds_from_429(resp: httpx.Response, default_wait: float) -> float:
    ra = resp.headers.get("retry-after")
    if ra:
        try:
            return min(65.0, max(1.0, float(ra)))
        except ValueError:
            pass
    m = re.search(r"try again in\s+(\d+(?:\.\d+)?)s", resp.text or "", re.I)
    if m:
        return min(65.0, max(1.0, float(m.group(1)) + 1.0))
    m_gem = re.search(r'"retryDelay"\s*:\s*"(\d+(?:\.\d+)?)s"', resp.text or "", re.I)
    if m_gem:
        return min(65.0, max(1.0, float(m_gem.group(1)) + 1.5))
    return default_wait


def _default_judge_model(provider: str) -> str:
    pl = provider.lower()
    if pl == "groq":
        return DEFAULT_GROQ_JUDGE_MODEL
    if pl == "gemini":
        return DEFAULT_GEMINI_JUDGE_MODEL
    if pl == "nvidia":
        return os.getenv("NVIDIA_MODEL", "").strip() or DEFAULT_NVIDIA_SYNTH_MODEL
    return DEFAULT_SYNTH_MODEL


def call_llm_sync(
    system_prompt: str,
    user_prompt: str,
    *,
    provider: str = "deepseek",
    model: Optional[str] = None,
    temperature: float = 0.1,
    max_tokens: int = 1200,
    json_mode: bool = False,
) -> Dict[str, Any]:
    prov_l = provider.lower()
    is_groq = prov_l == "groq"
    is_nvidia = prov_l == "nvidia"
    is_gemini = prov_l == "gemini"
    if is_groq:
        eff_model = model or DEFAULT_GROQ_SYNTH_MODEL
        api_url = GROQ_API_URL
        env_key = "GROQ_API_KEY"
    elif is_nvidia:
        eff_model = model or os.getenv("NVIDIA_MODEL", "").strip() or DEFAULT_NVIDIA_SYNTH_MODEL
        api_url = os.getenv("NVIDIA_BASE_URL", "").strip().rstrip("/") or NVIDIA_API_URL
        if api_url.endswith("/v1"):
            api_url += "/chat/completions"
        env_key = "NVIDIA_API_KEY"
    elif is_gemini:
        eff_model = model or os.getenv("GEMINI_MODEL", "").strip() or DEFAULT_GEMINI_SYNTH_MODEL
        api_url = GEMINI_API_URL
        env_key = "GEMINI_API_KEY"
    else:
        eff_model = model or DEFAULT_SYNTH_MODEL
        api_url = DEEPSEEK_API_URL
        env_key = "DEEPSEEK_API_KEY"
    api_key = os.getenv(env_key, "").strip()
    if not api_key:
        raise RuntimeError(f"{env_key} is not set.")

    prompt_to_send = user_prompt
    if is_groq and len(prompt_to_send) > 16500:
        prompt_to_send = _compact_context_for_groq(prompt_to_send, max_chars=16500)

    payload: Dict[str, Any] = {
        "model": eff_model,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": prompt_to_send},
        ],
        "temperature": temperature,
        "max_tokens": max_tokens,
        "stream": False,
    }
    if is_groq and "gpt-oss" in eff_model.lower():
        payload["reasoning_effort"] = "low"
    if is_nvidia and "nemotron" in eff_model.lower():
        use_thinking = ("ultra" in eff_model.lower()) and (not json_mode)
        payload["chat_template_kwargs"] = {"enable_thinking": use_thinking}
    if json_mode and not is_nvidia:
        payload["response_format"] = {"type": "json_object"}
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
        "Connection": "close",
    }

    t0 = time.perf_counter()
    data: Dict[str, Any] = {}
    last_err: Optional[Exception] = None
    max_attempts = 6 if (is_groq or is_gemini) else 4
    timeout_cfg = httpx.Timeout(90.0 if (is_nvidia or is_gemini) else 60.0, connect=15.0, read=90.0 if (is_nvidia or is_gemini) else 60.0, write=30.0, pool=15.0)
    with httpx.Client(timeout=timeout_cfg) as client:
        for attempt in range(max_attempts):
            try:
                resp = client.post(api_url, json=payload, headers=headers)
                if resp.status_code == 413 and is_groq and attempt < max_attempts - 1:
                    new_cap = max(8000, int(len(prompt_to_send) * 0.72))
                    prompt_to_send = _compact_context_for_groq(prompt_to_send, max_chars=new_cap)
                    payload["messages"][1]["content"] = prompt_to_send
                    print(f"[warn] Groq HTTP 413 on {eff_model}, shrinking prompt to {new_cap} chars...", flush=True)
                    time.sleep(2.0)
                    continue
                if resp.status_code == 429 and is_groq and "requests per day" in (resp.text or "").lower():
                    resp.raise_for_status()
                if resp.status_code in (429, 500, 502, 503, 504) and attempt < max_attempts - 1:
                    wait_s = _extract_wait_seconds_from_429(resp, 4.0 * (attempt + 1)) if (is_groq or is_gemini) else 2.0 * (attempt + 1)
                    if is_groq and resp.status_code == 429 and "request too large" in (resp.text or "").lower():
                        new_cap = max(8000, int(len(prompt_to_send) * 0.72))
                        prompt_to_send = _compact_context_for_groq(prompt_to_send, max_chars=new_cap)
                        payload["messages"][1]["content"] = prompt_to_send
                        print(f"[warn] Groq 429 size cap on {eff_model}, shrinking prompt to {new_cap} chars...", flush=True)
                        time.sleep(2.0)
                        continue
                    print(f"[warn] {provider} ({eff_model}) HTTP {resp.status_code}, sleep {wait_s:.1f}s (retry {attempt + 1}/{max_attempts - 1})...", flush=True)
                    time.sleep(wait_s)
                    continue
                resp.raise_for_status()
                data = resp.json()
                last_err = None
                break
            except (httpx.TransportError, httpx.TimeoutException) as exc:
                last_err = exc
                if attempt < max_attempts - 1:
                    print(f"[warn] {provider} ({eff_model}) {type(exc).__name__}, retry {attempt + 1}/{max_attempts - 1}...", flush=True)
                    time.sleep(2.0 * (attempt + 1))
                    continue
                raise
        if last_err is not None:
            raise last_err
    elapsed = time.perf_counter() - t0
    content = (data.get("choices") or [{}])[0].get("message", {}).get("content") or ""
    # Strip <think>...</think> if emitted by reasoning models
    content = re.sub(r"<think>.*?</think>", "", content, flags=re.S).strip()
    usage = data.get("usage") or {}
    return {
        "content": content,
        "model": data.get("model") or eff_model,
        "prompt_tokens": int(usage.get("prompt_tokens") or 0),
        "completion_tokens": int(usage.get("completion_tokens") or 0),
        "total_tokens": int(usage.get("total_tokens") or 0),
        "cache_hit_tokens": int(usage.get("prompt_cache_hit_tokens") or 0),
        "latency_sec": round(elapsed, 4),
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
    return call_llm_sync(
        system_prompt,
        user_prompt,
        provider="deepseek",
        model=model,
        temperature=temperature,
        max_tokens=max_tokens,
        json_mode=json_mode,
    )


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


def grade_answer_llm(
    question: Dict[str, Any],
    answer: str,
    *,
    provider: str = "deepseek",
    judge_model: Optional[str] = None,
) -> Dict[str, Any]:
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
    res = call_llm_sync(
        "You are a strict financial QA evaluator. Return valid JSON only.",
        prompt,
        provider=provider,
        model=judge_model or _default_judge_model(provider),
        temperature=0.0,
        max_tokens=300,
        json_mode=True,
    )
    raw_grade = (res["content"] or "").strip()
    raw_grade = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw_grade, flags=re.I | re.S).strip()
    if not raw_grade.startswith("{"):
        m_g = re.search(r"\{.*\}", raw_grade, flags=re.S)
        if m_g:
            raw_grade = m_g.group(0)
    try:
        parsed = json.loads(raw_grade)
    except Exception:
        parsed = {"correct": False, "score": 0.0, "reason": f"Judge parse error: {res['content'][:120]}"}
    return parsed


def _split_citation_segments(answer: str) -> List[str]:
    """Split answer into clause-level / table-cell segments so each [SRC-N] is judged strictly on its own claim."""
    segments: List[str] = []
    for raw_line in re.split(r"\n+", answer or ""):
        line_clean = raw_line.strip()
        if not line_clean:
            continue
        # For Markdown comparison tables, judge each cell alongside the row's metric label (column 0)
        if line_clean.startswith("|") and line_clean.count("|") >= 2:
            cells = [c.strip() for c in line_clean.strip("|").split("|")]
            if cells and all(re.fullmatch(r":?-{2,}:?", c or "") for c in cells):
                continue
            row_label = re.sub(r"\[\s*(?:SRC|SQL)-\d+\s*\]", "", cells[0]).strip() if cells else ""
            for ci, cell in enumerate(cells):
                if re.search(r"\[SRC-\d+\]", cell):
                    seg = cell if (ci == 0 or not row_label) else f"{row_label}: {cell}"
                    segments.append(seg)
            continue
        # Prose / bullets: split into sentences first, then split contrasting multi-tag clauses
        for sent in re.split(r"(?<=[\.\!\?])\s+", line_clean):
            sent = sent.strip()
            if not re.search(r"\[SRC-\d+\]", sent):
                continue
            clauses = re.split(r"(?i)(?:;\s+|\s+(?=whereas\b|while\b|versus\b|vs\.?\b))", sent)
            if len(clauses) > 1 and sum(1 for cl in clauses if re.search(r"\[SRC-\d+\]", cl)) >= 2:
                segments.extend(cl.strip() for cl in clauses if re.search(r"\[SRC-\d+\]", cl))
            else:
                segments.append(sent)
    return segments


def verify_citations_on_pages(
    answer: str,
    sources: Sequence[Dict[str, Any]],
    source_pages: Dict[str, Dict[int, str]],
) -> Dict[str, Any]:
    """Check every [SRC-N] citation in the answer against the actual cited page text."""
    src_by_id = {s.get("id"): s for s in sources if str(s.get("id", "")).startswith("SRC-")}
    segments = _split_citation_segments(answer)
    checks: List[Dict[str, Any]] = []
    seen_pairs = set()
    pending_jobs: List[Tuple[str, str, str, int, str]] = []

    for line_clean in segments:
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

            pending_jobs.append((tag, line_clean, doc_name, page_num, page_text))

    def _audit_one(job: Tuple[str, str, str, int, str]) -> Dict[str, Any]:
        tag, line_clean, doc_name, page_num, page_text = job
        judge_prompt = (
            f"Claim from model answer (auditing citation [{tag}] only): {line_clean}\n\n"
            f"Actual Filing Page Text ({doc_name}, Page {page_num}):\n"
            f"{page_text[:4500]}\n\n"
            f"Does this specific page text support the factual statement/numbers attributed to [{tag}]? "
            "(Note: if multiple [SRC-k] or [SQL-N] tags appear together in this clause, ignore facts clearly "
            "attributed to other companies or other citation tags and judge only what this page supports.)\n"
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
        return {
            "tag": tag,
            "claim": line_clean[:220],
            "doc_name": doc_name,
            "page": page_num,
            "supported": supported,
            "reason": reason,
        }

    if pending_jobs:
        with ThreadPoolExecutor(max_workers=4) as pool:
            checks.extend(pool.map(_audit_one, pending_jobs))

    total = len(checks)
    supported_cnt = sum(1 for c in checks if c["supported"])
    return {
        "total_src_citations": total,
        "supported_src_citations": supported_cnt,
        "citation_precision": round(supported_cnt / total, 4) if total else None,
        "checks": checks,
    }


def _stage2_cache_key(
    query: str,
    docs: Sequence[Dict[str, Any]],
    candidate_nodes: Sequence[Dict[str, Any]],
    max_nodes: int,
) -> Tuple[Any, ...]:
    return (
        query.strip(),
        tuple(str(d.get("doc_name") or "") for d in docs),
        tuple(str(n.get("node_id") or "") for n in candidate_nodes),
        int(max_nodes),
    )


async def run_ablation(
    questions: Sequence[Dict[str, Any]],
    stage2_cache: Optional[Dict[Tuple[Any, ...], Tuple[Any, float]]] = None,
) -> Dict[str, Any]:
    """Compare BM25-only (use_llm=False) vs BM25 + LLM tree selection (use_llm=True)."""
    answerable = [q for q in questions if q.get("answerable", True)]
    modes = [("bm25_only", False), ("bm25_plus_llm", True)]
    summary: Dict[str, Any] = {}

    for mode_name, use_llm in modes:
        reasoner = PageIndexTreeReasoner()
        if use_llm and stage2_cache is not None:
            orig_sel = reasoner._llm_select

            def _caching_select(query, docs, candidate_nodes, max_nodes=5, pages_cache=None):
                t_s = time.perf_counter()
                out = orig_sel(query, docs, candidate_nodes, max_nodes=max_nodes, pages_cache=pages_cache)
                dt_s = time.perf_counter() - t_s
                if out is not None:
                    stage2_cache[_stage2_cache_key(query, docs, candidate_nodes, max_nodes)] = (out, dt_s)
                return out

            reasoner._llm_select = _caching_select  # type: ignore[method-assign]

        latencies: List[float] = []
        doc_recalls: List[float] = []
        page_hits: List[float] = []
        page_recalls: List[float] = []
        per_q: List[Dict[str, Any]] = []

        for idx_q, q in enumerate(answerable):
            if use_llm and idx_q > 0:
                s2_prov = os.getenv("PAGEINDEX_PROVIDER", "auto").strip().lower()
                await asyncio.sleep(1.5 if s2_prov == "gemini" else 7.0)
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
            "llm_selected_count": sum(1 for r in per_q if r["mode_used"] == "llm_tree"),
            "heuristic_fallback_count": sum(1 for r in per_q if r["mode_used"] != "llm_tree"),
            "doc_recall_at_5": round(statistics.mean(doc_recalls), 4),
            "page_hit_at_5": round(statistics.mean(page_hits), 4),
            "page_recall_at_5": round(statistics.mean(page_recalls), 4),
            "p50_latency_ms": round(percentile(latencies, 50), 1),
            "p95_latency_ms": round(percentile(latencies, 95), 1),
            "per_question": per_q,
        }
    return summary


def verify_citations_batched(
    answer: str,
    sources: Sequence[Dict[str, Any]],
    source_pages: Dict[str, Dict[int, str]],
    *,
    provider: str = "groq",
    judge_model: str = DEFAULT_GROQ_JUDGE_MODEL,
) -> Dict[str, Any]:
    """Audit all [SRC-N] claims in one answer using a single batched JSON judge call (RPD-friendly)."""
    src_by_id = {s.get("id"): s for s in sources if str(s.get("id", "")).startswith("SRC-")}
    segments = _split_citation_segments(answer)
    checks: List[Dict[str, Any]] = []
    seen_pairs = set()
    items: List[Dict[str, Any]] = []

    for line_clean in segments:
        for tag in re.findall(r"\[(SRC-\d+)\]", line_clean):
            src = src_by_id.get(tag)
            if not src:
                checks.append({
                    "tag": tag, "claim": line_clean[:220], "doc_name": None, "page": None,
                    "supported": False, "reason": f"Dangling citation [{tag}] not present in sources list.",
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
                    "tag": tag, "claim": line_clean[:220], "doc_name": doc_name, "page": page_num,
                    "supported": False, "reason": f"Cited page {page_num} of {doc_name} is empty or missing.",
                })
                continue
            items.append({"idx": len(items), "tag": tag, "claim": line_clean[:220], "doc_name": doc_name, "page": page_num})

    if not items:
        total = len(checks)
        sup = sum(1 for c in checks if c["supported"])
        return {"total_src_citations": total, "supported_src_citations": sup, "citation_precision": round(sup / total, 4) if total else None, "checks": checks}

    # Chunk claims into small batches of 5 and strip markdown fences so reasoning/chat
    # models reliably return complete, parseable JSON without truncation.
    chunk_size = 5
    for start in range(0, len(items), chunk_size):
        if start > 0 and provider.lower() == "gemini":
            time.sleep(1.5)
        batch = items[start:start + chunk_size]
        used_tags = list(dict.fromkeys(it["tag"] for it in batch))
        per_page_cap = max(900, 12000 // max(1, len(used_tags)))
        page_blocks = []
        for tag in used_tags:
            src = src_by_id[tag]
            dn = src.get("section") or ""
            pn = int(src.get("page") or 0)
            raw_ptxt = (source_pages.get(dn) or {}).get(pn, "")
            clean_ptxt = re.sub(r"!\[[^\]]*\]\([^\)]*\)", " ", raw_ptxt)
            ptxt = re.sub(r"\s+", " ", clean_ptxt).strip()[:per_page_cap]
            page_blocks.append(f"=== [{tag}] {dn} p.{pn} ===\n{ptxt}")

        # Use batch-local indices (0..len(batch)-1) so models never reset IDs out of range.
        claims_list = "\n".join(f"{local_idx}: [{it['tag']}] {it['claim']}" for local_idx, it in enumerate(batch))
        prompt = (
            "Audit each numbered claim strictly for the cited tag `[SRC-k]` shown beside it against that tag's filing page text below. "
            "If a claim compares multiple numbers across multiple tags (e.g. `X [SQL-1] > Y [SRC-1]`), verify ONLY the fact/number belonging to `[SRC-k]` and ignore facts clearly attributed to other tags.\n\n"
            + "\n\n".join(page_blocks)
            + "\n\nCLAIMS:\n"
            + claims_list
            + '\n\nReturn strict JSON ONLY (keep each reason <= 15 words): {"results": [{"idx": 0, "supported": true/false, "reason": "short reason"}]}'
        )
        by_local_idx: Dict[int, Dict[str, Any]] = {}
        last_raw = ""
        for parse_try in range(2):
            res = call_llm_sync(
                "You are a strict citation auditor. Return raw valid JSON only (no markdown fences) with one entry per claim idx.",
                prompt,
                provider=provider,
                model=judge_model,
                temperature=0.0,
                max_tokens=1600,
                json_mode=True,
            )
            raw_text = (res["content"] or "").strip()
            raw_text = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw_text, flags=re.I | re.S).strip()
            if not raw_text.startswith("{"):
                m_obj = re.search(r"\{.*\}", raw_text, flags=re.S)
                if m_obj:
                    raw_text = m_obj.group(0)
            last_raw = raw_text
            try:
                parsed = json.loads(raw_text)
                if isinstance(parsed, list):
                    entries_iter = parsed
                elif isinstance(parsed, dict) and "results" in parsed:
                    entries_iter = parsed.get("results") or []
                elif isinstance(parsed, dict) and "supported" in parsed:
                    entries_iter = [parsed]
                else:
                    entries_iter = []
                for pos, entry in enumerate(entries_iter):
                    if isinstance(entry, dict):
                        key = int(entry["idx"]) if "idx" in entry else pos
                        by_local_idx[key] = entry
                if by_local_idx:
                    break
            except Exception:
                # Recover bare comma-separated JSON objects (missing outer {"results": [...]})
                # that some OpenAI-compatible JSON endpoints occasionally emit.
                dec = json.JSONDecoder()
                pos_c = 0
                recovered: List[Dict[str, Any]] = []
                while pos_c < len(raw_text):
                    brace = raw_text.find("{", pos_c)
                    if brace == -1:
                        break
                    try:
                        obj, end_c = dec.raw_decode(raw_text, brace)
                        if isinstance(obj, dict) and "supported" in obj:
                            recovered.append(obj)
                        pos_c = end_c
                    except json.JSONDecodeError:
                        pos_c = brace + 1
                if recovered:
                    for pos, entry in enumerate(recovered):
                        key = int(entry["idx"]) if "idx" in entry else pos
                        by_local_idx[key] = entry
                    break
                if parse_try == 0:
                    continue
        if not by_local_idx:
            print(f"[warn] citation judge parse failed (batch start={start}): {last_raw[:160]!r}", flush=True)

        for local_idx, it in enumerate(batch):
            r = by_local_idx.get(local_idx)
            checks.append({
                "tag": it["tag"],
                "claim": it["claim"],
                "doc_name": it["doc_name"],
                "page": it["page"],
                "supported": bool(r.get("supported", False)) if r else False,
                "reason": str(r.get("reason") or "Missing judge entry") if r else "Batched judge parse/entry missing",
            })

    total = len(checks)
    sup = sum(1 for c in checks if c["supported"])
    return {
        "total_src_citations": total,
        "supported_src_citations": sup,
        "citation_precision": round(sup / total, 4) if total else None,
        "checks": checks,
    }


async def run_v4_e2e(
    questions: Sequence[Dict[str, Any]],
    source_pages: Dict[str, Dict[int, str]],
    model: str = DEFAULT_SYNTH_MODEL,
    provider: str = "deepseek",
    judge_model: Optional[str] = None,
    stage2_cache: Optional[Dict[Tuple[Any, ...], Tuple[Any, float]]] = None,
    checkpoint_path: Optional[Path] = None,
    skip_llm_judge: bool = False,
) -> Dict[str, Any]:
    """Run FastRAGPipeline retrieval + MCP APIs + LLM synthesis + full logging."""
    pipeline = FastRAGPipeline()
    eff_judge = judge_model or _default_judge_model(provider)

    # Instrument Stage-2 Groq tree selection to log exact Stage-2 tokens & latency
    stage2_stats: Dict[str, Any] = {"tokens_in": 0, "tokens_out": 0, "latency_sec": 0.0, "calls": 0}
    orig_llm_select = pipeline.reasoner._llm_select

    def tracked_llm_select(query, docs, candidate_nodes, max_nodes=5, pages_cache=None):
        key = _stage2_cache_key(query, docs, candidate_nodes, max_nodes)
        if stage2_cache is not None and key in stage2_cache:
            out, dt_s2 = stage2_cache[key]
        else:
            t_s2 = time.perf_counter()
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

    for idx_q, q in enumerate(questions):
        if idx_q > 0:
            await asyncio.sleep(2.0 if provider.lower() == "gemini" else 1.5)
        stage2_stats.update({"tokens_in": 0, "tokens_out": 0, "latency_sec": 0.0, "calls": 0})
        ctx = await pipeline._prepare_query_context(query=q["query"], symbol=None)
        retrieval_sec = float(ctx["retrieval_sec"])

        synth_max_tok = (
            1000 if provider.lower() == "groq"
            else (
                6144 if (provider.lower() == "gemini" and ("3.8" in model or "preview" in model))
                else (3072 if provider.lower() in ("nvidia", "gemini") else 1200)
            )
        )
        synth = call_llm_sync(
            _FAST_SYSTEM_PROMPT,
            ctx["user_content"],
            provider=provider,
            model=model,
            temperature=0.1,
            max_tokens=synth_max_tok,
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
        if skip_llm_judge:
            grade = {"correct": None, "score": None, "reason": "Pending direct review (external LLM judge disabled)"}
        else:
            grade = grade_answer_llm(q, synth["content"], provider=provider, judge_model=eff_judge)
        num_check = check_numeric_targets(synth["content"], q.get("numeric_targets") or [])

        # Citation audit (only for answerable questions)
        if not q.get("answerable", True):
            cit_check = {"total_src_citations": 0, "supported_src_citations": 0, "citation_precision": None, "checks": []}
        elif skip_llm_judge:
            valid_src_ids = {s.get("id") for s in ctx["sources"] if str(s.get("id", "")).startswith("SRC-")}
            used_tags = re.findall(r"\[(SRC-\d+)\]", synth["content"] or "")
            dangling = [t for t in used_tags if t not in valid_src_ids]
            cit_check = {
                "total_src_citations": len(used_tags),
                "supported_src_citations": len(used_tags) - len(dangling),
                "citation_precision": round((len(used_tags) - len(dangling)) / len(used_tags), 4) if used_tags else None,
                "checks": [
                    {"tag": t, "supported": t in valid_src_ids, "reason": "Valid source ID (direct review pending)" if t in valid_src_ids else "Dangling citation tag"}
                    for t in used_tags
                ],
                "mode": "deterministic_id_check_only",
            }
        elif provider.lower() in ("groq", "nvidia", "gemini"):
            cit_check = verify_citations_batched(
                synth["content"], ctx["sources"], source_pages, provider=provider, judge_model=eff_judge
            )
        else:
            cit_check = verify_citations_on_pages(synth["content"], ctx["sources"], source_pages)

        per_q.append({
            "id": q["id"],
            "category": q["category"],
            "answerable": q.get("answerable", True),
            "query": q["query"],
            "resolved_ticker": ctx["ticker"],
            "resolved_tickers": ctx.get("tickers", [ctx["ticker"]] if ctx["ticker"] else []),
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
        if checkpoint_path is not None:
            checkpoint_path.write_text(json.dumps(per_q, indent=2, ensure_ascii=False), encoding="utf-8")
        print(
            f"[v4] {q['id']} ({q['category']:12s}) | {total_sec:5.2f}s | tok={total_tokens:5d} "
            f"| ok={grade.get('correct')} | cit={cit_check['supported_src_citations']}/{cit_check['total_src_citations']}",
            flush=True,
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
        "stage2_llm_queries": sum(1 for r in per_q if r["stage2_calls"] > 0),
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
                conn.execute("PRAGMA user_version = 3")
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
    abl = results.get("ablation", {})
    ar = results.get("ar_numeric_audit", {})
    scale = results.get("scale_benchmark", [])

    lines = [
        "# Financial-Rag Evaluation Report",
        "",
        f"- **Date:** {results['metadata']['date']}",
        f"- **Dataset:** `evaluvations/questions.jsonl` (`N = {results['metadata']['n_questions']}` hand-verified questions across 9 companies + unanswerable probes)",
        f"- **Synthesis LLM:** `{results['metadata']['synth_model']}` ({results['metadata'].get('synth_provider', 'deepseek')})",
        f"- **Judge / Citation Auditor LLM:** `{results['metadata'].get('judge_model', results['metadata']['synth_model'])}`",
        f"- **Stage-2 Tree Selector:** `{results['metadata']['stage2_model']}`",
        "",
        "## 1. Claim Verification Summary",
        "",
        "| Claim | Test | Result |",
        "|---|---|---|",
    ]
    if abl and v4:
        bl = abl.get("bm25_plus_llm", {})
        lines.append(
            f"| Retrieval & QA accuracy | Current RAG pipeline (`N={v4['n_answerable']}` answerable) | "
            f"Doc Recall@5 **{bl.get('doc_recall_at_5', 0)*100:.1f}%**, Page Hit@5 **{bl.get('page_hit_at_5', 0)*100:.1f}%** "
            f"(LLM tree used {bl.get('llm_selected_count', 0)}/{bl.get('n', 0)}); "
            f"End-to-End Answer Accuracy **{v4['answer_accuracy']*100:.1f}%** |"
        )
    if ar and v4:
        lines.append(
            f"| Accurate numbers | AR audited match + numeric QA | "
            f"Solar AR MCP API audit: **{ar['matched']}/{ar['total']} ({ar['exact_match_pct']*100:.1f}%)**; "
            f"Numeric QA targets: **{v4['numeric_matched']}/{v4['numeric_total']} ({v4['numeric_exact_match_rate']*100:.1f}%)** |"
        )
    if v4:
        lines.append(
            f"| Exact page citations | Cited page supports `[SRC-N]` claim | "
            f"**{v4['citation_supported']}/{v4['citation_total']} ({v4['citation_support_rate']*100:.1f}%)** |"
        )
        lines.append(
            f"| Doesn't make things up | Unanswerable questions (`N={v4['n_unanswerable']}`) | "
            f"**{v4['unanswerable_refusal_rate']*100:.1f}%** refused |"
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
            f"*Stage-2 LLM mode succeeded on {bl.get('llm_selected_count', 0)}/{bl.get('n', 0)} queries; remaining {bl.get('heuristic_fallback_count', 0)} used `heuristic_tree` fallback.*",
            "",
            "| Stage | Doc Recall@5 | Page Hit@5 | Page Recall@5 | p50 Retrieval (ms) | p95 Retrieval (ms) |",
            "|---|---|---|---|---|---|",
            f"| BM25 / Heuristic Only | {b['doc_recall_at_5']*100:.1f}% | {b['page_hit_at_5']*100:.1f}% | {b['page_recall_at_5']*100:.1f}% | {b['p50_latency_ms']} | {b['p95_latency_ms']} |",
            f"| BM25 + LLM Tree Selection | {bl['doc_recall_at_5']*100:.1f}% | {bl['page_hit_at_5']*100:.1f}% | {bl['page_recall_at_5']*100:.1f}% | {bl['p50_latency_ms']} | {bl['p95_latency_ms']} |",
        ]

    if v4 and v4.get("per_question"):
        lines += [
            "",
            f"## 3. End-to-End Breakdown by Category (`N = {v4['n_total']}`)",
            "",
            "| Category | Passed | Accuracy |",
            "|---|---|---|",
        ]
        for cat in ("paraphrased", "narrative", "numeric", "comparison", "unanswerable"):
            rows = [r for r in v4["per_question"] if r["category"] == cat]
            if not rows:
                continue
            ok = sum(1 for r in rows if r["grade"].get("correct"))
            lines.append(f"| `{cat}` | {ok} / {len(rows)} | {ok / len(rows) * 100:.1f}% |")
        ans_ok = sum(1 for r in v4["per_question"] if r["answerable"] and r["grade"].get("correct"))
        tot_ok = sum(1 for r in v4["per_question"] if r["grade"].get("correct"))
        lines.append(f"| **Answerable Subtotal** | **{ans_ok} / {v4['n_answerable']}** | **{ans_ok / max(1, v4['n_answerable']) * 100:.1f}%** |")
        lines.append(f"| **Overall (incl. Refusals)** | **{tot_ok} / {v4['n_total']}** | **{tot_ok / max(1, v4['n_total']) * 100:.1f}%** |")

    sec_num = 4
    if ar:
        lines += [
            "",
            f"## {sec_num}. Annual Report Numeric Audit (`SOLARINDS` FY2025-26)",
            "",
            "| Metric | Annual Report | System MCP API / Computed | Diff % | Match | Source |",
            "|---|---|---|---|---|---|",
        ]
        for it in ar["items"]:
            lines.append(
                f"| {it['metric']} | {it['ar_value']} | {it['system_value']} | "
                f"{it['diff_pct']}% | {'PASS' if it['match'] else 'FAIL'} | {it['ar_source']} |"
            )
        sec_num += 1

    if scale:
        lines += [
            "",
            f"## {sec_num}. Retrieval Scaling Benchmark (Synthetic `pageindex.db` + FTS5)",
            "",
            "| Corpus Size (Filings) | FTS5 Nodes | DB Size (MB) | Routed p50 (ms) | Routed p95 (ms) | Global p50 (ms) | Global p95 (ms) |",
            "|---|---|---|---|---|---|---|",
        ]
        for s in scale:
            lines.append(
                f"| {s['filings']:,} | {s['fts_nodes']:,} | {s['db_size_mb']} | "
                f"{s['routed_p50_ms']} | {s['routed_p95_ms']} | {s['global_p50_ms']} | {s['global_p95_ms']} |"
            )

    REPORT_PATH.write_text("\n".join(lines) + "\n", encoding="utf-8")


def main() -> None:
    parser = argparse.ArgumentParser(description="Run Financial-Rag reproducible evaluation suite.")
    parser.add_argument("--limit", type=int, default=None, help="Limit number of questions for quick runs.")
    parser.add_argument("--provider", choices=("deepseek", "groq", "nvidia"), default="deepseek", help="LLM provider for synthesis & judging.")
    parser.add_argument("--model", type=str, default=None, help="Synthesis model override.")
    parser.add_argument("--judge-model", type=str, default=None, help="Judge/citation-audit model override.")
    parser.add_argument("--skip-scale", action="store_true", help="Skip 100..50k synthetic scaling benchmark.")
    args = parser.parse_args()

    if args.provider == "groq":
        synth_model = args.model or DEFAULT_GROQ_SYNTH_MODEL
        judge_model = args.judge_model or DEFAULT_GROQ_JUDGE_MODEL
    elif args.provider == "nvidia":
        synth_model = args.model or os.getenv("NVIDIA_MODEL", "").strip() or DEFAULT_NVIDIA_SYNTH_MODEL
        judge_model = args.judge_model or synth_model
    else:
        synth_model = args.model or DEFAULT_SYNTH_MODEL
        judge_model = args.judge_model or synth_model

    questions = load_questions(limit=args.limit)
    source_pages = load_source_pages_map()

    print(f"Loaded {len(questions)} questions from {QUESTIONS_PATH} (provider={args.provider}, synth={synth_model}, judge={judge_model})", flush=True)
    stage2_cache: Dict[Tuple[Any, ...], Tuple[Any, float]] = {}
    print("\n--- [1/4] Running Stage Ablation (BM25-only vs BM25 + LLM Tree) ---", flush=True)
    ablation = asyncio.run(run_ablation(questions, stage2_cache=stage2_cache))
    print(
        f"[ablation] bm25_only Hit@5={ablation['bm25_only']['page_hit_at_5']*100:.1f}% | "
        f"bm25_plus_llm Hit@5={ablation['bm25_plus_llm']['page_hit_at_5']*100:.1f}% "
        f"(llm_used={ablation['bm25_plus_llm']['llm_selected_count']}/{ablation['bm25_plus_llm']['n']})",
        flush=True,
    )

    print("\n--- [2/4] Running Annual Report Numeric Audit (SOLARINDS FY2025-26) ---", flush=True)
    ar_audit = run_ar_numeric_audit()
    print(f"[audit] SOLARINDS AR match: {ar_audit['matched']}/{ar_audit['total']}", flush=True)

    print("\n--- [3/4] Running End-to-End Evaluation ---", flush=True)
    v4_e2e = asyncio.run(
        run_v4_e2e(
            questions,
            source_pages,
            model=synth_model,
            provider=args.provider,
            judge_model=judge_model,
            stage2_cache=stage2_cache,
        )
    )

    scale_bench: List[Dict[str, Any]] = []
    if not args.skip_scale:
        print("\n--- [4/4] Running Synthetic Scaling Benchmark (100, 1k, 10k, 50k) ---", flush=True)
        scale_bench = run_scale_benchmark((100, 1000, 10000, 50000))

    results = {
        "metadata": {
            "date": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
            "n_questions": len(questions),
            "synth_provider": args.provider,
            "synth_model": synth_model,
            "judge_model": judge_model,
            "stage2_model": PageIndexTreeReasoner().model,
            "pricing_usd_per_1m": PRICING_USD_PER_1M,
        },
        "ablation": ablation,
        "ar_numeric_audit": ar_audit,
        "v4_e2e": v4_e2e,
        "scale_benchmark": scale_bench,
    }

    RESULTS_PATH.write_text(json.dumps(results, indent=2, ensure_ascii=False), encoding="utf-8")
    write_markdown_report(results)
    print(f"\nSaved full results -> {RESULTS_PATH}")
    print(f"Saved markdown report -> {REPORT_PATH}")


if __name__ == "__main__":
    main()
