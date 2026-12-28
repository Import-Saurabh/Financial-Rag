import json
import os
import time
from typing import AsyncIterator, List, Optional, Dict, Tuple
from dataclasses import dataclass, field

import httpx
import requests

from config.settings import (
    GROQ_API_KEY,
    GROQ_MAX_TOKENS, GROQ_TEMPERATURE,
)
from rag.pageindex_tree import RetrievedChunk
from utils.logger import get_logger

log = get_logger(__name__)

# ─────────────────────────────────────────────────────────────────────────────
# Validation result cache  (populated by validate_all_providers)
# ─────────────────────────────────────────────────────────────────────────────
_HEALTHY_PROVIDERS: List["ProviderEntry"] = []

# ─────────────────────────────────────────────────────────────────────────────
# API endpoints
# ─────────────────────────────────────────────────────────────────────────────
GROQ_API_URL       = "https://api.groq.com/openai/v1/chat/completions"
OPENROUTER_API_URL = "https://openrouter.ai/api/v1/chat/completions"
GEMINI_API_URL     = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"

# ─────────────────────────────────────────────────────────────────────────────
# Context window budgets (tokens)
# ─────────────────────────────────────────────────────────────────────────────
_MODEL_CTX: Dict[str, int] = {
    # ── Groq ─────────────────────────────────────────────────────────────────
    "openai/gpt-oss-120b":                        5_500,
    "openai/gpt-oss-20b":                         6_000,
    # ── Gemini (direct) ───────────────────────────────────────────────────────
    "gemini-flash-latest":                      200_000,
    "gemini-2.5-flash-lite":                    200_000,
    "gemini-3-flash-preview":                   200_000,
    "gemini-3.5-flash-lite":                    200_000,
    "gemini-2.0-flash":                         200_000,
    "gemini-2.0-flash-lite":                    200_000,
    "gemini-1.5-flash":                         200_000,
    "gemini-1.5-pro":                           200_000,
    # ── OpenRouter — Qwen3 (current, no :free needed for catalogue) ───────────
    "qwen/qwen3-30b-a3b":                        30_000,
    "qwen/qwen3-30b-a3b:free":                   30_000,   # compat
    "qwen/qwen3-8b":                             30_000,
    "qwen/qwen3-8b:free":                        30_000,   # compat
    "qwen/qwen2.5-72b-instruct":                 30_000,
    # ── OpenRouter — Gemini ────────────────────────────────────────────────────
    "google/gemini-2.0-flash-001":              200_000,   # fixed slug
    "google/gemini-2.5-flash-preview":          200_000,
    # ── OpenRouter — Meta Llama (free) ────────────────────────────────────────
    "meta-llama/llama-3.3-70b-instruct:free":    30_000,
    "meta-llama/llama-3.1-8b-instruct:free":     30_000,
    # ── OpenRouter — Mistral (free) ───────────────────────────────────────────
    "mistralai/mistral-7b-instruct:free":        30_000,
    # ── OpenRouter — DeepSeek (free) ─────────────────────────────────────────
    "deepseek/deepseek-r1:free":                 30_000,
    "deepseek/deepseek-chat-v3-0324:free":       30_000,
    # ── DeepSeek (Direct) ────────────────────────────────────────────────────
    "deepseek-chat":                            128_000,
    "deepseek-reasoner":                        128_000,
    "deepseek-v4-flash":                        128_000,
    # ── NVIDIA NIM ───────────────────────────────────────────────────────────
    "nvidia/nemotron-3.5-lightning-30b-a3b":          128_000,
    "qwen/qwen4-35b-a3b":                             128_000,
    "nvidia/nemotron-3-nano-omni-30b-a3b-reasoning":  128_000,
    "moonshotai/kimi-k3.1-pro":                       128_000,
    # ── OpenRouter — Claude via OR (paid — needs key with credits) ────────────
    "anthropic/claude-3-haiku":                  50_000,
    "anthropic/claude-3.5-haiku":               100_000,
    # ── Ollama fallback ───────────────────────────────────────────────────────
    "_ollama_default":                          100_000,
}
_DEFAULT_CTX             = 12_000
_CHARS_PER_TOKEN: float  = 3.5
_GROQ_MAX_PAYLOAD_CHARS  = 130_000
_NO_SYSTEM_ROLE          = {"gemma2-9b-it", "gemma-7b-it"}
_LARGE_CONTEXT_THRESHOLD = 20_000


# ─────────────────────────────────────────────────────────────────────────────
# Provider entry dataclass
# ─────────────────────────────────────────────────────────────────────────────
@dataclass
class ProviderEntry:
    id:           str
    label:        str
    provider:     str
    model:        str
    api_key:      str
    api_url:      str
    context_note: str = ""


