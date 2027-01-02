"""
backend/db/user_db.py — Dedicated MySQL User Database Repository (`nifty_rag_users`).

Strictly separates user accounts, session revocations, incremental chat history,
source citations, watchlists, WhatsApp quotas, and alert delivery logs from the
market/financial RAG database (`ai_hedge_fund`).

Tables managed:
  1. users
  2. user_sessions
  3. chat_sessions
  4. chat_messages
  5. chat_message_sources
  6. user_watchlists
  7. whatsapp_users
  8. whatsapp_watchlists
  9. alert_delivery_log
"""

from __future__ import annotations

import json
import logging
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any, Dict, Iterator, List, Optional, Tuple

import mysql.connector
from mysql.connector import pooling

from config.settings import (
    USER_DB_HOST,
    USER_DB_NAME,
    USER_DB_PASSWORD,
    USER_DB_POOL_SIZE,
    USER_DB_PORT,
    USER_DB_USER,
)

log = logging.getLogger(__name__)

_RETRY_COOLDOWN_SEC = 30.0
_lock = threading.Lock()
_pool: Optional[pooling.MySQLConnectionPool] = None
_schema_initialized = False
_last_failure_ts: float = 0.0

USER_SCHEMA_STMTS: List[str] = [
    """
    CREATE TABLE IF NOT EXISTS users (
        id              BIGINT UNSIGNED AUTO_INCREMENT PRIMARY KEY,
        username        VARCHAR(64) NOT NULL,
        email           VARCHAR(255) NULL,
        full_name       VARCHAR(150) NOT NULL DEFAULT '',
        role            ENUM('user', 'admin') NOT NULL DEFAULT 'user',
        password_hash   VARCHAR(255) NOT NULL,
        is_active       TINYINT(1) NOT NULL DEFAULT 1,
        last_login_at   TIMESTAMP NULL,
        created_at      TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
        updated_at      TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
        UNIQUE KEY uq_users_username (username),
        UNIQUE KEY uq_users_email (email),
        INDEX idx_users_role_active (role, is_active)
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;
    """,
    """
    CREATE TABLE IF NOT EXISTS user_sessions (
        id              BIGINT UNSIGNED AUTO_INCREMENT PRIMARY KEY,
        user_id         BIGINT UNSIGNED NOT NULL,
        token_jti       CHAR(64) NOT NULL,
        device_label    VARCHAR(150) NULL,
        ip_hash         CHAR(64) NULL,
        expires_at      TIMESTAMP NOT NULL,
        revoked_at      TIMESTAMP NULL,
        created_at      TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
        UNIQUE KEY uq_session_jti (token_jti),
        INDEX idx_sessions_user_exp (user_id, expires_at),
        CONSTRAINT fk_session_user FOREIGN KEY (user_id)
            REFERENCES users(id) ON DELETE CASCADE
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;
    """,
    """
    CREATE TABLE IF NOT EXISTS chat_sessions (
        id                  VARCHAR(64) PRIMARY KEY,
        user_id             BIGINT UNSIGNED NOT NULL,
        title               VARCHAR(255) NOT NULL DEFAULT 'New chat',
        default_symbol      VARCHAR(24) NULL,
        provider_pref       VARCHAR(64) NOT NULL DEFAULT 'auto',
        is_pinned           TINYINT(1) NOT NULL DEFAULT 0,
        deleted_at          TIMESTAMP NULL,
        created_at          TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
        updated_at          TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
        INDEX idx_chat_sessions_user_list (user_id, deleted_at, is_pinned DESC, updated_at DESC),
        CONSTRAINT fk_chat_session_user FOREIGN KEY (user_id)
            REFERENCES users(id) ON DELETE CASCADE
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;
    """,
    """
    CREATE TABLE IF NOT EXISTS chat_messages (
        id              BIGINT UNSIGNED AUTO_INCREMENT PRIMARY KEY,
        session_id      VARCHAR(64) NOT NULL,
        user_id         BIGINT UNSIGNED NOT NULL,
        client_msg_id   VARCHAR(64) NULL,
        sequence_no     INT UNSIGNED NOT NULL,
        role            ENUM('user', 'assistant', 'system') NOT NULL,
        content         MEDIUMTEXT NOT NULL,
        model_used      VARCHAR(128) NULL,
        pipeline_mode   VARCHAR(64) NULL,
        latency_ms      INT UNSIGNED NOT NULL DEFAULT 0,
        tokens_used     INT UNSIGNED NOT NULL DEFAULT 0,
        chunks_used     SMALLINT UNSIGNED NOT NULL DEFAULT 0,
        sql_rows        SMALLINT UNSIGNED NOT NULL DEFAULT 0,
        charts_json     JSON NULL,
        created_at      TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
        UNIQUE KEY uq_session_seq (session_id, sequence_no),
        INDEX idx_messages_user_created (user_id, created_at DESC),
        FULLTEXT KEY ft_message_content (content),
        CONSTRAINT fk_msg_session FOREIGN KEY (session_id)
            REFERENCES chat_sessions(id) ON DELETE CASCADE,
        CONSTRAINT fk_msg_user FOREIGN KEY (user_id)
            REFERENCES users(id) ON DELETE CASCADE
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;
    """,
    """
    CREATE TABLE IF NOT EXISTS chat_message_sources (
        id              BIGINT UNSIGNED AUTO_INCREMENT PRIMARY KEY,
        message_id      BIGINT UNSIGNED NOT NULL,
        citation_tag    VARCHAR(16) NOT NULL,
        symbol          VARCHAR(24) NOT NULL,
        doc_type        VARCHAR(32) NOT NULL,
        doc_label       VARCHAR(160) NULL,
        fiscal_year     VARCHAR(16) NULL,
        file_name       VARCHAR(255) NULL,
        section         VARCHAR(255) NULL,
        heading         VARCHAR(255) NULL,
        page_no         INT NULL,
        relevance_score DECIMAL(5,4) NOT NULL DEFAULT 0.0000,
        snippet         TEXT NULL,
        INDEX idx_sources_msg (message_id),
        CONSTRAINT fk_source_msg FOREIGN KEY (message_id)
            REFERENCES chat_messages(id) ON DELETE CASCADE
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;
    """,
    """
    CREATE TABLE IF NOT EXISTS user_watchlists (
        id                          BIGINT UNSIGNED AUTO_INCREMENT PRIMARY KEY,
        user_id                     BIGINT UNSIGNED NOT NULL,
        symbol                      VARCHAR(24) NOT NULL,
        exchange_pref               ENUM('ALL', 'NSE', 'BSE') NOT NULL DEFAULT 'ALL',
        notify_financial_results    TINYINT(1) NOT NULL DEFAULT 1,
        notify_concalls             TINYINT(1) NOT NULL DEFAULT 1,
        notify_annual_reports       TINYINT(1) NOT NULL DEFAULT 1,
        notify_board_meetings       TINYINT(1) NOT NULL DEFAULT 1,
        notify_corp_actions         TINYINT(1) NOT NULL DEFAULT 1,
        created_at                  TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
        UNIQUE KEY uq_user_watchlist_sym (user_id, symbol),
        INDEX idx_watchlist_symbol (symbol),
        CONSTRAINT fk_wl_user FOREIGN KEY (user_id)
            REFERENCES users(id) ON DELETE CASCADE
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;
    """,
    """
    CREATE TABLE IF NOT EXISTS whatsapp_users (
        id                      BIGINT UNSIGNED AUTO_INCREMENT PRIMARY KEY,
        phone_e164              VARCHAR(20) NOT NULL,
        linked_user_id          BIGINT UNSIGNED NULL,
        daily_token_limit       INT UNSIGNED NOT NULL DEFAULT 10000,
        tokens_used_today       INT UNSIGNED NOT NULL DEFAULT 0,
        total_tokens_all_time   BIGINT UNSIGNED NOT NULL DEFAULT 0,
        queries_today           INT UNSIGNED NOT NULL DEFAULT 0,
        total_queries_all_time  BIGINT UNSIGNED NOT NULL DEFAULT 0,
        last_query_preview      VARCHAR(120) NULL,
        quota_reset_date        DATE NOT NULL,
        is_whitelisted          TINYINT(1) NOT NULL DEFAULT 0,
        is_active               TINYINT(1) NOT NULL DEFAULT 1,
        created_at              TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
        updated_at              TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
        UNIQUE KEY uq_wa_phone (phone_e164),
        CONSTRAINT fk_wa_linked_user FOREIGN KEY (linked_user_id)
            REFERENCES users(id) ON DELETE SET NULL
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;
    """,
    """
    CREATE TABLE IF NOT EXISTS whatsapp_watchlists (
        id                  BIGINT UNSIGNED AUTO_INCREMENT PRIMARY KEY,
        whatsapp_user_id    BIGINT UNSIGNED NOT NULL,
        symbol              VARCHAR(24) NOT NULL,
        created_at          TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
        UNIQUE KEY uq_wa_wl (whatsapp_user_id, symbol),
        INDEX idx_wa_wl_sym (symbol),
        CONSTRAINT fk_wa_wl_user FOREIGN KEY (whatsapp_user_id)
            REFERENCES whatsapp_users(id) ON DELETE CASCADE
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;
    """,
    """
    CREATE TABLE IF NOT EXISTS alert_delivery_log (
        id              BIGINT UNSIGNED AUTO_INCREMENT PRIMARY KEY,
        channel         ENUM('whatsapp', 'web_push', 'email') NOT NULL,
        recipient_key   VARCHAR(64) NOT NULL,
        alert_id        VARCHAR(32) NOT NULL,
        symbol          VARCHAR(24) NOT NULL,
        delivered_at    TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
        UNIQUE KEY uq_alert_once (channel, recipient_key, alert_id),
        INDEX idx_alert_log_sym (symbol, delivered_at DESC)
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;
    """,
    """
    CREATE TABLE IF NOT EXISTS whatsapp_portfolios (
        id                  VARCHAR(64) PRIMARY KEY,
        whatsapp_user_id    BIGINT UNSIGNED NOT NULL,
        name                VARCHAR(120) NOT NULL,
        description         VARCHAR(255) NOT NULL DEFAULT '',
        is_default          TINYINT(1) NOT NULL DEFAULT 0,
        deleted_at          TIMESTAMP NULL,
        created_at          TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
        updated_at          TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
        UNIQUE KEY uq_wa_portfolio_name (whatsapp_user_id, name),
        INDEX idx_wa_portfolios_user (whatsapp_user_id, deleted_at, is_default DESC, updated_at DESC),
        CONSTRAINT fk_wa_pf_user FOREIGN KEY (whatsapp_user_id)
            REFERENCES whatsapp_users(id) ON DELETE CASCADE
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;
    """,
    """
    CREATE TABLE IF NOT EXISTS whatsapp_portfolio_holdings (
        id                  BIGINT UNSIGNED AUTO_INCREMENT PRIMARY KEY,
        portfolio_id        VARCHAR(64) NOT NULL,
        whatsapp_user_id    BIGINT UNSIGNED NOT NULL,
        symbol              VARCHAR(24) NOT NULL,
        exchange            ENUM('NSE', 'BSE') NOT NULL DEFAULT 'NSE',
        quantity            DECIMAL(18, 4) NOT NULL DEFAULT 0.0000,
        avg_buy_price       DECIMAL(18, 4) NOT NULL DEFAULT 0.0000,
        buy_date            VARCHAR(24) NULL,
        notes               VARCHAR(500) NOT NULL DEFAULT '',
        created_at          TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
        updated_at          TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
        UNIQUE KEY uq_wa_portfolio_symbol (portfolio_id, symbol),
        INDEX idx_wa_pf_holdings_user (whatsapp_user_id, symbol),
        CONSTRAINT fk_wa_pfh_portfolio FOREIGN KEY (portfolio_id)
            REFERENCES whatsapp_portfolios(id) ON DELETE CASCADE,
        CONSTRAINT fk_wa_pfh_user FOREIGN KEY (whatsapp_user_id)
            REFERENCES whatsapp_users(id) ON DELETE CASCADE
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;
    """,
]


