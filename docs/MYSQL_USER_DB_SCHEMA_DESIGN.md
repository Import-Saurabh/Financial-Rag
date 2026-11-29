# Separate MySQL User Database & Chat History Architecture Design

> **Status:** Draft for Review (No migration applied yet; awaiting your sign-off before implementation)  
> **Target Engine:** MySQL 8.0+ (`InnoDB`, `utf8mb4_unicode_ci`)  
> **Database Isolation:** Dedicated `nifty_rag_users` database, strictly separated from the market/RAG database (`ai_hedge_fund`).

---

## 1. Why a Separate User Database?

Currently, market/financial metadata (`rag_companies`, `rag_documents`, `sm_*`) lives in `ai_hedge_fund`, while user accounts (`users.json`), chat transcripts (`chat_history/*.json`), watchlists (`user_watchlists.json`), and WhatsApp state (`whatsapp_credits.json`, `whatsapp_watchlists.json`) live on flat JSON files.

Separating user data into `nifty_rag_users` provides:
1. **Security & PII Isolation:** User credentials, session tokens, WhatsApp phone numbers, and private research chats are isolated from financial filings and public read-heavy RAG tables (separate MySQL credentials, backups, and encryption policies).
2. **Concurrency & Atomicity:** Eliminates race conditions when multiple devices or background alert workers update watchlists, chat sessions, or WhatsApp quotas simultaneously.
3. **Incremental Chat Persistence:** Instead of rewriting an entire user's chat history JSON file on every message, each turn appends only the new row inside an ACID transaction.

---

## 2. Entity-Relationship Overview

```mermaid
erDiagram
    users ||--o{ user_sessions : has
    users ||--o{ chat_sessions : owns
    users ||--o{ user_watchlists : tracks
    users ||--o| whatsapp_users : links_to
    whatsapp_users ||--o{ whatsapp_portfolios : owns
    whatsapp_portfolios ||--o{ whatsapp_portfolio_holdings : contains
    chat_sessions ||--o{ chat_messages : contains
    chat_messages ||--o{ chat_message_sources : cites
    whatsapp_users ||--o{ whatsapp_watchlists : tracks
    whatsapp_users ||--o{ alert_delivery_log : receives
```

---

## 3. Proposed MySQL DDL (`nifty_rag_users`)

```sql
CREATE DATABASE IF NOT EXISTS nifty_rag_users
  CHARACTER SET utf8mb4
  COLLATE utf8mb4_unicode_ci;

USE nifty_rag_users;

-- 1. Core Users (RBAC: 'user' | 'admin')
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

-- 2. Auth Sessions / Token Revocation Registry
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

-- 3. Chat Sessions (Left Sidebar Conversation Threads)
CREATE TABLE IF NOT EXISTS chat_sessions (
    id                  CHAR(36) PRIMARY KEY, -- UUID v4 or deterministic client ID
    user_id             BIGINT UNSIGNED NOT NULL,
    title               VARCHAR(255) NOT NULL DEFAULT 'New chat',
    default_symbol      VARCHAR(24) NULL,
    provider_pref       VARCHAR(64) NOT NULL DEFAULT 'auto',
    is_pinned           TINYINT(1) NOT NULL DEFAULT 0,
    deleted_at          TIMESTAMP NULL, -- Soft delete for audit & undo safety
    created_at          TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at          TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    INDEX idx_chat_sessions_user_list (user_id, deleted_at, is_pinned DESC, updated_at DESC),
    CONSTRAINT fk_chat_session_user FOREIGN KEY (user_id)
        REFERENCES users(id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

-- 4. Chat Messages (Individual User & Assistant Turns)
CREATE TABLE IF NOT EXISTS chat_messages (
    id              BIGINT UNSIGNED AUTO_INCREMENT PRIMARY KEY,
    session_id      CHAR(36) NOT NULL,
    user_id         BIGINT UNSIGNED NOT NULL,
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

-- 5. Grounded Source Citations per Assistant Message (Powers SourceDrawer)
CREATE TABLE IF NOT EXISTS chat_message_sources (
    id              BIGINT UNSIGNED AUTO_INCREMENT PRIMARY KEY,
    message_id      BIGINT UNSIGNED NOT NULL,
    citation_tag    VARCHAR(16) NOT NULL, -- e.g. 'SRC-1', 'SQL-1'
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

-- 6. Web User Watchlists + Per-Category Regulatory Alert Preferences
CREATE TABLE IF NOT EXISTS user_watchlists (
    id                      BIGINT UNSIGNED AUTO_INCREMENT PRIMARY KEY,
    user_id                 BIGINT UNSIGNED NOT NULL,
    symbol                  VARCHAR(24) NOT NULL,
    exchange_pref           ENUM('ALL', 'NSE', 'BSE') NOT NULL DEFAULT 'ALL',
    notify_financial_results TINYINT(1) NOT NULL DEFAULT 1,
    notify_concalls         TINYINT(1) NOT NULL DEFAULT 1,
    notify_annual_reports   TINYINT(1) NOT NULL DEFAULT 1,
    notify_board_meetings   TINYINT(1) NOT NULL DEFAULT 1,
    notify_corp_actions     TINYINT(1) NOT NULL DEFAULT 1,
    created_at              TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE KEY uq_user_watchlist_sym (user_id, symbol),
    INDEX idx_watchlist_symbol (symbol),
    CONSTRAINT fk_wl_user FOREIGN KEY (user_id)
        REFERENCES users(id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

-- 7. WhatsApp Subscribers & Token Quotas (Optionally Linked to Web Account)
CREATE TABLE IF NOT EXISTS whatsapp_users (
    id                  BIGINT UNSIGNED AUTO_INCREMENT PRIMARY KEY,
    phone_e164          VARCHAR(20) NOT NULL,
    linked_user_id      BIGINT UNSIGNED NULL,
    daily_token_limit   INT UNSIGNED NOT NULL DEFAULT 10000,
    tokens_used_today   INT UNSIGNED NOT NULL DEFAULT 0,
    quota_reset_date    DATE NOT NULL,
    is_whitelisted      TINYINT(1) NOT NULL DEFAULT 0,
    is_active           TINYINT(1) NOT NULL DEFAULT 1,
    created_at          TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at          TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    UNIQUE KEY uq_wa_phone (phone_e164),
    CONSTRAINT fk_wa_linked_user FOREIGN KEY (linked_user_id)
        REFERENCES users(id) ON DELETE SET NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

-- 8. WhatsApp Stock Watchlists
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

-- 9. Alert Delivery Idempotency Log (Prevents Duplicate BSE/NSE Pings)
CREATE TABLE IF NOT EXISTS alert_delivery_log (
    id              BIGINT UNSIGNED AUTO_INCREMENT PRIMARY KEY,
    channel         ENUM('whatsapp', 'web_push', 'email') NOT NULL,
    recipient_key   VARCHAR(64) NOT NULL, -- user_id or phone_e164
    alert_id        VARCHAR(32) NOT NULL, -- stable SHA-1 exchange alert ID
    symbol          VARCHAR(24) NOT NULL,
    delivered_at    TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE KEY uq_alert_once (channel, recipient_key, alert_id),
    INDEX idx_alert_log_sym (symbol, delivered_at DESC)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

-- 10. WhatsApp-Only User Portfolios (Multi-portfolio support per WhatsApp subscriber)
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

-- 11. WhatsApp-Only Portfolio Stock Holdings
CREATE TABLE IF NOT EXISTS whatsapp_portfolio_holdings (
    id                  BIGINT UNSIGNED AUTO_INCREMENT PRIMARY KEY,
    portfolio_id        VARCHAR(64) NOT NULL,
    whatsapp_user_id    BIGINT UNSIGNED NOT NULL,
    symbol              VARCHAR(24) NOT NULL,
    exchange            ENUM('NSE', 'BSE') NOT NULL DEFAULT 'NSE',
    quantity            DECIMAL(18,4) NOT NULL DEFAULT 0.0000,
    avg_buy_price       DECIMAL(18,4) NOT NULL DEFAULT 0.0000,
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
```