# ─────────────────────────────────────────────────────────────────────────────
# Provider catalogue
# ─────────────────────────────────────────────────────────────────────────────
def build_provider_catalogue() -> List[ProviderEntry]:
    """
    Build the full catalogue of configured providers.

    Applies admin-configured runtime keys/models from ``provider_settings.json``
    and keeps the primary configured provider (default: ``deepseek``) first.
    """
    try:
        from config.provider_settings import apply_provider_settings_to_env
        settings_data = apply_provider_settings_to_env()
        primary_provider = (settings_data.get("primary_provider") or "deepseek").strip().lower()
    except Exception:
        primary_provider = os.getenv("PRIMARY_LLM_PROVIDER", "deepseek").strip().lower() or "deepseek"

    cat: List[ProviderEntry] = []

    groq_key      = os.getenv("GROQ_API_KEY", "") or GROQ_API_KEY
    gemini_key    = os.getenv("GEMINI_API_KEY", "")
    or_key        = os.getenv("OPENROUTER_API_KEY", "")
    deepseek_key  = os.getenv("DEEPSEEK_API_KEY", "")
    nvidia_key    = os.getenv("NVIDIA_API_KEY", "")
    custom_key    = os.getenv("CUSTOM_LLM_API_KEY", "")
    custom_url    = os.getenv("CUSTOM_LLM_BASE_URL", "").strip()
    custom_model  = os.getenv("CUSTOM_LLM_MODEL", "").strip()

    # ── DeepSeek Direct (Primary configured default) ─────────────────────────
    if deepseek_key:
        ds_model = os.getenv("DEEPSEEK_MODEL", "").strip() or "deepseek-chat"
        cat.append(
            ProviderEntry(
                id="deepseek", label=f"DeepSeek ({ds_model})",
                provider="deepseek", model=ds_model,
                api_key=deepseek_key, api_url="https://api.deepseek.com/chat/completions",
                context_note="128k ctx (Primary)",
            )
        )

    # ── Groq ─────────────────────────────────────────────────────────────────
    if groq_key:
        groq_primary_model = os.getenv("GROQ_MODEL", "").strip() or "openai/gpt-oss-120b"
        cat.append(
            ProviderEntry(
                id="groq-llama", label=f"Groq - {groq_primary_model}",
                provider="groq", model=groq_primary_model,
                api_key=groq_key, api_url=GROQ_API_URL,
                context_note="128k ctx",
            )
        )
        if groq_primary_model != "openai/gpt-oss-20b":
            cat.append(
                ProviderEntry(
                    id="groq-llama8b", label="Groq - GPT OSS 20B",
                    provider="groq", model="openai/gpt-oss-20b",
                    api_key=groq_key, api_url=GROQ_API_URL,
                    context_note="8k ctx",
                )
            )

    # ── OpenRouter ───────────────────────────────────────────────────────────
    if or_key:
        or_custom_model = os.getenv("OPENROUTER_MODEL", "").strip()
        if or_custom_model and or_custom_model not in ("openrouter/free", "deepseek/deepseek-chat"):
            cat.append(
                ProviderEntry(
                    id="or-custom", label=f"OpenRouter - {or_custom_model}",
                    provider="openrouter", model=or_custom_model,
                    api_key=or_key, api_url=OPENROUTER_API_URL,
                    context_note="OpenRouter",
                )
            )
        cat.append(
            ProviderEntry(
                id="or-free", label="OpenRouter - Auto Free Model",
                provider="openrouter", model="openrouter/free",
                api_key=or_key, api_url=OPENROUTER_API_URL,
                context_note="Auto-routed Free Model",
            )
        )
        cat.append(
            ProviderEntry(
                id="or-nemotron-nano", label="OpenRouter - Nemotron 3 Nano Reasoning (Free)",
                provider="openrouter", model="nvidia/nemotron-3-nano-omni-30b-a3b-reasoning:free",
                api_key=or_key, api_url=OPENROUTER_API_URL,
                context_note="Free / 128k ctx",
            )
        )
        cat.append(
            ProviderEntry(
                id="or-nemotron-lightning", label="OpenRouter - Nemotron 3.5 Lightning (Free)",
                provider="openrouter", model="nvidia/nemotron-3.5-lightning:free",
                api_key=or_key, api_url=OPENROUTER_API_URL,
                context_note="Free / 128k ctx",
            )
        )
        cat.append(
            ProviderEntry(
                id="or-deepseek", label="OpenRouter - DeepSeek Chat",
                provider="openrouter", model="deepseek/deepseek-chat",
                api_key=or_key, api_url=OPENROUTER_API_URL,
                context_note="64k ctx",
            )
        )

    # ── NVIDIA NIM ───────────────────────────────────────────────────────────
    if nvidia_key:
        nv_model = os.getenv("NVIDIA_MODEL", "").strip() or "nvidia/nemotron-3.5-lightning-30b-a3b"
        cat.append(
            ProviderEntry(
                id="nvidia", label=f"NVIDIA NIM - {nv_model}",
                provider="nvidia", model=nv_model,
                api_key=nvidia_key, api_url="https://integrate.api.nvidia.com/v1/chat/completions",
                context_note="128k ctx",
            )
        )

    # ── Gemini Direct ────────────────────────────────────────────────────────
    if gemini_key:
        gemini_model = os.getenv("GEMINI_MODEL", "gemini-flash-latest")
        cat.append(
            ProviderEntry(
                id="gemini-flash", label=f"Gemini ({gemini_model})",
                provider="gemini", model=gemini_model,
                api_key=gemini_key, api_url=GEMINI_API_URL,
                context_note="1M ctx",
            )
        )

    # ── Custom / Other OpenAI-Compatible ─────────────────────────────────────
    if custom_key and custom_url and custom_model:
        endpoint = custom_url.rstrip("/")
        if not endpoint.endswith("/chat/completions"):
            endpoint = f"{endpoint}/chat/completions"
        cat.append(
            ProviderEntry(
                id="custom", label=f"Custom - {custom_model}",
                provider="custom", model=custom_model,
                api_key=custom_key, api_url=endpoint,
                context_note="Custom Endpoint",
            )
        )

    # Ensure primary_provider (default: deepseek) is ordered first
    if primary_provider and cat:
        prim = [e for e in cat if e.provider == primary_provider]
        rest = [e for e in cat if e.provider != primary_provider]
        cat = prim + rest
    return cat