def _ensure_database_and_pool() -> pooling.MySQLConnectionPool:
    """Create separate user database if needed, initialize connection pool & DDL."""
    global _pool, _schema_initialized, _last_failure_ts

    with _lock:
        if _pool is not None and _schema_initialized:
            return _pool

        if time.time() - _last_failure_ts < _RETRY_COOLDOWN_SEC:
            raise ConnectionError("User MySQL DB temporarily in cooldown after failed connect")

        try:
            # Step 1: Ensure database exists using a short-lived bootstrap connection
            bootstrap = mysql.connector.connect(
                host=USER_DB_HOST,
                port=USER_DB_PORT,
                user=USER_DB_USER,
                password=USER_DB_PASSWORD,
                connection_timeout=3,
            )
            cur = bootstrap.cursor()
            cur.execute(
                f"CREATE DATABASE IF NOT EXISTS `{USER_DB_NAME}` "
                f"CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci"
            )
            cur.close()
            bootstrap.close()

            # Step 2: Create dedicated pool bound to USER_DB_NAME
            _pool = pooling.MySQLConnectionPool(
                pool_name="nifty_rag_users_pool",
                pool_size=USER_DB_POOL_SIZE,
                host=USER_DB_HOST,
                port=USER_DB_PORT,
                database=USER_DB_NAME,
                user=USER_DB_USER,
                password=USER_DB_PASSWORD,
                charset="utf8mb4",
                collation="utf8mb4_unicode_ci",
                autocommit=False,
                connection_timeout=4,
            )

            # Step 3: Initialize schema tables idempotently
            conn = _pool.get_connection()
            try:
                ddl_cur = conn.cursor()
                for stmt in USER_SCHEMA_STMTS:
                    ddl_cur.execute(stmt)
                conn.commit()
                ddl_cur.close()
            finally:
                conn.close()

            _schema_initialized = True
            _last_failure_ts = 0.0
            log.info(f"[user_db] Connected to MySQL {USER_DB_HOST}:{USER_DB_PORT}/{USER_DB_NAME}")
            return _pool
        except Exception as exc:
            _last_failure_ts = time.time()
            _pool = None
            _schema_initialized = False
            raise ConnectionError(f"User MySQL DB unavailable: {exc}") from exc


