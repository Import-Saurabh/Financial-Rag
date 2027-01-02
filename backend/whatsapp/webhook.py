import hashlib
import hmac
import json
import logging
import os
import asyncio
from typing import Optional
from fastapi import APIRouter, Request, Query, BackgroundTasks, HTTPException
from fastapi.responses import PlainTextResponse, JSONResponse

import config.settings as settings_mod
from config.settings import WHATSAPP_VERIFY_TOKEN, WHATSAPP_APP_SECRET
from whatsapp.meta_api import MetaWhatsAppClient
from whatsapp.guardrails import (
    auth_guard,
    rate_limit_check,
    sanitize_input,
    filter_output,
    enforce_grounding,
    add_disclaimer_if_needed,
    quality_gate,
)

log = logging.getLogger(__name__)

router = APIRouter(prefix="/webhook/whatsapp", tags=["whatsapp"])
whatsapp_client = MetaWhatsAppClient()


def _get_verify_token() -> str:
    env_val = os.getenv("WHATSAPP_VERIFY_TOKEN")
    if env_val is not None:
        return env_val.strip()
    return (getattr(settings_mod, "WHATSAPP_VERIFY_TOKEN", "") or WHATSAPP_VERIFY_TOKEN or "").strip()


def _get_app_secret() -> str:
    env_val = os.getenv("WHATSAPP_APP_SECRET")
    if env_val is not None:
        return env_val.strip()
    return (getattr(settings_mod, "WHATSAPP_APP_SECRET", "") or WHATSAPP_APP_SECRET or "").strip()


def _verify_meta_signature(raw_body: bytes, signature_header: Optional[str]) -> None:
    """Verify Meta X-Hub-Signature-256 HMAC-SHA256 header; fail closed if unconfigured or invalid."""
    app_secret = _get_app_secret()
    if not app_secret:
        log.warning("[whatsapp-webhook] WHATSAPP_APP_SECRET is not configured; rejecting webhook POST.")
        raise HTTPException(
            status_code=503,
            detail="WhatsApp webhook app secret is not configured",
        )

    provided = (signature_header or "").strip()
    if not provided.lower().startswith("sha256="):
        log.warning("[whatsapp-webhook] Missing or malformed X-Hub-Signature-256 header.")
        raise HTTPException(
            status_code=403,
            detail="Missing or malformed X-Hub-Signature-256 signature",
        )

    expected = "sha256=" + hmac.new(
        app_secret.encode("utf-8"),
        raw_body,
        hashlib.sha256,
    ).hexdigest()
    if not hmac.compare_digest(provided.lower(), expected.lower()):
        log.warning("[whatsapp-webhook] Invalid X-Hub-Signature-256 signature.")
        raise HTTPException(
            status_code=403,
            detail="Invalid X-Hub-Signature-256 signature",
        )


@router.get("")
async def verify_webhook(
    hub_mode: Optional[str] = Query(None, alias="hub.mode"),
    hub_verify_token: Optional[str] = Query(None, alias="hub.verify_token"),
    hub_challenge: Optional[str] = Query(None, alias="hub.challenge"),
):
    """
    Verification challenge endpoint for Meta WhatsApp Cloud API.
    Configured in the Meta App Dashboard under WhatsApp > Configuration > Callback URL.
    """
    token = _get_verify_token()
    if not token:
        log.warning("[whatsapp-webhook] WHATSAPP_VERIFY_TOKEN is not configured; failing closed.")
        raise HTTPException(
            status_code=503,
            detail="WhatsApp webhook verify token is not configured",
        )

    if hub_mode == "subscribe" and hmac.compare_digest((hub_verify_token or ""), token):
        log.info("[whatsapp-webhook] Webhook successfully verified with Meta.")
        return PlainTextResponse(content=hub_challenge or "", status_code=200)

    log.warning("[whatsapp-webhook] Webhook verification failed. Tokens did not match.")
    raise HTTPException(status_code=403, detail="Verification token mismatch")