---

## 4. How Chat History Will Be Implemented (End-to-End Flow)

### A. Connection Pooling & Repository Pattern
- Add `backend/db/user_db.py` with a dedicated `mysql.connector.pooling.MySQLConnectionPool` configured via separate env variables:
  - `USER_DB_HOST`, `USER_DB_PORT`, `USER_DB_NAME=nifty_rag_users`, `USER_DB_USER`, `USER_DB_PASSWORD`, `USER_DB_POOL_SIZE`.
- Wrap all queries with strict tenant isolation (`WHERE user_id = %s` extracted exclusively from the verified auth token, never trusted from request body).

### B. Incremental Write Lifecycle (Optimized for SSE Streaming)
Instead of `POST /api/user/chats` uploading the entire chat JSON array on every message:
1. **Load Sidebar (`GET /api/user/chats?limit=30&cursor=...`):**
   - Queries only `chat_sessions` (`id`, `title`, `updated_at`, `is_pinned`) ordered by `updated_at DESC`. Fast metadata query (<2ms), does NOT load message payloads until clicked!
2. **Open Thread (`GET /api/user/chats/{session_id}`):**
   - Verifies ownership (`user_id`), fetches `chat_messages` (`ORDER BY sequence_no ASC`) joined with `chat_message_sources` to hydrate `[SRC-1]` / `[SQL-1]` drawers identically.
3. **Create Thread / Append Turn During Streaming (`POST /query/stream` or `POST /api/user/chats/{session_id}/messages`):**
   - On message submit:
     1. Upsert `chat_sessions` (`id`, `user_id`, auto-generated `title` from first prompt).
     2. Insert the `user` message immediately with `sequence_no = MAX + 1`.
     3. Stream tokens to the browser in real time over SSE.
     4. On SSE `done` event (even if the user clicks stop early, saving partial answer): inside a single transaction, insert the `assistant` row into `chat_messages` + batch-insert citations into `chat_message_sources`, and touch `chat_sessions.updated_at`.
4. **Rename / Delete (`PATCH` & `DELETE /api/user/chats/{session_id}`):**
   - `PATCH` updates `title` or `is_pinned`.
   - `DELETE` sets `deleted_at = CURRENT_TIMESTAMP` (soft delete so accidental deletion can be recovered and audit logs remain intact).
5. **Search Across Past Research:**
   - Leverage `FULLTEXT KEY ft_message_content (content)` (`MATCH(content) AGAINST(? IN NATURAL LANGUAGE MODE)`) scoped by `user_id` so users can search across months of financial analysis in milliseconds.

### C. Zero-Downtime Migration Plan (After Schema Approval)
1. Provision `nifty_rag_users` schema in MySQL.
2. Run a one-time idempotent migration script (`backend/db/migrate_user_json_to_mysql.py`) importing:
   - `backend/data/users.json` -> `users`
   - `backend/data/chat_history/*.json` -> `chat_sessions`, `chat_messages`, `chat_message_sources`
   - `backend/data/user_watchlists.json` -> `user_watchlists`
   - `backend/data/whatsapp_credits.json` & `whatsapp_watchlists.json` -> `whatsapp_users` & `whatsapp_watchlists`
3. Dual-write verification window, then switch `auth.py`, `user_data.py`, `whatsapp/credits.py`, and `whatsapp/watchlist.py` exclusively to `user_db.py`.