# ─────────────────────────────────────────────────────────────────────────────
# Provider validation
# ─────────────────────────────────────────────────────────────────────────────
def validate_provider(entry: "ProviderEntry") -> Tuple[bool, str]:
    """
    Lightweight health-check for a single provider.

    Strategy per provider type:
      • groq / openrouter  → GET /models (cheap list endpoint)
      • gemini (direct)    → GET /v1beta/models?key=...
      • ollama             → GET /api/tags

    Returns (is_healthy: bool, error_message: str).
    """
    try:
        if entry.provider == "ollama":
            base = entry.api_url.replace("/v1/chat/completions", "")
            r = requests.get(f"{base}/api/tags", timeout=5)
            r.raise_for_status()
            return True, ""

        if entry.provider == "gemini":
            url = "https://generativelanguage.googleapis.com/v1beta/models"
            r = requests.get(url, params={"key": entry.api_key}, timeout=8)
            r.raise_for_status()
            # Verify the specific model slug exists in the response
            names = [m.get("name", "") for m in r.json().get("models", [])]
            if names and not any(entry.model in n for n in names):
                return False, f"Model '{entry.model}' not found in Gemini catalogue"
            return True, ""

        # groq / openrouter / nvidia — expose /models
        if entry.provider == "groq":
            models_url = "https://api.groq.com/openai/v1/models"
        elif entry.provider == "openrouter":
            models_url = "https://openrouter.ai/api/v1/models"
        elif entry.provider == "nvidia":
            models_url = "https://integrate.api.nvidia.com/v1/models"
        else:
            # deepseek / custom — attempt a tiny completion
            return _validate_via_completion(entry)

        headers = {"Authorization": f"Bearer {entry.api_key}"}
        if entry.provider == "openrouter":
            if entry.model == "openrouter/free":
                return True, ""
            headers["HTTP-Referer"] = "https://github.com/Import-Saurabh/FinancialRag"
            headers["X-Title"]      = "FinancialRAG"

        r = requests.get(models_url, headers=headers, timeout=10)
        if r.status_code in (401, 403):
            return False, f"Auth error ({r.status_code}) — check API key"
        r.raise_for_status()

        # For OpenRouter, verify the specific model is available
        if entry.provider == "openrouter":
            ids = [m.get("id", "") for m in r.json().get("data", [])]
            if ids and entry.model not in ids and (entry.model + ":free") not in ids:
                return False, f"Model '{entry.model}' not listed on OpenRouter"

        return True, ""


    except requests.exceptions.Timeout:
        return False, "Timed out during validation"
    except requests.exceptions.ConnectionError as e:
        return False, f"Connection error: {e}"
    except requests.HTTPError as e:
        return False, f"HTTP {e.response.status_code}: {e.response.text[:200]}"
    except Exception as e:
        return False, f"Unexpected error: {e}"


def _validate_via_completion(entry: "ProviderEntry") -> Tuple[bool, str]:
    """Fallback: send a 1-token completion to check the provider is alive."""
    try:
        payload = {
            "model":      entry.model,
            "messages":   [{"role": "user", "content": "hi"}],
            "max_tokens": 1,
        }
        headers = {"Authorization": f"Bearer {entry.api_key}", "Content-Type": "application/json"}
        r = requests.post(entry.api_url, json=payload, headers=headers, timeout=15)
        if r.status_code in (401, 403):
            return False, f"Auth error ({r.status_code})"
        if r.status_code == 404:
            return False, f"Model not found (404)"
        r.raise_for_status()
        return True, ""
    except Exception as e:
        return False, str(e)


def validate_all_providers(catalogue: Optional[List["ProviderEntry"]] = None) -> List["ProviderEntry"]:
    """
    Validate every entry in *catalogue* (or build a fresh one if None).
    Updates the module-level _HEALTHY_PROVIDERS cache and returns healthy list.
    """
    global _HEALTHY_PROVIDERS

    if catalogue is None:
        catalogue = build_provider_catalogue()

    healthy: List[ProviderEntry] = []
    for entry in catalogue:
        ok, err = validate_provider(entry)
        if ok:
            log.info(f"[validate] {entry.id}: OK healthy")
            healthy.append(entry)
        else:
            log.warning(f"[validate] {entry.id}: X unhealthy — {err}")

    _HEALTHY_PROVIDERS = healthy
    log.info(f"[validate] {len(healthy)}/{len(catalogue)} providers healthy")
    return healthy


def get_provider(
    catalogue:   List[ProviderEntry],
    provider_id: Optional[str],
    auto:        bool,
) -> List[ProviderEntry]:
    if not catalogue:
        raise ValueError(
            "No LLM providers available.\n\n"
            "Set at least one in your .env:\n"
            "  GROQ_API_KEY=gsk_...          https://console.groq.com/\n"
            "  DEEPSEEK_API_KEY=sk-...       https://platform.deepseek.com/\n"
            "  OPENROUTER_API_KEY=sk-or-...  https://openrouter.ai/\n"
            "  GEMINI_API_KEY=AIza...        https://aistudio.google.com/app/apikey\n"
        )
    if provider_id:
        req_id = _PROVIDER_ID_ALIASES.get(provider_id.strip().lower(), provider_id.strip())
        matches = [e for e in catalogue if e.id == req_id]
        if not matches:
            valid = ", ".join(e.id for e in catalogue)
            raise ValueError(f"Provider '{provider_id}' not found. Available: {valid}")
        return matches
    return catalogue


# ─────────────────────────────────────────────────────────────────────────────
# Token / size helpers
# ─────────────────────────────────────────────────────────────────────────────
def _estimate_tokens(text: str) -> int:
    return max(1, int(len(text) / _CHARS_PER_TOKEN))


# ─────────────────────────────────────────────────────────────────────────────
# Context trimmer  — unchanged; still used for Groq's tiny free-tier window.
# For large-context providers the synthesis pipeline's PromptBuilder handles
# budget management instead.
# ─────────────────────────────────────────────────────────────────────────────
def _trim_chunks_to_budget(
    chunks:         List[RetrievedChunk],
    system_prompt:  str,
    user_prompt_base: str,
    entry:          ProviderEntry,
) -> List[RetrievedChunk]:
    """
    Simplified trimmer: for large-context providers returns all chunks.
    For Groq free tier applies the original character-budget logic.
    """
    model      = entry.model
    provider   = entry.provider
    ctx_budget = _MODEL_CTX.get(model) or (
        _MODEL_CTX["_ollama_default"] if provider == "ollama" else _DEFAULT_CTX
    )

    if ctx_budget >= _LARGE_CONTEXT_THRESHOLD:
        log.info(
            f"  Large-context provider ({model}: {ctx_budget:,} tok) — "
            f"sending all {len(chunks)} chunks without trimming"
        )
        return chunks

    token_budget     = ctx_budget - GROQ_MAX_TOKENS
    available_tokens = (
        token_budget
        - _estimate_tokens(system_prompt)
        - _estimate_tokens(user_prompt_base)
        - 200
    )
    if available_tokens <= 0:
        return chunks[:3]

    kept = []; used_tok = 0; used_chars = len(system_prompt) + len(user_prompt_base)
    for chunk in chunks:
        ct = _estimate_tokens(chunk.text) + 60
        cc = len(chunk.text) + 250
        if (used_tok + ct) > available_tokens:
            break
        if provider == "groq" and (used_chars + cc) > _GROQ_MAX_PAYLOAD_CHARS:
            break
        kept.append(chunk); used_tok += ct; used_chars += cc

    if len(kept) < len(chunks):
        log.info(f"  Trimmed {len(chunks)} → {len(kept)} chunks ({model})")
    return kept or chunks[:1]