async def process_whatsapp_message(from_number: str, message_id: str, message_body: str):
    """
    Background worker that executes RAG pipeline with full guardrail protections.
    """
    t0 = asyncio.get_event_loop().time()

    # 1. Auth Guard (Whitelist verification)
    if not auth_guard(from_number):
        log.warning(f"[whatsapp] Blocked message from unauthorized number: {from_number}")
        return

    # 2. Mark incoming message as read immediately
    if message_id:
        asyncio.create_task(whatsapp_client.mark_as_read(message_id))

    # 3. Rate Limit Check
    allowed, rate_error = rate_limit_check(from_number)
    if not allowed:
        await whatsapp_client.send_text_message(from_number, rate_error or "Rate limit exceeded.")
        return

    # 3b. Token Quota / Credit System (Groq free-tier guardrail)
    from whatsapp.credits import get_credit_manager
    credit_mgr = get_credit_manager()
    has_credits, denial_msg, _ = credit_mgr.check_quota(from_number, estimated_tokens=400)
    if not has_credits:
        log.warning(f"[whatsapp] Token quota reached for {from_number}")
        await whatsapp_client.send_text_message(from_number, denial_msg or "Daily quota reached.")
        return

    # 4. Input Sanitization & Injection Check
    cleaned_query, is_suspicious = sanitize_input(message_body)
    if not cleaned_query:
        return

    log.info(f"[whatsapp] Received query from {from_number}: {cleaned_query!r} (suspicious={is_suspicious})")

    # 5. Quick help / greeting handler
    lower_query = cleaned_query.lower().strip()
    if lower_query in ("hi", "hello", "hey", "help", "/start", "menu"):
        help_text = (
            "👋 *Welcome to FINCEPT Financial Research Assistant!*\n\n"
            "You can query Indian equities, manage your stock portfolios, or track corporate filings:\n\n"
            "📈 *Equity Research:*\n"
            "• _HAL order book outlook and FY25 guidance_\n"
            "• _Apollo Micro Systems latest concall commentary_\n"
            "• _Compare HAL and BEL export platform order pipelines_\n\n"
            "💼 *Portfolio Management (WhatsApp Exclusive):*\n"
            "• `my portfolio` — View holdings, cost basis & live P&L\n"
            "• `create portfolio Defence` — Add a named portfolio\n"
            "• `delete portfolio Defence` — Delete a portfolio\n"
            "• `buy HAL 10 @ 4250` — Log a new stock entry\n"
            "• `update HAL 15 @ 4100` — Overwrite qty & avg buy price\n"
            "• `remove stock HAL` — Delete a stock holding (or `sell 5 HAL`)\n"
            "• `analyze portfolio` — Run AI RAG review on your holdings\n\n"
            "📋 *Watchlist & Concall Alerts:*\n"
            "• `watchlist` — View tracked stocks & upcoming meeting schedules\n"
            "• `track HAL` — Receive alerts for HAL management concalls & filings\n"
            "• `concall schedule` — View all announced corporate meetings\n"
            "• `untrack HAL` — Remove from watchlist\n\n"
            "Simply send your question or command here."
        )
        await whatsapp_client.send_text_message(from_number, help_text)
        return

    # 5a. WhatsApp-Only Portfolio Management Handler
    from whatsapp.portfolio import get_whatsapp_portfolio_manager
    pf_mgr = get_whatsapp_portfolio_manager()
    pf_intent = pf_mgr.detect_portfolio_intent(cleaned_query)

    if pf_intent:
        action = pf_intent["action"]
        log.info(f"[whatsapp] Executing portfolio action '{action}' for {from_number}")
        if action == "help_usage":
            await whatsapp_client.send_text_message(from_number, pf_intent["message"])
            return
        if action == "view":
            reply = pf_mgr.format_portfolios_message(
                from_number, portfolio_name=pf_intent.get("portfolio_name")
            )
            await whatsapp_client.send_text_message(from_number, reply)
            credit_mgr.record_usage(from_number, 50, query="portfolio:view")
            return
        if action == "create_portfolio":
            _, reply, _ = pf_mgr.create_portfolio(
                from_number, pf_intent.get("portfolio_name", "")
            )
            await whatsapp_client.send_text_message(from_number, reply)
            credit_mgr.record_usage(from_number, 50, query="portfolio:create")
            return
        if action == "delete_portfolio":
            _, reply = pf_mgr.delete_portfolio(
                from_number, pf_intent.get("portfolio_name", "")
            )
            await whatsapp_client.send_text_message(from_number, reply)
            credit_mgr.record_usage(from_number, 50, query="portfolio:delete")
            return
        if action == "upsert_stock":
            _, reply = pf_mgr.add_or_update_stock(
                phone=from_number,
                raw_symbol=pf_intent["symbol"],
                quantity=pf_intent["quantity"],
                avg_buy_price=pf_intent["price"],
                exchange=pf_intent.get("exchange", "NSE"),
                portfolio_name=pf_intent.get("portfolio_name"),
                mode=pf_intent.get("mode", "accumulate"),
            )
            await whatsapp_client.send_text_message(from_number, reply)
            credit_mgr.record_usage(from_number, 50, query=f"portfolio:upsert:{pf_intent['symbol']}")
            return
        if action == "remove_stock":
            _, reply = pf_mgr.remove_stock(
                phone=from_number,
                raw_symbol=pf_intent["symbol"],
                portfolio_name=pf_intent.get("portfolio_name"),
                reduce_qty=pf_intent.get("reduce_qty"),
            )
            await whatsapp_client.send_text_message(from_number, reply)
            credit_mgr.record_usage(from_number, 50, query=f"portfolio:remove:{pf_intent['symbol']}")
            return
        if action == "analyze":
            rag_prompt, err_msg = pf_mgr.build_analysis_prompt(
                from_number, portfolio_name=pf_intent.get("portfolio_name")
            )
            if err_msg:
                await whatsapp_client.send_text_message(from_number, err_msg)
                return
            cleaned_query = rag_prompt

    # 5b. Stock Watchlist & Concall Tracking Command Handler
    from whatsapp.watchlist import get_watchlist_manager
    wl_mgr = get_watchlist_manager()
    watchlist_intent = wl_mgr.detect_watchlist_intent(cleaned_query)

    if watchlist_intent:
        cmd, target_sym = watchlist_intent
        log.info(f"[whatsapp] Executing watchlist command '{cmd}' for {from_number} (symbol={target_sym})")
        if cmd == "view":
            reply = wl_mgr.format_watchlist_status(from_number)
        elif cmd == "schedule":
            reply = wl_mgr.format_all_schedules()
        elif cmd == "add" and target_sym:
            ok, msg = wl_mgr.add_to_watchlist(from_number, target_sym)
            reply = msg
        elif cmd == "remove" and target_sym:
            ok, msg = wl_mgr.remove_from_watchlist(from_number, target_sym)
            reply = msg
        else:
            reply = wl_mgr.format_watchlist_status(from_number)

        await whatsapp_client.send_text_message(from_number, reply)
        credit_mgr.record_usage(from_number, 50, query=f"watchlist:{cmd}")
        return

    # 6. Execute RAG Query via Financial RAG Server Core
    try:
        from server import _run_query, QueryRequest

        req = QueryRequest(
            query=cleaned_query,
            symbol=None,
            doc_type="both",
            provider="auto",
        )

        rag_result = await _run_query(req)
        raw_answer = rag_result.get("answer", "")
        sources = rag_result.get("sources", [])

    except Exception as exc:
        log.error(f"[whatsapp] Error running RAG pipeline: {exc}", exc_info=True)
        raw_answer = "⚠️ An error occurred while retrieving company documents. Please try again or rephrase your query."
        sources = []

    # 7. Apply Output Guardrails
    answer = filter_output(raw_answer)
    answer = enforce_grounding(answer, sources)
    answer = add_disclaimer_if_needed(answer)
    final_answer = quality_gate(answer)

    # 8. Send Formatted WhatsApp Response
    elapsed = round(asyncio.get_event_loop().time() - t0, 2)
    log.info(f"[whatsapp] Dispatching reply to {from_number} ({len(final_answer)} chars, {elapsed}s)")
    await whatsapp_client.send_text_message(from_number, final_answer)

    # 8b. Record tokens used towards daily free quota
    tokens_consumed = max(100, (len(cleaned_query) + len(final_answer)) // 4)
    credit_mgr.record_usage(from_number, tokens_consumed, query=cleaned_query)


@router.post("")
async def receive_webhook(request: Request, background_tasks: BackgroundTasks):
    """
    Receives incoming webhook payloads from Meta WhatsApp Cloud API.
    Verifies X-Hub-Signature-256 against WHATSAPP_APP_SECRET before parsing JSON.
    """
    raw_body = await request.body()
    _verify_meta_signature(raw_body, request.headers.get("X-Hub-Signature-256"))

    try:
        data = json.loads(raw_body.decode("utf-8"))
    except Exception:
        return JSONResponse(status_code=400, content={"status": "invalid json"})

    # Check that this is a WhatsApp API notification
    entry_list = data.get("entry", [])
    for entry in entry_list:
        changes = entry.get("changes", [])
        for change in changes:
            value = change.get("value", {})
            messages = value.get("messages", [])
            for msg in messages:
                # We currently process incoming text messages
                msg_type = msg.get("type")
                from_number = msg.get("from")
                msg_id = msg.get("id")

                if msg_type == "text" and from_number:
                    text_body = msg.get("text", {}).get("body", "")
                    background_tasks.add_task(
                        process_whatsapp_message,
                        from_number=from_number,
                        message_id=msg_id,
                        message_body=text_body,
                    )

    return JSONResponse(status_code=200, content={"status": "received"})