def is_mysql_available(force_probe: bool = False) -> bool:
    """Return True if the dedicated MySQL user database is reachable."""
    global _last_failure_ts
    if force_probe:
        _last_failure_ts = 0.0
    try:
        _ensure_database_and_pool()
        return True
    except Exception:
        return False


def reset_pool_for_tests() -> None:
    """Reset singleton pool state (used by unit tests)."""
    global _pool, _schema_initialized, _last_failure_ts
    with _lock:
        _pool = None
        _schema_initialized = False
        _last_failure_ts = 0.0


@contextmanager
def _tx() -> Iterator[Any]:
    """Yield a pooled MySQL connection wrapped in an atomic commit/rollback transaction."""
    pool = _ensure_database_and_pool()
    conn = pool.get_connection()
    try:
        yield conn
        conn.commit()
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
        raise
    finally:
        conn.close()


def _to_epoch_ms(dt_val: Any) -> int:
    if isinstance(dt_val, datetime):
        if dt_val.tzinfo is None:
            dt_val = dt_val.replace(tzinfo=timezone.utc)
        return int(dt_val.timestamp() * 1000)
    return int(time.time() * 1000)


# ---------------------------------------------------------------------------
# 1. Users & Session Revocation
# ---------------------------------------------------------------------------

def get_user_by_username(username: str, include_hash: bool = False) -> Optional[Dict[str, Any]]:
    clean = username.lower().strip()
    if not clean:
        return None
    with _tx() as conn:
        cur = conn.cursor(dictionary=True)
        cur.execute(
            "SELECT id, username, email, full_name, role, password_hash, is_active, last_login_at "
            "FROM users WHERE username = %s LIMIT 1",
            (clean,),
        )
        row = cur.fetchone()
        cur.close()
        if not row or not row.get("is_active", 1):
            return None
        res = {
            "id": row["id"],
            "username": row["username"],
            "name": row["full_name"] or row["username"],
            "email": row["email"] or "",
            "role": row["role"],
        }
        if include_hash:
            res["password_hash"] = row["password_hash"]
        return res


def get_user_by_email(email: str) -> Optional[Dict[str, Any]]:
    clean = email.lower().strip()
    if not clean:
        return None
    with _tx() as conn:
        cur = conn.cursor(dictionary=True)
        cur.execute(
            "SELECT id, username, email, full_name, role, is_active "
            "FROM users WHERE email = %s LIMIT 1",
            (clean,),
        )
        row = cur.fetchone()
        cur.close()
        if not row or not row.get("is_active", 1):
            return None
        return {
            "id": row["id"],
            "username": row["username"],
            "name": row["full_name"] or row["username"],
            "email": row["email"] or "",
            "role": row["role"],
        }


def create_user(
    username: str,
    password_hash: str,
    full_name: str = "",
    email: str = "",
    role: str = "user",
) -> Optional[Dict[str, Any]]:
    clean = username.lower().strip()
    if not clean:
        return None
    safe_role = role if role in ("admin", "user") else "user"
    safe_name = full_name.strip() or clean.capitalize()
    safe_email = email.strip() or f"{clean}@niftyrag.local"

    with _tx() as conn:
        cur = conn.cursor(dictionary=True)
        cur.execute("SELECT id FROM users WHERE username = %s LIMIT 1", (clean,))
        if cur.fetchone():
            cur.close()
            return None
        cur.execute(
            "INSERT INTO users (username, email, full_name, role, password_hash) "
            "VALUES (%s, %s, %s, %s, %s)",
            (clean, safe_email, safe_name, safe_role, password_hash),
        )
        uid = cur.lastrowid
        cur.close()
        return {
            "id": uid,
            "username": clean,
            "name": safe_name,
            "email": safe_email,
            "role": safe_role,
        }


def touch_user_login(username: str) -> None:
    clean = username.lower().strip()
    if not clean:
        return
    with _tx() as conn:
        cur = conn.cursor()
        cur.execute(
            "UPDATE users SET last_login_at = CURRENT_TIMESTAMP WHERE username = %s",
            (clean,),
        )
        cur.close()


def update_user_role(username: str, role: str) -> bool:
    clean = username.lower().strip()
    safe_role = role if role in ("admin", "user") else "user"
    if not clean:
        return False
    with _tx() as conn:
        cur = conn.cursor()
        cur.execute(
            "UPDATE users SET role = %s WHERE username = %s",
            (safe_role, clean),
        )
        updated = cur.rowcount > 0
        cur.close()
        return updated


def ensure_user_id(username: str, fallback_password_hash: str = "external$0") -> int:
    """Resolve user_id by username, creating a lightweight account row if absent."""
    clean = username.lower().strip() or "anonymous"
    with _tx() as conn:
        cur = conn.cursor()
        cur.execute("SELECT id FROM users WHERE username = %s LIMIT 1", (clean,))
        row = cur.fetchone()
        if row:
            uid = int(row[0])
            cur.close()
            return uid
        cur.execute(
            "INSERT INTO users (username, email, full_name, role, password_hash) "
            "VALUES (%s, %s, %s, 'user', %s)",
            (clean, f"{clean}@niftyrag.local", clean.capitalize(), fallback_password_hash),
        )
        uid = int(cur.lastrowid)
        cur.close()
        return uid


