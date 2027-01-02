import os
from pathlib import Path


# ─────────────────────────────────────────────
# Load .env file automatically
# ─────────────────────────────────────────────
def _load_dotenv():
    env_path = next((p for p in [Path(__file__).resolve().parent.parent.parent / ".env", Path(__file__).resolve().parent.parent / ".env"] if p.exists()), Path(__file__).resolve().parent.parent / ".env")
    if not env_path.exists():
        return
    with open(env_path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            if line.lower().startswith("export "):
                line = line[7:].strip()
            if "=" not in line:
                continue
            key, _, value = line.partition("=")
            key   = key.strip()
            value = value.strip().strip('"').strip("'")
            if key and key not in os.environ:
                os.environ[key] = value

_load_dotenv()


# ─────────────────────────────────────────────
# Paths (local only — no more SQLite, no more screener_docs)
# ─────────────────────────────────────────────
BASE_DIR = Path(__file__).resolve().parent.parent
LOG_DIR  = BASE_DIR / "logs"


# ─────────────────────────────────────────────
# MySQL  (metadata store: companies, documents, chunks, ingestion_log)
# ─────────────────────────────────────────────
DB_HOST     = os.getenv("DB_HOST",     "127.0.0.1")
DB_PORT     = int(os.getenv("DB_PORT", "3307"))
DB_NAME     = os.getenv("DB_NAME",     "ai_hedge_fund")
DB_USER     = os.getenv("DB_USER",     "quant_user")
DB_PASSWORD = os.getenv("DB_PASSWORD", "quant_password")
DB_POOL_SIZE = int(os.getenv("DB_POOL_SIZE", "5"))

# Separate MySQL User Database (auth, sessions, chat history, watchlists, WhatsApp quotas)
USER_DB_HOST      = os.getenv("USER_DB_HOST",      DB_HOST)
USER_DB_PORT      = int(os.getenv("USER_DB_PORT",  str(DB_PORT)))
USER_DB_NAME      = os.getenv("USER_DB_NAME",      "nifty_rag_users")
USER_DB_USER      = os.getenv("USER_DB_USER",      DB_USER)
USER_DB_PASSWORD  = os.getenv("USER_DB_PASSWORD",  DB_PASSWORD)
USER_DB_POOL_SIZE = int(os.getenv("USER_DB_POOL_SIZE", "5"))


# ─────────────────────────────────────────────
# MinIO  (PDF source — annual reports + concalls)
# ─────────────────────────────────────────────
# Bucket key layout (mirrors old screener_docs/ tree):
#   {SYMBOL}/{doc_type}/{year}/{filename}.pdf
#   e.g.  RELIANCE/annual_report/2024/reliance_ar_2024.pdf
MINIO_ENDPOINT   = os.getenv("MINIO_ENDPOINT",   "localhost:9000")
MINIO_ACCESS_KEY = os.getenv("MINIO_ACCESS_KEY", "minioadmin")
MINIO_SECRET_KEY = os.getenv("MINIO_SECRET_KEY", "minioadmin")
MINIO_SECURE     = os.getenv("MINIO_SECURE",     "false").lower() == "true"
MINIO_BUCKET     = os.getenv("MINIO_BUCKET",     "quant-docs")


# ─────────────────────────────────────────────
# Quant / Financials Lambda API Base URL
# ─────────────────────────────────────────────
FINRAG_API_BASE = os.getenv(
    "FINRAG_API_BASE",
    "https://zhwbvtkibdyhjy42gubo3qbsxq0pifuv.lambda-url.ap-south-1.on.aws"
)




# ─────────────────────────────────────────────
# Groq
# ─────────────────────────────────────────────
GROQ_API_KEY        = os.getenv("GROQ_API_KEY", "")
GROQ_MODEL          = "openai/gpt-oss-20b"
GROQ_FALLBACK_MODEL = "openai/gpt-oss-20b"
GROQ_MAX_TOKENS     = 3000
GROQ_TEMPERATURE    = 0.1



# ─────────────────────────────────────────────
# Chunking
# ─────────────────────────────────────────────
ANNUAL_REPORT = {
    "chunk_size":            512,
    "chunk_overlap":          64,
    "table_row_group":         8,
    "inject_section_header": True,
}

CONCALL = {
    "chunk_size":              1024,
    "chunk_overlap":            128,
    "respect_speaker_turns":   True,
    "inject_speaker_label":    True,
}


# ─────────────────────────────────────────────
# Retrieval
# ─────────────────────────────────────────────
ANNUAL_RETRIEVAL = {
    "top_k_vector": 30,
    "top_k_bm25":   10,
    "top_k_rerank": 15,
    "search_type":  "hybrid",
}

CONCALL_RETRIEVAL = {
    "top_k_vector": 25,
    "top_k_rerank":  8,
    "search_type":  "hybrid",
}

# Metadata boost/penalty weights applied post-retrieval (retriever.py)
RETRIEVAL_BOOSTS = {
    "importance_weight":     0.12,   # scale importance_score [0,1] into fused score
    "management_boost":      0.06,
    "qa_section_boost":      0.05,
    "forward_looking_boost": 0.04,
    "early_page_penalty":    0.10,   # pages 1-2 of concall
    "moderator_penalty":     0.08,
    "low_value_penalty":     0.12,
    "boilerplate_penalty":   0.15,
}

# Reranker quality gates (reranker.py)
RERANKER_QUALITY = {
    "concall_min_score":  0.15,   # reject below this after sigmoid
    "annual_min_score":   0.10,
    "dedup_threshold":    0.92,   # Jaccard word-overlap above this = duplicate
    "max_per_section":    3,      # diversity: max chunks per section_type
}

COMBINED_ANNUAL_CHUNKS  = 12
COMBINED_CONCALL_CHUNKS =  6


# ─────────────────────────────────────────────
# Ingestion
# ─────────────────────────────────────────────
MIN_CHUNK_WORDS  = 20
MAX_PDF_SIZE_MB  = 100

# Temp dir for MinIO downloads during ingestion (cleaned up after each PDF)
import tempfile
INGEST_TMP_DIR = Path(tempfile.gettempdir()) / "finrag_ingest"


# ─────────────────────────────────────────────
# Structured financial DB  (Quant Copilot MySQL — same DB_* vars above)
# Tables: sm_*, price_*, fundamentals_*, etc. populated by the ETL repo.
# metric_engine.py queries this directly.
# ─────────────────────────────────────────────
# No separate path needed — it's the same MySQL instance.
# FINANCE_DB_PATH (old SQLite ref) is removed.


# ─────────────────────────────────────────────
# Model Routing (Phase 4.2 fix)
# Classify query complexity → select model config
# ─────────────────────────────────────────────
MODEL_ROUTING = {
    "simple": {
        # Single metric lookups, basic factual questions
        "provider": "groq",
        "model": "openai/gpt-oss-120b",
        "max_tokens": 800,
        "temperature": 0.0,
        "timeout": 20,
    },
    "moderate": {
        # YoY comparisons, multi-metric queries
        "provider": "groq",
        "model": "openai/gpt-oss-120b",
        "max_tokens": 1500,
        "temperature": 0.1,
        "timeout": 40,
    },
    "complex": {
        # Multi-hop analysis, cross-section synthesis
        "provider": "deepseek",
        "model": "deepseek-chat",
        "max_tokens": 3000,
        "temperature": 0.2,
        "timeout": 75,
    },
}


def classify_query_complexity(query: str) -> str:
    """Classify query into simple/moderate/complex for model routing."""
    query_lower = query.lower()
    complex_signals = [
        "analyze", "synthesize", "comprehensive", "connect",
        "cross-section", "compare multiple", "all of the following",
        "multi-hop", "relationship between",
    ]
    moderate_signals = [
        "year over year", "yoy", "y-o-y", "compare", "growth",
        "change", "difference", "trend", "versus", "vs",
    ]

    if any(s in query_lower for s in complex_signals) or len(query) > 300:
        return "complex"
    if any(s in query_lower for s in moderate_signals):
        return "moderate"
    return "simple"


# ─────────────────────────────────────────────
# WhatsApp Cloud API & Security Guardrails
# ─────────────────────────────────────────────
WHATSAPP_VERIFY_TOKEN      = os.getenv("WHATSAPP_VERIFY_TOKEN", "")
WHATSAPP_APP_SECRET        = os.getenv("WHATSAPP_APP_SECRET", "")
WHATSAPP_ACCESS_TOKEN      = os.getenv("WHATSAPP_ACCESS_TOKEN", "")
WHATSAPP_PHONE_NUMBER_ID   = os.getenv("WHATSAPP_PHONE_NUMBER_ID", "")
AUTHORIZED_WHATSAPP_NUMBER = os.getenv("AUTHORIZED_WHATSAPP_NUMBER", "")