# ─────────────────────────────────────────────────────────────────────────────
# Gemini native call
# ─────────────────────────────────────────────────────────────────────────────
def _call_gemini(system_prompt: str, user_prompt: str,
                 model: str, api_key: str) -> dict:
    url  = GEMINI_API_URL.format(model=model)
    resp = requests.post(
        url,
        json={
            "system_instruction": {"parts": [{"text": system_prompt}]},
            "contents": [{"role": "user", "parts": [{"text": user_prompt}]}],
            "generationConfig": {
                "temperature":     GROQ_TEMPERATURE,
                "maxOutputTokens": GROQ_MAX_TOKENS,
            },
        },
        headers={"Content-Type": "application/json"},
        params={"key": api_key},
        timeout=110,   # Gemini can be slow on first call after idle
    )
    resp.raise_for_status()
    data = resp.json()
    try:
        text = data["candidates"][0]["content"]["parts"][0]["text"]
    except (KeyError, IndexError) as exc:
        raise ValueError(f"Unexpected Gemini response: {data}") from exc
    usage = data.get("usageMetadata", {})
    return {
        "choices": [{"message": {"content": text}}],
        "usage": {
            "prompt_tokens":     usage.get("promptTokenCount", 0),
            "completion_tokens": usage.get("candidatesTokenCount", 0),
            "total_tokens":      usage.get("totalTokenCount", 0),
        },
    }


# ─────────────────────────────────────────────────────────────────────────────
# OpenAI-compatible call
# ─────────────────────────────────────────────────────────────────────────────
def _call_openai_compat(system_prompt: str, user_prompt: str,
                        entry: ProviderEntry) -> dict:
    merge   = entry.model in _NO_SYSTEM_ROLE
    headers = {"Content-Type": "application/json"}
    if entry.api_key:
        headers["Authorization"] = f"Bearer {entry.api_key}"
    if "openrouter" in entry.api_url:
        # These headers are required by OpenRouter — missing them causes 403/429
        headers["HTTP-Referer"] = "https://github.com/Import-Saurabh/FinancialRag"
        headers["X-Title"]      = "FinancialRAG"
    messages = (
        [{"role": "user", "content": f"{system_prompt}\n\n---\n\n{user_prompt}"}]
        if merge else
        [{"role": "system", "content": system_prompt},
         {"role": "user",   "content": user_prompt}]
    )

    # Per-provider timeouts so a single stall doesn't eat the whole 180s budget
    if entry.provider == "groq":
        call_timeout = 55          # Groq is fast; 55s is generous
    elif entry.provider == "openrouter":
        call_timeout = 90          # Free-tier models can be slow
    else:
        call_timeout = 75

    payload = {
        "model":       entry.model,
        "messages":    messages,
        "max_tokens":  GROQ_MAX_TOKENS,
        "temperature": GROQ_TEMPERATURE,
        "stream":      False,      # never stream — we need the full JSON response
    }
    # Qwen3 thinking/reasoning mode is ON by default; it adds 10-40s and extra
    # tokens that blow the context budget — disable it for RAG queries.
    if "qwen3" in entry.model.lower():
        payload["thinking"] = {"type": "disabled"}
    elif entry.provider == "nvidia" or "nemotron" in entry.model.lower():
        payload["chat_template_kwargs"] = {"enable_thinking": False}

    resp = requests.post(
        entry.api_url,
        json=payload,
        headers=headers,
        timeout=call_timeout,
    )
    if not resp.ok:
        # Surface the actual API error message (e.g. wrong model slug gives 404)
        log.warning(
            f"  [{entry.provider}] HTTP {resp.status_code} for {entry.model!r} — "
            f"{resp.text[:400]}"
        )
    resp.raise_for_status()
    return resp.json()


# ─────────────────────────────────────────────────────────────────────────────
# Asynchronous Real-Time Token Streaming (All Providers)
# ─────────────────────────────────────────────────────────────────────────────
_PROVIDER_ID_ALIASES: Dict[str, str] = {
    "gemini": "gemini-flash",
    "groq": "groq-llama",
    "deepseek-chat": "deepseek",
}


def resolve_provider_candidates(provider_id: Optional[str] = None) -> List[ProviderEntry]:
    """
    Resolve ordered ProviderEntry candidates so requested providers run first,
    followed by remaining healthy/configured providers as automatic fallback.
    """
    catalogue = build_provider_catalogue()
    if not catalogue:
        return []

    req_id = _PROVIDER_ID_ALIASES.get((provider_id or "").strip().lower(), (provider_id or "").strip())
    if not req_id or req_id == "auto":
        return catalogue

    primary = [e for e in catalogue if e.id == req_id or e.provider == req_id]
    rest = [e for e in catalogue if e not in primary]
    return primary + rest


