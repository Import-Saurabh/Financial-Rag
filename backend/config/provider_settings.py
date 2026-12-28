"""
Runtime LLM Provider & API Key Settings Store (Admin-configurable, DeepSeek primary).

Persists provider API keys, model slugs, custom base URLs, and primary provider
selection in ``backend/data/provider_settings.json`` and applies them to ``os.environ``
at startup and on every admin save (without requiring a server restart).
"""

from __future__ import annotations

import json
import os
import threading
from pathlib import Path
from typing import Any, Dict, List, Optional

DEFAULT_PRIMARY_PROVIDER = "deepseek"
_SETTINGS_LOCK = threading.Lock()

PROVIDER_SPECS: List[Dict[str, Any]] = [
    {
        "id": "deepseek",
        "name": "DeepSeek",
        "role": "Primary LLM & Local PageIndex",
        "env_var": "DEEPSEEK_API_KEY",
        "model_env": "DEEPSEEK_MODEL",
        "default_model": "deepseek-chat",
        "suggested_models": ["deepseek-chat", "deepseek-reasoner", "deepseek/deepseek-flash"],
        "placeholder": "sk-...",
    },
    {
        "id": "groq",
        "name": "Groq",
        "role": "Ultra-fast Inference & Tree Routing",
        "env_var": "GROQ_API_KEY",
        "model_env": "GROQ_MODEL",
        "default_model": "openai/gpt-oss-120b",
        "suggested_models": ["openai/gpt-oss-120b", "openai/gpt-oss-20b", "llama-3.3-70b-versatile"],
        "placeholder": "gsk_...",
    },
    {
        "id": "openrouter",
        "name": "OpenRouter",
        "role": "Multi-model Gateway & Free Models",
        "env_var": "OPENROUTER_API_KEY",
        "model_env": "OPENROUTER_MODEL",
        "default_model": "openrouter/free",
        "suggested_models": [
            "openrouter/free",
            "deepseek/deepseek-chat",
            "qwen/qwen3-30b-a3b",
            "meta-llama/llama-3.3-70b-instruct:free",
        ],
        "placeholder": "sk-or-v1-...",
    },
    {
        "id": "nvidia",
        "name": "NVIDIA NIM",
        "role": "NVIDIA Hosted NIM Models",
        "env_var": "NVIDIA_API_KEY",
        "model_env": "NVIDIA_MODEL",
        "default_model": "nvidia/nemotron-3.5-lightning-30b-a3b",
        "suggested_models": [
            "nvidia/nemotron-3.5-lightning-30b-a3b",
            "qwen/qwen4-35b-a3b",
            "nvidia/nemotron-3-nano-omni-30b-a3b-reasoning",
            "moonshotai/kimi-k3.1-pro",
        ],
        "placeholder": "nvapi-...",
    },
    {
        "id": "gemini",
        "name": "Google Gemini",
        "role": "1M Context Window Synthesis",
        "env_var": "GEMINI_API_KEY",
        "model_env": "GEMINI_MODEL",
        "default_model": "gemini-flash-latest",
        "suggested_models": ["gemini-flash-latest", "gemini-2.5-flash", "gemini-2.5-pro"],
        "placeholder": "AIza...",
    },
    {
        "id": "pageindex",
        "name": "PageIndex Cloud",
        "role": "Managed Document Tree Indexing",
        "env_var": "PAGEINDEX_API_KEY",
        "model_env": "PAGEINDEX_MODEL",
        "default_model": "deepseek/deepseek-flash",
        "suggested_models": ["deepseek/deepseek-flash", "deepseek/deepseek-chat"],
        "placeholder": "pi_...",
    },
    {
        "id": "custom",
        "name": "Custom / Other (OpenAI-Compatible)",
        "role": "Together, Fireworks, Ollama, Local Proxy, etc.",
        "env_var": "CUSTOM_LLM_API_KEY",
        "model_env": "CUSTOM_LLM_MODEL",
        "base_url_env": "CUSTOM_LLM_BASE_URL",
        "default_model": "",
        "default_base_url": "",
        "suggested_models": [],
        "placeholder": "sk-... (or 'local' for Ollama)",
    },
]

_SPEC_BY_ID: Dict[str, Dict[str, Any]] = {s["id"]: s for s in PROVIDER_SPECS}


def default_settings_path() -> Path:
    return Path(__file__).resolve().parent.parent / "data" / "provider_settings.json"


def _mask_secret(val: str) -> str:
    s = (val or "").strip()
    if not s:
        return ""
    if len(s) <= 8:
        return "•" * len(s)
    return f"{s[:4]}{'•' * min(12, len(s) - 8)}{s[-4:]}"


def load_provider_settings(settings_path: Optional[Path] = None) -> Dict[str, Any]:
    path = settings_path or default_settings_path()
    data: Dict[str, Any] = {"primary_provider": DEFAULT_PRIMARY_PROVIDER, "providers": {}}
    if path.exists():
        try:
            loaded = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                prim = str(loaded.get("primary_provider") or DEFAULT_PRIMARY_PROVIDER).strip().lower()
                if prim not in _SPEC_BY_ID or prim == "pageindex":
                    prim = DEFAULT_PRIMARY_PROVIDER
                data["primary_provider"] = prim
                if isinstance(loaded.get("providers"), dict):
                    data["providers"] = loaded["providers"]
        except Exception:
            pass
    return data