def register_session_token(username: str, token_jti: str, expires_at_epoch: int, device_label: str = "") -> None:
    uid = ensure_user_id(username)
    exp_dt = datetime.fromtimestamp(expires_at_epoch, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    with _tx() as conn:
        cur = conn.cursor()
        cur.execute(
            "INSERT IGNORE INTO user_sessions (user_id, token_jti, device_label, expires_at) "
            "VALUES (%s, %s, %s, %s)",
            (uid, token_jti[:64], device_label[:150] or None, exp_dt),
        )
        cur.close()


def is_session_token_valid(token_jti: str) -> bool:
    """Return False only if explicitly revoked; unknown JTIs degrade gracefully."""
    if not token_jti:
        return True
    with _tx() as conn:
        cur = conn.cursor()
        cur.execute(
            "SELECT revoked_at FROM user_sessions WHERE token_jti = %s LIMIT 1",
            (token_jti[:64],),
        )
        row = cur.fetchone()
        cur.close()
        if row and row[0] is not None:
            return False
        return True


def revoke_session_token(token_jti: str) -> bool:
    if not token_jti:
        return False
    with _tx() as conn:
        cur = conn.cursor()
        cur.execute(
            "UPDATE user_sessions SET revoked_at = CURRENT_TIMESTAMP WHERE token_jti = %s",
            (token_jti[:64],),
        )
        changed = cur.rowcount > 0
        cur.close()
        return changed


# ---------------------------------------------------------------------------
# 2. Incremental Chat History & Grounded Sources
# ---------------------------------------------------------------------------

def _hydrate_sources(cur: Any, msg_ids: List[int]) -> Dict[int, List[Dict[str, Any]]]:
    if not msg_ids:
        return {}
    placeholders = ",".join(["%s"] * len(msg_ids))
    cur.execute(
        f"SELECT message_id, citation_tag, symbol, doc_type, doc_label, fiscal_year, "
        f"file_name, section, heading, page_no, relevance_score, snippet "
        f"FROM chat_message_sources WHERE message_id IN ({placeholders}) ORDER BY id ASC",
        tuple(msg_ids),
    )
    grouped: Dict[int, List[Dict[str, Any]]] = {}
    for row in cur.fetchall():
        grouped.setdefault(int(row["message_id"]), []).append({
            "id": row["citation_tag"],
            "symbol": row["symbol"],
            "doc_type": row["doc_type"],
            "doc_label": row["doc_label"] or "",
            "year": row["fiscal_year"] or "",
            "file_name": row["file_name"] or "",
            "section": row["section"] or "",
            "heading": row["heading"] or "",
            "page": row["page_no"] if row["page_no"] is not None else "",
            "score": float(row["relevance_score"] or 0.0),
            "snippet": row["snippet"] or "",
        })
    return grouped


def _insert_sources_batch(cur: Any, message_id: int, sources: List[Dict[str, Any]]) -> None:
    if not sources:
        return
    rows = []
    for idx, src in enumerate(sources, 1):
        page_raw = src.get("page")
        try:
            page_no = int(page_raw) if page_raw not in (None, "", -1, "-1") else None
        except (TypeError, ValueError):
            page_no = None
        rows.append((
            message_id,
            str(src.get("id") or f"SRC-{idx}")[:16],
            str(src.get("symbol") or "NIFTY")[:24],
            str(src.get("doc_type") or "document")[:32],
            str(src.get("doc_label") or "")[:160] or None,
            str(src.get("year") or "")[:16] or None,
            str(src.get("file_name") or "")[:255] or None,
            str(src.get("section") or "")[:255] or None,
            str(src.get("heading") or "")[:255] or None,
            page_no,
            min(max(float(src.get("score") or 0.0), 0.0), 9.9999),
            str(src.get("snippet") or "")[:65000] or None,
        ))
    cur.executemany(
        "INSERT INTO chat_message_sources "
        "(message_id, citation_tag, symbol, doc_type, doc_label, fiscal_year, "
        "file_name, section, heading, page_no, relevance_score, snippet) "
        "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
        rows,
    )


def _format_message_row(row: Dict[str, Any], sources: List[Dict[str, Any]]) -> Dict[str, Any]:
    charts: List[Any] = []
    if row.get("charts_json"):
        try:
            charts = json.loads(row["charts_json"]) if isinstance(row["charts_json"], str) else row["charts_json"]
        except Exception:
            charts = []
    return {
        "id": row.get("client_msg_id") or str(row["id"]),
        "role": row["role"],
        "content": row["content"],
        "model_used": row.get("model_used") or "",
        "pipeline_mode": row.get("pipeline_mode") or "",
        "latency_sec": round((row.get("latency_ms") or 0) / 1000.0, 2),
        "chunks_used": row.get("chunks_used") or 0,
        "sql_rows": row.get("sql_rows") or 0,
        "sources": sources,
        "charts": charts,
        "createdAt": _to_epoch_ms(row.get("created_at")),
    }


def list_chat_sessions(
    username: str,
    include_messages: bool = True,
    limit: int = 50,
) -> List[Dict[str, Any]]:
    """Return active chat sessions for a user ordered by pin + most recent update."""
    clean = username.lower().strip() or "anonymous"
    with _tx() as conn:
        cur = conn.cursor(dictionary=True)
        cur.execute(
            "SELECT c.id, c.title, c.default_symbol, c.provider_pref, c.is_pinned, "
            "c.created_at, c.updated_at "
            "FROM chat_sessions c "
            "JOIN users u ON c.user_id = u.id "
            "WHERE u.username = %s AND c.deleted_at IS NULL "
            "ORDER BY c.is_pinned DESC, c.updated_at DESC LIMIT %s",
            (clean, limit),
        )
        sessions = cur.fetchall()
        if not sessions:
            cur.close()
            return []

        messages_by_session: Dict[str, List[Dict[str, Any]]] = {}
        if include_messages:
            s_ids = [s["id"] for s in sessions]
            placeholders = ",".join(["%s"] * len(s_ids))
            cur.execute(
                f"SELECT id, session_id, client_msg_id, sequence_no, role, content, model_used, "
                f"pipeline_mode, latency_ms, tokens_used, chunks_used, sql_rows, charts_json, created_at "
                f"FROM chat_messages WHERE session_id IN ({placeholders}) "
                f"ORDER BY session_id, sequence_no ASC",
                tuple(s_ids),
            )
            msg_rows = cur.fetchall()
            sources_map = _hydrate_sources(cur, [int(m["id"]) for m in msg_rows])
            for m in msg_rows:
                sid = m["session_id"]
                messages_by_session.setdefault(sid, []).append(
                    _format_message_row(m, sources_map.get(int(m["id"]), []))
                )

        cur.close()
        return [
            {
                "id": s["id"],
                "title": s["title"],
                "default_symbol": s.get("default_symbol"),
                "provider_pref": s.get("provider_pref") or "auto",
                "is_pinned": bool(s.get("is_pinned")),
                "messages": messages_by_session.get(s["id"], []) if include_messages else [],
                "createdAt": _to_epoch_ms(s.get("created_at")),
                "updatedAt": _to_epoch_ms(s.get("updated_at")),
            }
            for s in sessions
        ]


def get_chat_session(username: str, session_id: str) -> Optional[Dict[str, Any]]:
    """Fetch a single chat thread scoped strictly to the owning username."""
    clean = username.lower().strip() or "anonymous"
    with _tx() as conn:
        cur = conn.cursor(dictionary=True)
        cur.execute(
            "SELECT c.id, c.title, c.default_symbol, c.provider_pref, c.is_pinned, "
            "c.created_at, c.updated_at "
            "FROM chat_sessions c "
            "JOIN users u ON c.user_id = u.id "
            "WHERE c.id = %s AND u.username = %s AND c.deleted_at IS NULL LIMIT 1",
            (session_id[:64], clean),
        )
        sess = cur.fetchone()
        if not sess:
            cur.close()
            return None

        cur.execute(
            "SELECT id, client_msg_id, sequence_no, role, content, model_used, pipeline_mode, "
            "latency_ms, tokens_used, chunks_used, sql_rows, charts_json, created_at "
            "FROM chat_messages WHERE session_id = %s ORDER BY sequence_no ASC",
            (sess["id"],),
        )
        msg_rows = cur.fetchall()
        sources_map = _hydrate_sources(cur, [int(m["id"]) for m in msg_rows])
        cur.close()
        return {
            "id": sess["id"],
            "title": sess["title"],
            "default_symbol": sess.get("default_symbol"),
            "provider_pref": sess.get("provider_pref") or "auto",
            "is_pinned": bool(sess.get("is_pinned")),
            "messages": [_format_message_row(m, sources_map.get(int(m["id"]), [])) for m in msg_rows],
            "createdAt": _to_epoch_ms(sess.get("created_at")),
            "updatedAt": _to_epoch_ms(sess.get("updated_at")),
        }


def append_chat_messages(
    username: str,
    session_id: str,
    messages: List[Dict[str, Any]],
    title: Optional[str] = None,
    provider_pref: str = "auto",
) -> bool:
    """
    Append one or more message turns incrementally inside a single ACID transaction.
    Verifies session ownership or creates the session if it does not yet exist.
    """
    uid = ensure_user_id(username)
    sid = session_id[:64]
    safe_title = (title or "New chat")[:255]

    with _tx() as conn:
        cur = conn.cursor(dictionary=True)
        cur.execute(
            "SELECT user_id FROM chat_sessions WHERE id = %s LIMIT 1",
            (sid,),
        )
        existing = cur.fetchone()
        if existing and int(existing["user_id"]) != uid:
            cur.close()
            raise PermissionError("Cannot append to another user's chat session")

        if not existing:
            cur.execute(
                "INSERT INTO chat_sessions (id, user_id, title, provider_pref) "
                "VALUES (%s, %s, %s, %s)",
                (sid, uid, safe_title, provider_pref[:64]),
            )
        elif title:
            cur.execute(
                "UPDATE chat_sessions SET title = %s, deleted_at = NULL, updated_at = CURRENT_TIMESTAMP "
                "WHERE id = %s AND user_id = %s",
                (safe_title, sid, uid),
            )

        cur.execute(
            "SELECT COALESCE(MAX(sequence_no), 0) AS max_seq FROM chat_messages WHERE session_id = %s",
            (sid,),
        )
        seq = int(cur.fetchone()["max_seq"])

        for msg in messages:
            client_id = str(msg.get("id") or "")[:64] or None
            if client_id:
                cur.execute(
                    "SELECT id FROM chat_messages WHERE session_id = %s AND client_msg_id = %s LIMIT 1",
                    (sid, client_id),
                )
                if cur.fetchone():
                    continue

            seq += 1
            role = msg.get("role", "user")
            if role not in ("user", "assistant", "system"):
                role = "assistant"
            latency_ms = int(round(float(msg.get("latency_sec") or 0) * 1000))
            charts_raw = msg.get("charts")
            charts_json = json.dumps(charts_raw) if charts_raw else None

            cur.execute(
                "INSERT INTO chat_messages "
                "(session_id, user_id, client_msg_id, sequence_no, role, content, model_used, "
                "pipeline_mode, latency_ms, chunks_used, sql_rows, charts_json) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
                (
                    sid,
                    uid,
                    client_id,
                    seq,
                    role,
                    str(msg.get("content") or ""),
                    str(msg.get("model_used") or "")[:128] or None,
                    str(msg.get("pipeline_mode") or "")[:64] or None,
                    max(latency_ms, 0),
                    int(msg.get("chunks_used") or 0),
                    int(msg.get("sql_rows") or 0),
                    charts_json,
                ),
            )
            msg_db_id = int(cur.lastrowid)
            _insert_sources_batch(cur, msg_db_id, msg.get("sources") or [])

        cur.execute(
            "UPDATE chat_sessions SET updated_at = CURRENT_TIMESTAMP WHERE id = %s",
            (sid,),
        )
        cur.close()
        return True


def sync_user_chats_full(username: str, chats: List[Dict[str, Any]]) -> bool:
    """Backwards-compatible full-list sync into normalized chat_sessions/chat_messages."""
    uid = ensure_user_id(username)
    incoming_ids = [str(c.get("id"))[:64] for c in chats if c.get("id")]

    for chat in chats:
        sid = str(chat.get("id") or "")[:64]
        if not sid:
            continue
        append_chat_messages(
            username=username,
            session_id=sid,
            messages=chat.get("messages") or [],
            title=chat.get("title") or "New chat",
        )

    # Soft-delete sessions omitted from full client sync
    with _tx() as conn:
        cur = conn.cursor()
        if incoming_ids:
            placeholders = ",".join(["%s"] * len(incoming_ids))
            cur.execute(
                f"UPDATE chat_sessions SET deleted_at = CURRENT_TIMESTAMP "
                f"WHERE user_id = %s AND deleted_at IS NULL AND id NOT IN ({placeholders})",
                tuple([uid] + incoming_ids),
            )
        cur.close()
    return True


def rename_chat_session(
    username: str,
    session_id: str,
    title: Optional[str] = None,
    is_pinned: Optional[bool] = None,
) -> bool:
    uid = ensure_user_id(username)
    updates: List[str] = []
    params: List[Any] = []
    if title is not None:
        updates.append("title = %s")
        params.append(title.strip()[:255] or "New chat")
    if is_pinned is not None:
        updates.append("is_pinned = %s")
        params.append(1 if is_pinned else 0)
    if not updates:
        return True

    params.extend([session_id[:64], uid])
    with _tx() as conn:
        cur = conn.cursor()
        cur.execute(
            f"UPDATE chat_sessions SET {', '.join(updates)} "
            f"WHERE id = %s AND user_id = %s AND deleted_at IS NULL",
            tuple(params),
        )
        ok = cur.rowcount > 0
        cur.close()
        return ok


def soft_delete_chat_session(username: str, session_id: str) -> bool:
    uid = ensure_user_id(username)
    with _tx() as conn:
        cur = conn.cursor()
        cur.execute(
            "UPDATE chat_sessions SET deleted_at = CURRENT_TIMESTAMP "
            "WHERE id = %s AND user_id = %s AND deleted_at IS NULL",
            (session_id[:64], uid),
        )
        ok = cur.rowcount > 0
        cur.close()
        return ok


def search_user_chats(username: str, query: str, limit: int = 20) -> List[Dict[str, Any]]:
    """Full-text search across a user's saved research conversations."""
    clean_u = username.lower().strip() or "anonymous"
    q = query.strip()
    if not q:
        return []
    with _tx() as conn:
        cur = conn.cursor(dictionary=True)
        try:
            cur.execute(
                "SELECT c.id AS session_id, c.title, m.role, "
                "LEFT(m.content, 240) AS snippet, m.created_at "
                "FROM chat_messages m "
                "JOIN chat_sessions c ON m.session_id = c.id "
                "JOIN users u ON m.user_id = u.id "
                "WHERE u.username = %s AND c.deleted_at IS NULL "
                "AND MATCH(m.content) AGAINST (%s IN NATURAL LANGUAGE MODE) "
                "ORDER BY m.created_at DESC LIMIT %s",
                (clean_u, q, limit),
            )
            rows = cur.fetchall()
        except Exception:
            like_pat = f"%{q}%"
            cur.execute(
                "SELECT c.id AS session_id, c.title, m.role, "
                "LEFT(m.content, 240) AS snippet, m.created_at "
                "FROM chat_messages m "
                "JOIN chat_sessions c ON m.session_id = c.id "
                "JOIN users u ON m.user_id = u.id "
                "WHERE u.username = %s AND c.deleted_at IS NULL AND m.content LIKE %s "
                "ORDER BY m.created_at DESC LIMIT %s",
                (clean_u, like_pat, limit),
            )
            rows = cur.fetchall()
        cur.close()
        return [
            {
                "session_id": r["session_id"],
                "title": r["title"],
                "role": r["role"],
                "snippet": r["snippet"],
                "createdAt": _to_epoch_ms(r.get("created_at")),
            }
            for r in rows
        ]


# ---------------------------------------------------------------------------
# 3. Web User Watchlists
# ---------------------------------------------------------------------------

def get_user_watchlist_symbols(username: str) -> List[str]:
    clean = username.lower().strip() or "user"
    with _tx() as conn:
        cur = conn.cursor()
        cur.execute(
            "SELECT w.symbol FROM user_watchlists w "
            "JOIN users u ON w.user_id = u.id "
            "WHERE u.username = %s ORDER BY w.id ASC",
            (clean,),
        )
        rows = [r[0] for r in cur.fetchall()]
        cur.close()
        return rows


def add_user_watchlist_symbol(username: str, symbol: str) -> List[str]:
    sym = symbol.upper().strip()[:24]
    if not sym:
        return get_user_watchlist_symbols(username)
    uid = ensure_user_id(username)
    with _tx() as conn:
        cur = conn.cursor()
        cur.execute(
            "INSERT IGNORE INTO user_watchlists (user_id, symbol) VALUES (%s, %s)",
            (uid, sym),
        )
        cur.close()
    return get_user_watchlist_symbols(username)


def remove_user_watchlist_symbol(username: str, symbol: str) -> List[str]:
    sym = symbol.upper().strip()[:24]
    uid = ensure_user_id(username)
    with _tx() as conn:
        cur = conn.cursor()
        cur.execute(
            "DELETE FROM user_watchlists WHERE user_id = %s AND symbol = %s",
            (uid, sym),
        )
        cur.close()
    return get_user_watchlist_symbols(username)


def list_all_web_watchlists() -> Dict[str, List[str]]:
    with _tx() as conn:
        cur = conn.cursor()
        cur.execute(
            "SELECT u.username, w.symbol FROM user_watchlists w "
            "JOIN users u ON w.user_id = u.id ORDER BY u.username, w.id ASC"
        )
        out: Dict[str, List[str]] = {}
        for uname, sym in cur.fetchall():
            out.setdefault(uname, []).append(sym)
        cur.close()
        return out


# ---------------------------------------------------------------------------
# 4. WhatsApp Users, Quotas, Watchlists & Idempotent Alert Delivery
# ---------------------------------------------------------------------------

def _clean_phone(phone: str) -> str:
    return phone.strip().replace("+", "").replace(" ", "").replace("-", "")[:20]


def get_or_create_whatsapp_user(phone: str, default_limit: int = 10000) -> Dict[str, Any]:
    phone_key = _clean_phone(phone)
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")

    with _tx() as conn:
        cur = conn.cursor(dictionary=True)
        cur.execute("SELECT * FROM whatsapp_users WHERE phone_e164 = %s LIMIT 1", (phone_key,))
        row = cur.fetchone()
        if not row:
            cur.execute(
                "INSERT INTO whatsapp_users (phone_e164, daily_token_limit, quota_reset_date) "
                "VALUES (%s, %s, %s)",
                (phone_key, default_limit, today),
            )
            cur.execute("SELECT * FROM whatsapp_users WHERE phone_e164 = %s LIMIT 1", (phone_key,))
            row = cur.fetchone()
        elif str(row["quota_reset_date"]) != today:
            cur.execute(
                "UPDATE whatsapp_users SET tokens_used_today = 0, queries_today = 0, quota_reset_date = %s "
                "WHERE id = %s",
                (today, row["id"]),
            )
            row["tokens_used_today"] = 0
            row["queries_today"] = 0
            row["quota_reset_date"] = today
        cur.close()
        return _format_wa_user_row(row)


def _format_wa_user_row(row: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "phone": row["phone_e164"],
        "daily_limit": int(row["daily_token_limit"]),
        "tokens_used_today": int(row["tokens_used_today"]),
        "total_tokens_all_time": int(row["total_tokens_all_time"]),
        "queries_today": int(row["queries_today"]),
        "total_queries_all_time": int(row["total_queries_all_time"]),
        "last_active_date": str(row["quota_reset_date"]),
        "is_whitelisted": bool(row["is_whitelisted"]),
        "last_query": row.get("last_query_preview") or "",
        "first_seen": row["created_at"].isoformat() if isinstance(row.get("created_at"), datetime) else "",
    }


def record_whatsapp_usage(phone: str, tokens_consumed: int, query: str = "", default_limit: int = 10000) -> None:
    phone_key = _clean_phone(phone)
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    get_or_create_whatsapp_user(phone_key, default_limit=default_limit)
    with _tx() as conn:
        cur = conn.cursor()
        cur.execute(
            "UPDATE whatsapp_users SET "
            "tokens_used_today = CASE WHEN quota_reset_date = %s THEN tokens_used_today + %s ELSE %s END, "
            "queries_today = CASE WHEN quota_reset_date = %s THEN queries_today + 1 ELSE 1 END, "
            "quota_reset_date = %s, "
            "total_tokens_all_time = total_tokens_all_time + %s, "
            "total_queries_all_time = total_queries_all_time + 1, "
            "last_query_preview = COALESCE(%s, last_query_preview) "
            "WHERE phone_e164 = %s",
            (
                today,
                tokens_consumed,
                tokens_consumed,
                today,
                today,
                tokens_consumed,
                (query[:120] if query else None),
                phone_key,
            ),
        )
        cur.close()


def list_whatsapp_users() -> List[Dict[str, Any]]:
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    with _tx() as conn:
        cur = conn.cursor(dictionary=True)
        cur.execute("SELECT * FROM whatsapp_users ORDER BY updated_at DESC")
        rows = cur.fetchall()
        cur.close()
        out = []
        for r in rows:
            item = _format_wa_user_row(r)
            if item["last_active_date"] != today:
                item["tokens_used_today"] = 0
                item["queries_today"] = 0
            out.append(item)
        return out


def set_whatsapp_user_limit(phone: str, limit: int, whitelist: bool = False) -> None:
    phone_key = _clean_phone(phone)
    get_or_create_whatsapp_user(phone_key, default_limit=limit)
    with _tx() as conn:
        cur = conn.cursor()
        cur.execute(
            "UPDATE whatsapp_users SET daily_token_limit = %s, is_whitelisted = %s WHERE phone_e164 = %s",
            (max(int(limit), 0), 1 if whitelist else 0, phone_key),
        )
        cur.close()


def get_whatsapp_watchlist_symbols(phone: str) -> List[str]:
    phone_key = _clean_phone(phone)
    with _tx() as conn:
        cur = conn.cursor()
        cur.execute(
            "SELECT ww.symbol FROM whatsapp_watchlists ww "
            "JOIN whatsapp_users wu ON ww.whatsapp_user_id = wu.id "
            "WHERE wu.phone_e164 = %s ORDER BY ww.id ASC",
            (phone_key,),
        )
        syms = [r[0] for r in cur.fetchall()]
        cur.close()
        return syms


def add_whatsapp_watchlist_symbol(phone: str, symbol: str) -> Tuple[bool, List[str]]:
    phone_key = _clean_phone(phone)
    sym = symbol.upper().strip()[:24]
    get_or_create_whatsapp_user(phone_key)
    with _tx() as conn:
        cur = conn.cursor()
        cur.execute("SELECT id FROM whatsapp_users WHERE phone_e164 = %s LIMIT 1", (phone_key,))
        wa_id = int(cur.fetchone()[0])
        cur.execute(
            "INSERT IGNORE INTO whatsapp_watchlists (whatsapp_user_id, symbol) VALUES (%s, %s)",
            (wa_id, sym),
        )
        inserted = cur.rowcount > 0
        cur.close()
    return inserted, get_whatsapp_watchlist_symbols(phone_key)


def remove_whatsapp_watchlist_symbol(phone: str, symbol: str) -> Tuple[bool, List[str]]:
    phone_key = _clean_phone(phone)
    sym = symbol.upper().strip()[:24]
    with _tx() as conn:
        cur = conn.cursor()
        cur.execute(
            "DELETE ww FROM whatsapp_watchlists ww "
            "JOIN whatsapp_users wu ON ww.whatsapp_user_id = wu.id "
            "WHERE wu.phone_e164 = %s AND ww.symbol = %s",
            (phone_key, sym),
        )
        removed = cur.rowcount > 0
        cur.close()
    return removed, get_whatsapp_watchlist_symbols(phone_key)


def list_all_whatsapp_watchlists() -> List[Dict[str, Any]]:
    with _tx() as conn:
        cur = conn.cursor(dictionary=True)
        cur.execute(
            "SELECT wu.phone_e164, wu.is_active, wu.updated_at, ww.symbol "
            "FROM whatsapp_users wu "
            "LEFT JOIN whatsapp_watchlists ww ON wu.id = ww.whatsapp_user_id "
            "ORDER BY wu.id ASC, ww.id ASC"
        )
        grouped: Dict[str, Dict[str, Any]] = {}
        for r in cur.fetchall():
            phone = r["phone_e164"]
            entry = grouped.setdefault(phone, {
                "phone": phone,
                "symbols": [],
                "notifications_enabled": bool(r["is_active"]),
                "updated_at": r["updated_at"].isoformat() if isinstance(r.get("updated_at"), datetime) else "",
            })
            if r.get("symbol"):
                entry["symbols"].append(r["symbol"])
        cur.close()
        return list(grouped.values())


def mark_alert_delivered_if_new(channel: str, recipient_key: str, alert_id: str, symbol: str) -> bool:
    """
    Atomically claim an alert delivery slot.
    Returns True if first time delivered (should send), False if already delivered.
    """
    with _tx() as conn:
        cur = conn.cursor()
        cur.execute(
            "INSERT IGNORE INTO alert_delivery_log (channel, recipient_key, alert_id, symbol) "
            "VALUES (%s, %s, %s, %s)",
            (channel, recipient_key[:64], alert_id[:32], symbol.upper()[:24]),
        )
        claimed = cur.rowcount > 0
        cur.close()
        return claimed


# ---------------------------------------------------------------------------
# 5. WhatsApp-Only User Equity Portfolios & Stock Holdings
# ---------------------------------------------------------------------------

def _ensure_whatsapp_user_id(phone: str) -> int:
    phone_key = _clean_phone(phone)
    get_or_create_whatsapp_user(phone_key)
    with _tx() as conn:
        cur = conn.cursor()
        cur.execute("SELECT id FROM whatsapp_users WHERE phone_e164 = %s LIMIT 1", (phone_key,))
        row = cur.fetchone()
        cur.close()
        return int(row[0])


def list_whatsapp_portfolios(phone: str) -> List[Dict[str, Any]]:
    """List all active portfolios and holdings scoped strictly to WhatsApp phone number."""
    phone_key = _clean_phone(phone)
    with _tx() as conn:
        cur = conn.cursor(dictionary=True)
        cur.execute(
            "SELECT p.id, p.name, p.description, p.is_default, p.created_at, p.updated_at "
            "FROM whatsapp_portfolios p "
            "JOIN whatsapp_users wu ON p.whatsapp_user_id = wu.id "
            "WHERE wu.phone_e164 = %s AND p.deleted_at IS NULL "
            "ORDER BY p.is_default DESC, p.created_at ASC",
            (phone_key,),
        )
        portfolios = cur.fetchall()
        if not portfolios:
            cur.close()
            return []

        p_ids = [p["id"] for p in portfolios]
        placeholders = ",".join(["%s"] * len(p_ids))
        cur.execute(
            f"SELECT id, portfolio_id, symbol, exchange, quantity, avg_buy_price, buy_date, notes, created_at, updated_at "
            f"FROM whatsapp_portfolio_holdings WHERE portfolio_id IN ({placeholders}) "
            f"ORDER BY created_at ASC",
            tuple(p_ids),
        )
        holdings_map: Dict[str, List[Dict[str, Any]]] = {}
        for h in cur.fetchall():
            holdings_map.setdefault(h["portfolio_id"], []).append({
                "id": str(h["id"]),
                "symbol": h["symbol"],
                "exchange": h["exchange"],
                "quantity": float(h["quantity"] or 0),
                "avg_buy_price": float(h["avg_buy_price"] or 0),
                "buy_date": h.get("buy_date") or "",
                "notes": h.get("notes") or "",
                "updatedAt": _to_epoch_ms(h.get("updated_at")),
            })
        cur.close()
        return [
            {
                "id": p["id"],
                "name": p["name"],
                "description": p.get("description") or "",
                "is_default": bool(p.get("is_default")),
                "holdings": holdings_map.get(p["id"], []),
                "createdAt": _to_epoch_ms(p.get("created_at")),
                "updatedAt": _to_epoch_ms(p.get("updated_at")),
            }
            for p in portfolios
        ]


def create_whatsapp_portfolio(
    phone: str,
    portfolio_id: str,
    name: str,
    description: str = "",
    is_default: bool = False,
) -> Dict[str, Any]:
    """Create a new portfolio owned by a WhatsApp phone user."""
    wa_id = _ensure_whatsapp_user_id(phone)
    clean_name = name.strip()[:120]
    if not clean_name:
        raise ValueError("Portfolio name is required")
    pid = portfolio_id[:64]

    with _tx() as conn:
        cur = conn.cursor(dictionary=True)
        cur.execute(
            "SELECT id, deleted_at FROM whatsapp_portfolios WHERE whatsapp_user_id = %s AND LOWER(name) = LOWER(%s) LIMIT 1",
            (wa_id, clean_name),
        )
        dup = cur.fetchone()
        if dup and dup.get("deleted_at") is None:
            cur.close()
            raise ValueError(f"Portfolio '{clean_name}' already exists")
        if dup:
            cur.execute(
                "UPDATE whatsapp_portfolios SET name = %s, description = %s, deleted_at = NULL, "
                "updated_at = CURRENT_TIMESTAMP WHERE id = %s",
                (clean_name, description.strip()[:255], dup["id"]),
            )
            pid = dup["id"]
        else:
            cur.execute(
                "INSERT INTO whatsapp_portfolios (id, whatsapp_user_id, name, description, is_default) "
                "VALUES (%s, %s, %s, %s, %s)",
                (pid, wa_id, clean_name, description.strip()[:255], 1 if is_default else 0),
            )
        cur.close()

    return {
        "id": pid,
        "name": clean_name,
        "description": description.strip()[:255],
        "is_default": is_default,
        "holdings": [],
        "createdAt": int(time.time() * 1000),
        "updatedAt": int(time.time() * 1000),
    }


def delete_whatsapp_portfolio(phone: str, portfolio_id: str) -> bool:
    """Delete a WhatsApp user's portfolio scoped strictly by whatsapp_user_id."""
    wa_id = _ensure_whatsapp_user_id(phone)
    with _tx() as conn:
        cur = conn.cursor()
        cur.execute(
            "DELETE FROM whatsapp_portfolios WHERE id = %s AND whatsapp_user_id = %s",
            (portfolio_id[:64], wa_id),
        )
        deleted = cur.rowcount > 0
        cur.close()
        return deleted


def upsert_whatsapp_portfolio_holding(
    phone: str,
    portfolio_id: str,
    symbol: str,
    quantity: float,
    avg_buy_price: float,
    exchange: str = "NSE",
    buy_date: str = "",
    notes: str = "",
    mode: str = "accumulate",
) -> Dict[str, Any]:
    """Insert or accumulate/overwrite a stock holding in a WhatsApp user's portfolio."""
    wa_id = _ensure_whatsapp_user_id(phone)
    pid = portfolio_id[:64]
    sym = symbol.upper().strip()[:24]
    exch = "BSE" if (exchange or "").upper().strip() == "BSE" else "NSE"
    if not sym:
        raise ValueError("Valid stock symbol is required")
    if quantity <= 0:
        raise ValueError("Quantity must be greater than zero")
    if avg_buy_price < 0:
        raise ValueError("Buy price cannot be negative")

    with _tx() as conn:
        cur = conn.cursor(dictionary=True)
        cur.execute(
            "SELECT whatsapp_user_id FROM whatsapp_portfolios WHERE id = %s AND deleted_at IS NULL LIMIT 1",
            (pid,),
        )
        owner = cur.fetchone()
        if not owner:
            cur.close()
            raise KeyError("Portfolio not found")
        if int(owner["whatsapp_user_id"]) != wa_id:
            cur.close()
            raise PermissionError("Cannot modify another user's portfolio")

        cur.execute(
            "SELECT id, quantity, avg_buy_price FROM whatsapp_portfolio_holdings "
            "WHERE portfolio_id = %s AND symbol = %s LIMIT 1",
            (pid, sym),
        )
        existing = cur.fetchone()
        final_qty = float(quantity)
        final_avg = float(avg_buy_price)

        if existing:
            if mode == "accumulate":
                old_q = float(existing["quantity"] or 0)
                old_p = float(existing["avg_buy_price"] or 0)
                final_qty = old_q + float(quantity)
                final_avg = ((old_q * old_p) + (float(quantity) * float(avg_buy_price))) / final_qty if final_qty > 0 else float(avg_buy_price)
            cur.execute(
                "UPDATE whatsapp_portfolio_holdings SET exchange = %s, quantity = %s, avg_buy_price = %s, "
                "buy_date = %s, notes = %s, updated_at = CURRENT_TIMESTAMP WHERE id = %s",
                (exch, round(final_qty, 4), round(final_avg, 4), buy_date[:24] or None, notes.strip()[:500], existing["id"]),
            )
            hid = str(existing["id"])
        else:
            cur.execute(
                "INSERT INTO whatsapp_portfolio_holdings "
                "(portfolio_id, whatsapp_user_id, symbol, exchange, quantity, avg_buy_price, buy_date, notes) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
                (pid, wa_id, sym, exch, round(final_qty, 4), round(final_avg, 4), buy_date[:24] or None, notes.strip()[:500]),
            )
            hid = str(cur.lastrowid)

        cur.execute("UPDATE whatsapp_portfolios SET updated_at = CURRENT_TIMESTAMP WHERE id = %s", (pid,))
        cur.close()

    return {
        "id": hid,
        "symbol": sym,
        "exchange": exch,
        "quantity": round(final_qty, 4),
        "avg_buy_price": round(final_avg, 4),
        "buy_date": buy_date[:24],
        "notes": notes.strip()[:500],
    }


def remove_whatsapp_portfolio_holding(phone: str, portfolio_id: str, symbol: str) -> bool:
    """Remove a stock entry from a WhatsApp user's portfolio."""
    wa_id = _ensure_whatsapp_user_id(phone)
    pid = portfolio_id[:64]
    sym = symbol.upper().strip()[:24]
    with _tx() as conn:
        cur = conn.cursor()
        cur.execute(
            "DELETE FROM whatsapp_portfolio_holdings WHERE portfolio_id = %s AND whatsapp_user_id = %s AND symbol = %s",
            (pid, wa_id, sym),
        )
        ok = cur.rowcount > 0
        if ok:
            cur.execute("UPDATE whatsapp_portfolios SET updated_at = CURRENT_TIMESTAMP WHERE id = %s", (pid,))
        cur.close()
        return ok