async def _stream_gemini(
    system_prompt: str,
    user_prompt: str,
    entry: ProviderEntry,
) -> AsyncIterator[str]:
    """Stream tokens from Gemini API via ?alt=sse."""
    stream_url = f"https://generativelanguage.googleapis.com/v1beta/models/{entry.model}:streamGenerateContent"
    payload = {
        "system_instruction": {"parts": [{"text": system_prompt}]},
        "contents": [{"role": "user", "parts": [{"text": user_prompt}]}],
        "generationConfig": {
            "temperature": GROQ_TEMPERATURE,
            "maxOutputTokens": GROQ_MAX_TOKENS,
        },
    }
    async with httpx.AsyncClient(timeout=httpx.Timeout(120.0, connect=15.0)) as client:
        async with client.stream(
            "POST",
            stream_url,
            params={"alt": "sse", "key": entry.api_key},
            json=payload,
            headers={"Content-Type": "application/json"},
        ) as resp:
            if resp.status_code >= 400:
                body = (await resp.aread()).decode("utf-8", errors="ignore")[:300]
                raise httpx.HTTPStatusError(
                    f"Gemini HTTP {resp.status_code}: {body}",
                    request=resp.request,
                    response=resp,
                )
            async for line in resp.aiter_lines():
                if not line or not line.startswith("data: "):
                    continue
                raw = line[6:].strip()
                if not raw or raw == "[DONE]":
                    continue
                chunk = json.loads(raw)
                parts = (
                    chunk.get("candidates", [{}])[0]
                    .get("content", {})
                    .get("parts", [])
                )
                for p in parts:
                    txt = p.get("text", "")
                    if txt:
                        yield txt


async def _stream_openai_compat(
    system_prompt: str,
    user_prompt: str,
    entry: ProviderEntry,
) -> AsyncIterator[str]:
    """Stream tokens from OpenAI-compatible SSE endpoints (Groq, DeepSeek, OpenRouter, Ollama)."""
    merge = entry.model in _NO_SYSTEM_ROLE
    headers = {"Content-Type": "application/json"}
    if entry.api_key:
        headers["Authorization"] = f"Bearer {entry.api_key}"
    if "openrouter" in entry.api_url:
        headers["HTTP-Referer"] = "https://github.com/Import-Saurabh/FinancialRag"
        headers["X-Title"] = "FinancialRAG"

    messages = (
        [{"role": "user", "content": f"{system_prompt}\n\n---\n\n{user_prompt}"}]
        if merge
        else [{"role": "system", "content": system_prompt}, {"role": "user", "content": user_prompt}]
    )
    payload: Dict[str, object] = {
        "model": entry.model,
        "messages": messages,
        "max_tokens": GROQ_MAX_TOKENS,
        "temperature": GROQ_TEMPERATURE,
        "stream": True,
    }
    if "qwen3" in entry.model.lower():
        payload["thinking"] = {"type": "disabled"}
    elif entry.provider == "nvidia" or "nemotron" in entry.model.lower():
        payload["chat_template_kwargs"] = {"enable_thinking": False}

    timeout_sec = 45.0 if entry.provider == "groq" else (30.0 if entry.provider == "nvidia" else 90.0)
    async with httpx.AsyncClient(timeout=httpx.Timeout(timeout_sec, connect=15.0)) as client:
        async with client.stream("POST", entry.api_url, json=payload, headers=headers) as resp:
            if resp.status_code >= 400:
                body = (await resp.aread()).decode("utf-8", errors="ignore")[:300]
                raise httpx.HTTPStatusError(
                    f"{entry.provider} HTTP {resp.status_code}: {body}",
                    request=resp.request,
                    response=resp,
                )
            async for line in resp.aiter_lines():
                if not line or not line.startswith("data: "):
                    continue
                raw = line[6:].strip()
                if raw == "[DONE]":
                    break
                chunk = json.loads(raw)
                choices = chunk.get("choices") or []
                if not choices:
                    continue
                delta = choices[0].get("delta") or {}
                # Never stream internal chain-of-thought (`reasoning` / `reasoning_content`) to user
                txt = delta.get("content") or ""
                if txt:
                    yield txt


async def _filter_think_blocks(gen: AsyncIterator[str]) -> AsyncIterator[str]:
    """Strip inline <think>...</think> blocks cleanly across chunk boundaries."""
    in_think = False
    buf = ""
    async for chunk in gen:
        buf += chunk
        while buf:
            if in_think:
                end_idx = buf.find("</think>")
                if end_idx == -1:
                    # Keep short tail in case '</think>' splits across chunks
                    buf = buf[-8:] if len(buf) > 8 else buf
                    break
                buf = buf[end_idx + 8 :]
                in_think = False
            else:
                start_idx = buf.find("<think>")
                if start_idx == -1:
                    # Flush safe prefix, keep potential partial '<think>' tag suffix
                    safe_len = max(0, len(buf) - 7)
                    if safe_len > 0:
                        yield buf[:safe_len]
                        buf = buf[safe_len:]
                    break
                if start_idx > 0:
                    yield buf[:start_idx]
                buf = buf[start_idx + 7 :]
                in_think = True
    if not in_think and buf:
        yield buf


async def stream_provider_tokens(
    system_prompt: str,
    user_prompt: str,
    provider_id: Optional[str] = None,
) -> AsyncIterator[Tuple[str, ProviderEntry]]:
    """
    Yield (text_delta, provider_entry) tokens live as the LLM generates them.
    If the primary provider fails before emitting its first token, automatically
    fails over to the next configured provider in the catalogue.
    """
    entries = resolve_provider_candidates(provider_id)
    if not entries:
        raise ValueError("No LLM providers configured in environment.")

    last_err: Optional[Exception] = None
    for entry in entries:
        emitted_any = False
        try:
            if entry.provider == "gemini":
                gen = _stream_gemini(system_prompt, user_prompt, entry)
            else:
                gen = _stream_openai_compat(system_prompt, user_prompt, entry)

            async for token in _filter_think_blocks(gen):
                emitted_any = True
                yield token, entry

            if emitted_any:
                return
        except Exception as exc:
            last_err = exc
            log.warning(f"[rag_engine] Streaming provider {entry.id} failed (emitted={emitted_any}): {exc}")
            if emitted_any:
                # Stream already started to client — stop cleanly rather than mixing providers mid-answer
                return
            continue

    raise RuntimeError(f"All streaming providers failed. Last error: {last_err}")


