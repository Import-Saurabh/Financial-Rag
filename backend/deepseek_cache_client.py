"""
DeepSeek Context Caching & Provider Batch API helpers for cost-optimized
financial document ingestion.

Design principles:
- DeepSeek automatic prefix caching requires a byte-identical leading prefix
  (system instructions + static document context) with variable extraction
  tasks placed strictly at the end.
- Batch API export produces OpenAI/Gemini-compatible JSONL payloads from
  pre-filtered, noise-stripped PDF chunks for offline ~50%-discounted runs.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence

from pypdf import PdfReader

_WHITESPACE_RE = re.compile(r"\s+")
_RUNNING_PAGE_NO_RE = re.compile(
    r"^\s*(?:page\s*\d+(?:\s*of\s*\d+)?|\d+\s*\|?)\s*$",
    re.IGNORECASE | re.MULTILINE,
)


def _clean_page_text(text: str) -> str:
    if not text:
        return ""
    cleaned = _RUNNING_PAGE_NO_RE.sub("", text)
    lines = [_WHITESPACE_RE.sub(" ", ln).strip() for ln in cleaned.splitlines()]
    return "\n".join(ln for ln in lines if ln)

STATIC_FINANCIAL_SYSTEM_PROMPT = (
    "You are a senior institutional financial analyst compiling structured "
    "knowledge base notes from corporate filings and earnings call transcripts. "
    "Preserve exact figures, units (INR crores/lakhs, percentages, bps), fiscal "
    "periods (Q1-Q4, FY), and management guidance without extrapolation. "
    "Return valid JSON only."
)


@dataclass
class CacheUsageStats:
    """Aggregated token & DeepSeek cache-hit telemetry."""

    prompt_tokens: int = 0
    completion_tokens: int = 0
    cache_hit_tokens: int = 0
    cache_miss_tokens: int = 0

    @property
    def cache_hit_rate(self) -> float:
        denom = self.cache_hit_tokens + self.cache_miss_tokens
        if denom <= 0:
            return 0.0
        return round((self.cache_hit_tokens / denom) * 100.0, 1)

    def add(self, other: "CacheUsageStats") -> None:
        self.prompt_tokens += other.prompt_tokens
        self.completion_tokens += other.completion_tokens
        self.cache_hit_tokens += other.cache_hit_tokens
        self.cache_miss_tokens += other.cache_miss_tokens


def extract_cache_usage(usage_payload: Mapping[str, Any]) -> CacheUsageStats:
    """Parse token & prefix-cache hit counts from a DeepSeek/LiteLLM usage dict."""
    prompt_tokens = int(usage_payload.get("prompt_tokens") or 0)
    completion_tokens = int(usage_payload.get("completion_tokens") or 0)
    hit = int(
        usage_payload.get("prompt_cache_hit_tokens")
        or (usage_payload.get("prompt_tokens_details") or {}).get("cached_tokens")
        or 0
    )
    miss = int(
        usage_payload.get("prompt_cache_miss_tokens")
        or max(0, prompt_tokens - hit)
    )
    return CacheUsageStats(
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
        cache_hit_tokens=hit,
        cache_miss_tokens=miss,
    )


def build_deepseek_cached_messages(
    document_text: str,
    task_prompt: str,
    *,
    system_prompt: str = STATIC_FINANCIAL_SYSTEM_PROMPT,
) -> List[Dict[str, str]]:
    """Construct messages ordered for maximum DeepSeek automatic prefix caching.

    The static ``system_prompt`` and ``document_text`` form an immutable leading
    prefix across multiple extraction passes over the same document; only the
    trailing ``task_prompt`` varies.
    """
    return [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": f"Document Context:\n{document_text}"},
        {"role": "user", "content": task_prompt},
    ]


def build_batch_requests_for_pdf(
    pdf_path: Path,
    *,
    symbol: str,
    doc_type: str,
    year: Optional[int],
    model: str = "deepseek/deepseek-v4-flash",
    pages_per_chunk: int = 30,
    tasks: Sequence[str] = (
        "Extract key financial metrics, segment performance, and guidance as JSON.",
        "Extract management commentary, capex plans, risks, and Q&A highlights as JSON.",
    ),
) -> List[Dict[str, Any]]:
    """Build Batch API JSONL request objects for a single PDF.

    Multiple ``tasks`` per chunk share the identical leading prefix so providers
    with automatic prefix caching (e.g. DeepSeek) can cache-hit across tasks,
    while Batch API execution provides ~50% offline token discounting.
    """
    reader = PdfReader(str(pdf_path))
    kept_pages: List[str] = []
    for page in reader.pages:
        cleaned = _clean_page_text(page.extract_text() or "")
        if cleaned:
            kept_pages.append(cleaned)

    if not kept_pages:
        return []

    requests: List[Dict[str, Any]] = []
    year_tag = str(year) if year is not None else "unknown"
    chunk_size = max(1, pages_per_chunk)

    for chunk_idx, start in enumerate(range(0, len(kept_pages), chunk_size), start=1):
        chunk_text = "\n\n".join(kept_pages[start : start + chunk_size])
        for task_idx, task_prompt in enumerate(tasks, start=1):
            custom_id = f"{symbol}__{doc_type}__{year_tag}__c{chunk_idx}__t{task_idx}"
            requests.append(
                {
                    "custom_id": custom_id,
                    "method": "POST",
                    "url": "/v1/chat/completions",
                    "body": {
                        "model": model,
                        "temperature": 0.0,
                        "messages": build_deepseek_cached_messages(
                            chunk_text, task_prompt
                        ),
                    },
                }
            )
    return requests


def write_batch_jsonl(
    requests: Iterable[Mapping[str, Any]], output_path: Path
) -> int:
    """Write batch request dicts to ``output_path`` in JSONL format."""
    output_path.parent.mkdir(parents=True, exist_ok=True)
    count = 0
    with open(output_path, "w", encoding="utf-8") as fh:
        for req in requests:
            fh.write(json.dumps(req, ensure_ascii=False) + "\n")
            count += 1
    return count