def apply_provider_settings_to_env(settings_path: Optional[Path] = None) -> Dict[str, Any]:
    """Load persisted admin provider settings and mirror non-empty values into ``os.environ``."""
    with _SETTINGS_LOCK:
        data = load_provider_settings(settings_path)

    os.environ["PRIMARY_LLM_PROVIDER"] = data["primary_provider"]
    for spec in PROVIDER_SPECS:
        pid = spec["id"]
        cfg = data["providers"].get(pid) or {}
        if not isinstance(cfg, dict):
            continue
        api_key = str(cfg.get("api_key") or "").strip()
        model = str(cfg.get("model") or "").strip()
        base_url = str(cfg.get("base_url") or "").strip()
        if api_key:
            os.environ[spec["env_var"]] = api_key
        if model and spec.get("model_env"):
            os.environ[spec["model_env"]] = model
        if base_url and spec.get("base_url_env"):
            os.environ[spec["base_url_env"]] = base_url
    return data


def save_provider_settings(
    *,
    primary_provider: Optional[str] = None,
    providers: Optional[Dict[str, Dict[str, Any]]] = None,
    settings_path: Optional[Path] = None,
) -> Dict[str, Any]:
    """Persist provider API keys / models / primary selection and apply live to ``os.environ``."""
    path = settings_path or default_settings_path()
    with _SETTINGS_LOCK:
        data = load_provider_settings(path)

        if primary_provider is not None:
            prim = primary_provider.strip().lower()
            if prim in _SPEC_BY_ID and prim != "pageindex":
                data["primary_provider"] = prim

        if isinstance(providers, dict):
            for pid, incoming in providers.items():
                spec = _SPEC_BY_ID.get(pid)
                if not spec or not isinstance(incoming, dict):
                    continue
                cur = dict(data["providers"].get(pid) or {})

                if incoming.get("clear"):
                    cur.pop("api_key", None)
                    os.environ.pop(spec["env_var"], None)
                elif incoming.get("api_key") is not None:
                    new_key = str(incoming.get("api_key") or "").strip()
                    if new_key:
                        cur["api_key"] = new_key
                        os.environ[spec["env_var"]] = new_key

                if "model" in incoming and incoming["model"] is not None:
                    new_model = str(incoming["model"]).strip()
                    if new_model:
                        cur["model"] = new_model
                        if spec.get("model_env"):
                            os.environ[spec["model_env"]] = new_model
                    else:
                        cur.pop("model", None)
                        if spec.get("model_env"):
                            os.environ.pop(spec["model_env"], None)

                if "base_url" in incoming and incoming["base_url"] is not None and spec.get("base_url_env"):
                    new_url = str(incoming["base_url"]).strip()
                    if new_url:
                        cur["base_url"] = new_url
                        os.environ[spec["base_url_env"]] = new_url
                    else:
                        cur.pop("base_url", None)
                        os.environ.pop(spec["base_url_env"], None)

                if cur:
                    data["providers"][pid] = cur
                else:
                    data["providers"].pop(pid, None)

        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data, indent=2), encoding="utf-8")

    os.environ["PRIMARY_LLM_PROVIDER"] = data["primary_provider"]
    return data


def get_masked_provider_config(
    healthy_ids: Optional[set[str]] = None,
    settings_path: Optional[Path] = None,
) -> Dict[str, Any]:
    """Return UI-safe provider settings (raw API keys are never exposed)."""
    data = apply_provider_settings_to_env(settings_path)
    primary = data.get("primary_provider") or DEFAULT_PRIMARY_PROVIDER
    healthy_set = healthy_ids or set()

    items: List[Dict[str, Any]] = []
    for spec in PROVIDER_SPECS:
        pid = spec["id"]
        saved = data["providers"].get(pid) or {}
        saved_key = str(saved.get("api_key") or "").strip()
        env_key = os.getenv(spec["env_var"], "").strip()
        active_key = saved_key or env_key
        source = "admin" if saved_key else ("env" if env_key else "none")

        model_env = spec.get("model_env", "")
        active_model = str(saved.get("model") or (os.getenv(model_env, "") if model_env else "") or spec["default_model"]).strip()

        base_url_env = spec.get("base_url_env", "")
        active_base_url = str(saved.get("base_url") or (os.getenv(base_url_env, "") if base_url_env else "") or spec.get("default_base_url", "")).strip()

        # Determine if any entry belonging to this provider is healthy
        is_healthy = None
        if active_key and healthy_set:
            if pid == "deepseek":
                is_healthy = "deepseek" in healthy_set
            elif pid == "groq":
                is_healthy = any(h.startswith("groq") for h in healthy_set)
            elif pid == "openrouter":
                is_healthy = any(h.startswith("or-") for h in healthy_set)
            elif pid == "nvidia":
                is_healthy = "nvidia" in healthy_set
            elif pid == "gemini":
                is_healthy = "gemini-flash" in healthy_set
            elif pid == "custom":
                is_healthy = "custom" in healthy_set

        items.append({
            "id": pid,
            "name": spec["name"],
            "role": spec["role"],
            "env_var": spec["env_var"],
            "is_primary": pid == primary,
            "can_be_primary": pid != "pageindex",
            "configured": bool(active_key),
            "source": source,
            "masked_key": _mask_secret(active_key),
            "model": active_model,
            "default_model": spec["default_model"],
            "suggested_models": spec["suggested_models"],
            "has_base_url": bool(spec.get("base_url_env")),
            "base_url": active_base_url,
            "placeholder": spec["placeholder"],
            "healthy": is_healthy,
        })

    return {
        "primary_provider": primary,
        "providers": items,
    }