# ─────────────────────────────────────────────────────────────────────────────
# Retry wrapper
# ─────────────────────────────────────────────────────────────────────────────
def _call_with_retry(system_prompt: str, user_prompt: str,
                     entry: ProviderEntry, max_retries: int = 3) -> dict:
    """
    Retry policy (revised):
      • 429 (rate-limit)  → back off and retry (max 2 retries, short delays)
      • 404/400/401/403   → fail immediately, no retry (bad key / wrong model)
      • Timeout           → retry once with no delay (transient network blip)
      • Any other error   → fail immediately
    The old policy (4 retries × up to 60s sleep) could burn 110s in sleeps alone,
    easily triggering the 180s client timeout before the LLM even responds.
    """
    # Short delays only for 429 — don't spend minutes waiting on a free-tier cap
    rate_limit_delays = [10, 20]; last_exc = None
    timeout_retries   = 1
    timeouts_seen     = 0

    for attempt in range(max_retries):
        try:
            if entry.provider == "gemini":
                return _call_gemini(system_prompt, user_prompt, entry.model, entry.api_key)
            return _call_openai_compat(system_prompt, user_prompt, entry)

        except requests.exceptions.Timeout as e:
            last_exc = e
            timeouts_seen += 1
            if timeouts_seen <= timeout_retries:
                log.warning(
                    f"  Timeout on {entry.model} (attempt {attempt+1}), retrying once..."
                )
                continue          # immediate retry — no sleep
            raise                 # second timeout: give up on this provider

        except requests.HTTPError as e:
            status   = e.response.status_code
            last_exc = e
            if status == 429 and attempt < len(rate_limit_delays):
                wait = rate_limit_delays[attempt]
                log.warning(
                    f"  429 rate-limit on {entry.model} "
                    f"(attempt {attempt+1}/{max_retries}), retry in {wait}s"
                )
                time.sleep(wait)
            else:
                # 404 = wrong model slug, 401/403 = bad key, 5xx = server error
                # None of these benefit from sleeping — fail fast so the caller
                # can move to the next provider.
                raise

    raise last_exc


# ─────────────────────────────────────────────────────────────────────────────
# RAGResponse
# ─────────────────────────────────────────────────────────────────────────────
@dataclass
class RAGResponse:
    answer:        str
    model_used:    str
    chunks_used:   int
    sources:       List[dict]
    tokens_used:   int
    latency_sec:   float
    # [SYNTHESIS] extra diagnostics (zero when legacy path is used)
    sql_rows:      int  = 0
    insights:      int  = 0
    pipeline_mode: str  = "vector_only"
    charts:        List[dict] = field(default_factory=list)
    citations:     int  = 0


# ─────────────────────────────────────────────────────────────────────────────
# Legacy prompt builders (kept intact; used when synthesis pipeline degrades)
# ─────────────────────────────────────────────────────────────────────────────

_FINANCIAL_STATEMENT_RULES = """\
FINANCIAL STATEMENT RETRIEVAL RULES (apply to every query):
A. EXACT METRIC MATCHING: If the user asks for EBIT but only EBITDA is in the context,
   flag this explicitly.  Never silently substitute one metric for another.
B. BALANCE SHEET: Look for pages titled "Balance Sheet" or "Consolidated Balance Sheet".
C. CASH FLOW STATEMENT: Look for "Statement of Cash Flows".
   Free cash flow = OCF − capex.
D. EPS NOTE: In Indian annual reports EPS is disclosed under "Earnings Per Share" (Ind AS 33).
E. RATIOS: ROCE = EBIT / Capital Employed.  ROE = PAT / Avg Shareholders Equity.
   Show numerator and denominator before computing the ratio."""

ANNUAL_SYSTEM_PROMPT = """\
You are a senior equity research analyst specialising in Indian listed companies.

YOUR RULES:
1. RECENCY FIRST: Always lead with the most recent fiscal year available.
2. USE ONLY CONTEXT: Do not use prior knowledge.
3. SHOW YOUR MATH: Write formula and numbers for every growth/trend calculation.
4. CURRENCY: State amounts exactly as shown in source (Crore / Lakh / Million).
5. CITE EVERY NUMBER: After each data point write [FY<year>, AR, Page <n>].
6. FLAG GAPS — ONLY FOR EXPLICITLY REQUESTED YEARS.
7. NO HALLUCINATION.
8. HUMAN-LIKE TONE: Ensure your response is highly conversational, natural, and human-like in tone. Do not sound robotic.

""" + _FINANCIAL_STATEMENT_RULES

CONCALL_SYSTEM_PROMPT = """\
You are a senior buy-side equity analyst reviewing earnings call transcripts.

YOUR RULES:
1. RECENCY FIRST: Lead with the most recent concall.
2. FORWARD-LOOKING PRIORITY: Prioritise guidance / outlook phrases.
3. QUOTE ACCURATELY: Name the speaker and their role.
4. FLAG GAPS — ONLY FOR EXPLICITLY REQUESTED YEARS.
5. USE ONLY CONTEXT.
6. HUMAN-LIKE TONE: Ensure your response is highly conversational, natural, and human-like in tone. Do not sound robotic."""

COMBINED_SYSTEM_PROMPT = """\
You are a senior equity research analyst with access to both annual reports
and earnings call transcripts for an Indian listed company.

YOUR RULES:
1. RECENCY FIRST.
2. CROSS-SOURCE SYNTHESIS: Label each source [Annual Report] or [Concall].
3. SHOW MATH: For any YOY growth write (new − old) / old × 100.
4. TABLES FOR TRENDS: Multi-year comparisons MUST be in a Markdown table.
5. CITE SOURCES: [FY<year>, AR/CC, Page <n>] after each data point.
6. FLAG MISSING DATA — ONLY FOR EXPLICITLY REQUESTED YEARS.
7. NO HALLUCINATION.
8. HUMAN-LIKE TONE: Ensure your response is highly conversational, natural, and human-like in tone. Do not sound robotic.

""" + _FINANCIAL_STATEMENT_RULES


def _build_context_legacy(chunks: List[RetrievedChunk]) -> str:
    def sort_key(c):
        yr  = getattr(c, "year", 0)
        typ = 0 if getattr(c, "doc_type", "") == "annual_report" else 1
        return (-yr, typ)
    sep   = "\n\n" + "─" * 60 + "\n\n"
    parts = []
    for i, chunk in enumerate(sorted(chunks, key=sort_key), 1):
        doc_label = "Annual Report" if getattr(chunk, "doc_type", "") == "annual_report" else "Concall Transcript"
        section   = (getattr(chunk, "section", "") or getattr(chunk, "speaker", "") or "")[:60]
        tag = (
            f"[Source {i} | {getattr(chunk, 'symbol', '')} | {doc_label} | "
            f"FY{getattr(chunk, 'year', '')} | {section} | Page {getattr(chunk, 'page_start', '')}]"
        )
        parts.append(f"{tag}\n{chunk.text.strip()}")
    return sep.join(parts)


def _build_user_prompt_legacy(
    query: str, context: str, doc_type: str,
    resolved_years: Optional[List[int]] = None,
    explicit_years: Optional[List[int]] = None,
) -> str:
    year_note = (
        f"\n\nDATA SEARCHED: FY{'/'.join(str(y) for y in resolved_years)} documents."
        if resolved_years else ""
    )
    if explicit_years:
        gap_note = (
            f"\n\nGAP FLAG INSTRUCTION: Emit ⚠ ONLY for "
            f"FY{'/'.join(str(y) for y in explicit_years)} if data is missing."
        )
    else:
        gap_note = (
            "\n\nGAP FLAG INSTRUCTION: User did NOT specify years. "
            "Do NOT emit ⚠ gap flags."
        )
    q_lower = query.lower()
    intent  = (
        "\n\nINTENT NOTE: FORWARD-LOOKING query. Prioritise guidance/outlook chunks."
        if any(kw in q_lower for kw in ["outlook", "guidance", "expect", "h1", "h2",
                                         "demand environment", "going forward", "forecast"])
        else ""
    )
    return (
        f"CONTEXT FROM FINANCIAL DOCUMENTS (most recent first):\n"
        f"{'='*60}\n{context}\n{'='*60}"
        f"{year_note}{gap_note}{intent}\n\n"
        f"QUESTION: {query}\n\n"
        f"INSTRUCTIONS:\n"
        f"- Answer using ONLY the context above.\n"
        f"- Lead with the most recent year's data.\n"
        f"- Show calculations explicitly for any growth/trend figures.\n"
        f"- Use a table if comparing across multiple years.\n"
    )


# ─────────────────────────────────────────────────────────────────────────────
# Source list builder — prefers SQL-derived sources over mismatched vector chunks
# ─────────────────────────────────────────────────────────────────────────────
def _build_sources_list(
    chunks: List[RetrievedChunk],
    symbol: Optional[str] = None,
    has_sql: bool = False,
) -> List[dict]:
    """
    Build a deduplicated sources list.

    Priority order:
      1. SQL-derived source (from MCP financial summary when available)
      2. Vector chunks that match the resolved symbol
      3. Remaining vector chunks (only if nothing else matched)

    This prevents the user seeing "APOLLO Concall FY2026" when querying HAL.
    """
    sources: List[dict] = []
    seen = set()  # (symbol, year, doc_type, section, page) dedup key

    resolved_sym = (symbol or "").upper().strip()

    if has_sql and resolved_sym:
        sources.append({
            "symbol": resolved_sym,
            "year": "",
            "doc_type": "sql_data",
            "section": "Structured Database (MCP)",
            "page": "",
            "score": 1.0,
        })

    # --- 2. Vector chunks (prefer matching symbol) ---
    matching_chunks = []
    other_chunks = []
    for c in chunks:
        c_sym = (getattr(c, "symbol", "") or "").upper()
        if resolved_sym and c_sym == resolved_sym:
            matching_chunks.append(c)
        else:
            other_chunks.append(c)

    from urllib.parse import quote as _url_quote

    def _chunk_to_source_dict(c: RetrievedChunk) -> dict:
        full_sec = getattr(c, "section", "") or ""
        pg = getattr(c, "page_start", "") or 1
        file_name = f"{full_sec}.pdf" if full_sec and not full_sec.endswith(".pdf") else (full_sec or "Document.pdf")
        doc_id = getattr(c, "doc_id", "") or ""
        total_pages = int(getattr(c, "total_pages", 0) or 0)
        img_qs = f"section={_url_quote(full_sec)}&page={pg}"
        if doc_id:
            img_qs += f"&doc_id={_url_quote(doc_id)}"
        return {
            "doc_id":         doc_id,
            "symbol":         getattr(c, "symbol", ""),
            "year":           getattr(c, "year", ""),
            "doc_type":       getattr(c, "doc_type", ""),
            "section":        full_sec[:80],
            "file_name":      file_name,
            "heading":        getattr(c, "heading", "") or "",
            "page":           pg,
            "total_pages":    total_pages,
            "pdf_url":        f"/api/documents/view?name={_url_quote(file_name)}",
            "page_image_url": f"/api/documents/page-image?{img_qs}",
            "score":          round(getattr(c, "importance_score", 0.0), 4),
        }

    # Add matching symbol chunks first
    for c in matching_chunks:
        sym = getattr(c, "symbol", "").upper()
        yr = getattr(c, "year", 0)
        dt = getattr(c, "doc_type", "")
        sec = getattr(c, "section", "")[:80]
        pg = getattr(c, "page_start", "")
        key = (sym, yr, dt, sec, pg)
        if key not in seen:
            seen.add(key)
            sources.append(_chunk_to_source_dict(c))

    # Only add non-matching chunks if we have ZERO sources at all (complete fallback)
    if not sources:
        for c in other_chunks:
            sym = getattr(c, "symbol", "").upper()
            yr = getattr(c, "year", 0)
            dt = getattr(c, "doc_type", "")
            sec = getattr(c, "section", "")[:80]
            pg = getattr(c, "page_start", "")
            key = (sym, yr, dt, sec, pg)
            if key not in seen:
                seen.add(key)
                sources.append(_chunk_to_source_dict(c))

    return sources

import re as _re_module

def _count_citations(answer_text: str, sources: list) -> int:
    """Count unique citations from sources list and inline tags."""
    sql_tags = set(_re_module.findall(r'\[SQL-\d+\]', answer_text))
    src_tags = set(_re_module.findall(r'\[SRC-\d+\]', answer_text))
    inline_count = len(sql_tags) + len(src_tags)
    return max(len(sources), inline_count)


def _fetch_mcp_sql_fallback(query: str, symbol: Optional[str]) -> tuple[str, Optional[str]]:
    """Fetch structured financial data via MCP-backed tools without AtomicDecomposer."""
    eff_symbol = symbol.upper().strip() if symbol else None
    if not eff_symbol:
        try:
            from agent.entity_registry import resolve_entity
            resolved = resolve_entity(query)
            if resolved:
                eff_symbol = resolved[0].upper()
        except Exception:
            pass
    if not eff_symbol:
        return "", None
    try:
        from agent.tools import get_financial_data
        out = str(get_financial_data.invoke({"symbols": [eff_symbol], "metric_query": query}))
        if out.strip() and "No structured financial data" not in out and "Error retrieving" not in out:
            return out.strip(), eff_symbol
    except Exception as exc:
        log.warning(f"[rag_engine] MCP fallback fetch failed: {exc}")
    return "", eff_symbol


# ─────────────────────────────────────────────────────────────────────────────
# Main entry point (MCP + PageIndex fallback path)
# ─────────────────────────────────────────────────────────────────────────────
def generate_answer(
    query:          str,
    chunks:         List[RetrievedChunk],
    doc_type:       str = "annual_report",
    api_key:        Optional[str]       = None,   # legacy compat
    resolved_years: Optional[List[int]] = None,
    explicit_years: Optional[List[int]] = None,
    years:          Optional[List[int]] = None,   # legacy alias
    provider_id:    Optional[str]       = None,
    auto:           bool                = False,
    symbol:         Optional[str]       = None,
) -> RAGResponse:
    """
    Generate a cited answer using MCP structured financials + PageIndex chunks.
    """
    if resolved_years is None and years is not None:
        resolved_years = years
    catalogue = build_provider_catalogue()
    entries   = get_provider(catalogue, provider_id, auto)
    t0        = time.time()
    last_err  = None

    sql_context, eff_symbol = _fetch_mcp_sql_fallback(query, symbol)

    if not chunks and not sql_context:
        return RAGResponse(
            answer=(
                "No relevant documents found for this query.\n"
                "Possible reasons:\n"
                "  • Documents for the requested years not ingested\n"
                "  • Run: python ingest.py --symbol <SYMBOL>\n"
                "  • Try --year-range to broaden the search"
            ),
            model_used="none", chunks_used=0,
            sources=[], tokens_used=0, latency_sec=0.0,
        )

    for entry in entries:
        log.info(f"  → {entry.label}")

        system_prompt = {
            "annual_report": ANNUAL_SYSTEM_PROMPT,
            "concall":       CONCALL_SYSTEM_PROMPT,
        }.get(doc_type, COMBINED_SYSTEM_PROMPT)

        safe_chunks = _trim_chunks_to_budget(
            chunks, system_prompt,
            _build_user_prompt_legacy(query, sql_context, doc_type, resolved_years, explicit_years),
            entry,
        )
        doc_context = _build_context_legacy(safe_chunks)
        combined_parts = []
        if sql_context:
            combined_parts.append(f"=== AUDITED FINANCIAL DATA (SQL / MCP) ===\n{sql_context}")
        if doc_context:
            combined_parts.append(doc_context)
        context = "\n\n".join(combined_parts)
        user_prompt = _build_user_prompt_legacy(
            query, context, doc_type, resolved_years, explicit_years,
        )
        pipeline_mode = "mcp_fallback" if sql_context else "vector_only"
        sql_rows      = 1 if sql_context else 0

        # ── LLM call ──────────────────────────────────────────────────────────
        try:
            result  = _call_with_retry(system_prompt, user_prompt, entry)
            latency = time.time() - t0
            choice  = result.get("choices", [{}])[0]
            msg     = choice.get("message", {})
            answer  = msg.get("content") or msg.get("reasoning") or ""
            usage   = result.get("usage", {})

            log.info(
                f"  LLM OK [{entry.label}]: "
                f"{usage.get('completion_tokens', 0)} tokens | "
                f"{latency:.1f}s | {len(safe_chunks)}/{len(chunks)} chunks"
            )

            sources_list = _build_sources_list(safe_chunks, eff_symbol, has_sql=bool(sql_context))
            resp_obj = RAGResponse(
                answer        = answer,
                model_used    = entry.label,
                chunks_used   = len(safe_chunks),
                sources       = sources_list,
                tokens_used   = usage.get("total_tokens", 0),
                latency_sec   = round(latency, 2),
                sql_rows      = sql_rows,
                insights      = 0,
                pipeline_mode = pipeline_mode,
                charts        = [],
                citations     = _count_citations(answer, sources_list),
            )
            return resp_obj


        except (requests.HTTPError, Exception) as e:
            status  = getattr(getattr(e, "response", None), "status_code", "ERR")
            is_last = (entry == entries[-1])
            log.warning(
                f"  {entry.label} → HTTP {status} | "
                f"{'all providers exhausted' if is_last else 'trying next'}"
            )
            last_err = e

    raise RuntimeError(
        f"All selected providers failed. Last error: {last_err}\n\n"
        "Quick fixes:\n"
        "  • Best option: add OPENROUTER_API_KEY and use Qwen3-30B (free, 131k ctx)\n"
        "      https://openrouter.ai/ → pick 'or-qwen30b'\n"
        "  • Local Ollama: ollama serve && ollama pull qwen2.5:7b\n"
        "  • Groq free tier: wait ~60s then retry\n"
    )
