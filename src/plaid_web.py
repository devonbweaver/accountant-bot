"""Tiny aiohttp HTTP server for Plaid callbacks.

Two endpoints:
  GET  /plaid/redirect   — Plaid Link redirects here after user finishes the
                           bank-connect flow (NON-hosted Link only — Hosted
                           Link doesn't redirect; it sends a SESSION_FINISHED
                           webhook instead).
  POST /plaid/webhook    — Plaid pushes notifications here. We dispatch:
                            • LINK / SESSION_FINISHED → fetch public_token via
                              /link/token/get, exchange, store Item + accounts,
                              notify Discord.
                            • TRANSACTIONS / SYNC_UPDATES_AVAILABLE → trigger
                              an incremental sync for the affected Item.
                            • TRANSACTIONS / INITIAL_UPDATE → also trigger
                              sync (initial backfill is now ready).
                            • TRANSACTIONS / HISTORICAL_UPDATE → also trigger
                              sync (older history is now ready).

Runs as a background task inside the Discord bot's asyncio loop. Listens on
a local port; gets exposed publicly via Cloudflare Tunnel ingress rule.

Cloudflare Tunnel setup (one-time, done in CF Zero Trust dashboard):
  Tunnel:           <pick any name>
  Public hostname:  webhook.<your-domain>.com
  Service:          HTTP -> localhost:<PLAID_LOCAL_PORT>

Then set in .env (matching your tunnel hostname):
  PLAID_REDIRECT_URI=https://webhook.your-domain.com/plaid/redirect
  PLAID_WEBHOOK_URL=https://webhook.your-domain.com/plaid/webhook

(Cloudflare Tunnel is one of many ways to expose the local port. ngrok,
fly.io, or any reverse proxy works the same way.)
"""
from __future__ import annotations
import asyncio
import html
import json
import logging
import os
from typing import Optional

import discord
import httpx
from aiohttp import web

import plaid_client
import plaid_health
import plaid_store
import plaid_webhook_verify

# Cap on public_tokens we'll process per SESSION_FINISHED webhook. Plaid
# Hosted Link normally returns 1 token per Item linked; a payload claiming
# more than this is almost certainly forged or buggy.
_MAX_PUBLIC_TOKENS_PER_SESSION = 5


log = logging.getLogger("accountant.plaid_web")

PLAID_LOCAL_PORT = int(os.getenv("PLAID_LOCAL_PORT", "8801"))
ACCOUNTANT_CHANNEL_ID = int(os.getenv("ACCOUNTANT_CHANNEL_ID", "0"))

# Module-level handle to the Discord client — set by start_server() so
# webhook handlers can post into #accountant.
_BOT: Optional[discord.Client] = None


# ─── Plaid raw API helpers (bypass plaid-python SDK gaps) ─────────────────────

def _plaid_base() -> str:
    env = os.getenv("PLAID_ENV", "sandbox").lower()
    return "https://production.plaid.com" if env == "production" else "https://sandbox.plaid.com"


def _secret_var() -> str:
    return "PLAID_PRODUCTION_SECRET" if (os.getenv("PLAID_ENV") or "").lower() == "production" else "PLAID_SANDBOX_SECRET"


async def _link_token_get(link_token: str) -> dict:
    async with httpx.AsyncClient(timeout=20) as client:
        r = await client.post(f"{_plaid_base()}/link/token/get", json={
            "client_id": os.getenv("PLAID_CLIENT_ID"),
            "secret": os.getenv(_secret_var()),
            "link_token": link_token,
        })
    return r.json()


async def _exchange_public_token(public_token: str) -> dict:
    async with httpx.AsyncClient(timeout=20) as client:
        r = await client.post(f"{_plaid_base()}/item/public_token/exchange", json={
            "client_id": os.getenv("PLAID_CLIENT_ID"),
            "secret": os.getenv(_secret_var()),
            "public_token": public_token,
        })
    return r.json()


async def _accounts_get(access_token: str) -> dict:
    async with httpx.AsyncClient(timeout=20) as client:
        r = await client.post(f"{_plaid_base()}/accounts/get", json={
            "client_id": os.getenv("PLAID_CLIENT_ID"),
            "secret": os.getenv(_secret_var()),
            "access_token": access_token,
        })
    return r.json()


async def _post_to_accountant(content: str) -> None:
    if _BOT is None or not ACCOUNTANT_CHANNEL_ID:
        return
    channel = _BOT.get_channel(ACCOUNTANT_CHANNEL_ID)
    if channel is None:
        try:
            channel = await _BOT.fetch_channel(ACCOUNTANT_CHANNEL_ID)
        except discord.HTTPException:
            return
    try:
        await channel.send(content)
    except discord.HTTPException as e:
        log.warning("Failed to post to #accountant: %s", e)


async def health(request: web.Request) -> web.Response:
    return web.json_response({
        "status": "ok",
        "plaid_env": plaid_client.env_summary(),
    })


async def plaid_redirect(request: web.Request) -> web.Response:
    """DEPRECATED — endpoint disabled.

    We exclusively use Hosted Link via SESSION_FINISHED webhooks now. The
    redirect path accepted any `public_token` from query string with no auth
    or state validation — anyone hitting the public Cloudflare URL with a
    crafted token could inject a fake bank Item into the user's books. Kept
    only as a 410 Gone so old links fail loudly.
    """
    log.warning("Discarded request to disabled /plaid/redirect from %s",
                request.remote)
    return _html_response(
        "Endpoint disabled",
        "<p>This endpoint is no longer used. Bank linking now happens via "
        "Hosted Link in Discord. Run <code>/plaid link</code> there.</p>",
        status=410,
    )


async def plaid_webhook(request: web.Request) -> web.Response:
    """Receive Plaid webhook notifications.

    Dispatches:
      LINK / SESSION_FINISHED              → finalize Hosted Link session.
      TRANSACTIONS / SYNC_UPDATES_AVAILABLE → fire incremental sync.
      TRANSACTIONS / INITIAL_UPDATE        → fire sync (initial backfill ready).
      TRANSACTIONS / HISTORICAL_UPDATE     → fire sync (older history ready).
      ITEM / *                             → plaid_health.handle_item_webhook
                                              (PENDING_EXPIRATION, ERROR,
                                              ITEM_LOGIN_REQUIRED, etc.)

    Every webhook is JWT-verified (ES256 signature in Plaid-Verification
    header + body hash + ≤5min freshness + replay protection). There is
    intentionally no env-var bypass — bypassing verification on a public
    endpoint is a vulnerability waiting to happen.
    """
    # Read raw bytes BEFORE parsing JSON — verifier needs the exact bytes
    # Plaid signed. Body size is capped at the aiohttp Application level.
    raw_body = await request.read()
    header_jwt = request.headers.get("Plaid-Verification")

    result = await plaid_webhook_verify.verify(
        header_jwt=header_jwt, body_bytes=raw_body,
    )
    if not result.valid:
        log.warning("Rejected Plaid webhook (invalid JWT): %s", result.reason)
        # Return 200 so Plaid stops retrying — but do NOT process
        return web.json_response({"acknowledged": False,
                                   "error": "verification_failed"})

    try:
        payload = json.loads(raw_body.decode("utf-8")) if raw_body else {}
    except Exception:
        return web.json_response({"error": "bad json"}, status=400)

    webhook_type = payload.get("webhook_type")
    webhook_code = payload.get("webhook_code")
    item_id = payload.get("item_id")
    link_token = payload.get("link_token")
    link_session_id = payload.get("link_session_id")

    log.info("Plaid webhook: type=%s code=%s item=%s link=%s",
             webhook_type, webhook_code, (item_id or "")[:12],
             (link_token or "")[:25])

    # LINK / SESSION_FINISHED — finalize a Hosted Link bank-connect session
    if webhook_type == "LINK" and webhook_code == "SESSION_FINISHED":
        asyncio.create_task(
            _finalize_hosted_link_session(
                link_token=link_token,
                link_session_id=link_session_id,
                payload=payload,
            )
        )
        return web.json_response({"acknowledged": True})

    # ITEM — health/lifecycle events (re-auth needed, errors, etc.)
    if webhook_type == "ITEM" and _BOT is not None:
        try:
            asyncio.create_task(plaid_health.handle_item_webhook(_BOT, payload))
        except Exception as e:
            log.exception("ITEM webhook dispatch failed: %s", e)
        return web.json_response({"acknowledged": True})

    # TRANSACTIONS — any of these mean new data is ready, fire sync.
    # Defenses: (a) reject unknown item_ids (forged webhook tries to force
    # a sync against an Item we don't own), (b) sync_item itself dedupes
    # per-item via _INFLIGHT_ITEMS so spam can't queue unbounded tasks.
    if webhook_type == "TRANSACTIONS" and webhook_code in (
        "SYNC_UPDATES_AVAILABLE", "INITIAL_UPDATE", "HISTORICAL_UPDATE",
        "DEFAULT_UPDATE",  # legacy /transactions/get-style update
    ):
        if item_id and _BOT is not None:
            known_ids = {it["item_id"] for it in plaid_store.list_items(status="active")}
            if item_id not in known_ids:
                log.warning("Plaid webhook for unknown item=%s — rejecting",
                            item_id[:12])
                return web.json_response({"acknowledged": True})
            try:
                # Late import — plaid_sync depends on plaid_store; both already
                # imported in bot.py at startup, so this is just a name lookup.
                import plaid_sync
                asyncio.create_task(plaid_sync.sync_item(_BOT, item_id))
                log.info("Triggered Plaid sync for item=%s via webhook (%s)",
                         item_id[:12], webhook_code)
            except Exception as e:
                log.exception("Failed to schedule Plaid sync from webhook: %s", e)

    return web.json_response({"acknowledged": True})


async def _finalize_hosted_link_session(*, link_token: Optional[str],
                                         link_session_id: Optional[str],
                                         payload: dict) -> None:
    """Pull public_tokens from a finished Hosted Link session, exchange each,
    store the Item + accounts, post a notice in #accountant.

    The webhook payload may include status/public_tokens directly on newer
    API versions; fall back to /link/token/get when missing.
    """
    if not link_token:
        log.warning("SESSION_FINISHED missing link_token — skipping")
        return

    public_tokens: list[str] = []
    direct = payload.get("public_tokens") or payload.get("public_token_list")
    if isinstance(direct, list):
        public_tokens = [str(t) for t in direct if t]
    if not public_tokens:
        try:
            data = await _link_token_get(link_token)
        except Exception as e:
            log.exception("/link/token/get failed: %s", e)
            await _post_to_accountant(
                f"⚠️ Plaid link finished but couldn't fetch session: `{e}`"
            )
            return

        sessions = data.get("link_sessions") or []
        for sess in sessions:
            if sess.get("status") and str(sess["status"]).upper() != "SUCCESS":
                err_evt = next((e for e in (sess.get("events") or [])
                                if e.get("event_name") == "ERROR"), None)
                if err_evt:
                    md = err_evt.get("event_metadata") or {}
                    await _post_to_accountant(
                        f"❌ Plaid link error — {md.get('institution_name','?')}: "
                        f"`{md.get('error_code','?')}` {md.get('error_message','')}"
                    )
                continue
            results = sess.get("results") or {}
            tok = results.get("public_token") or results.get("item_add_result", {}).get("public_token")
            if tok:
                public_tokens.append(tok)
            for tok2 in results.get("public_tokens") or []:
                if tok2:
                    public_tokens.append(tok2)
            # New Plaid response shape: item_add_results: [{public_token, ...}]
            for r in (results.get("item_add_results") or []):
                tok3 = r.get("public_token")
                if tok3:
                    public_tokens.append(tok3)

    if not public_tokens:
        log.info("SESSION_FINISHED with no public_tokens (user cancelled?)")
        await _post_to_accountant(
            "ℹ️ Plaid link session ended without a successful connection. "
            "Try again with a fresh URL if needed."
        )
        return

    # Defensive cap — Plaid Hosted Link normally returns 1 token per Item.
    # A payload with N>5 is almost certainly forged or buggy; cap to bound
    # the work this handler can be coerced into doing.
    if len(public_tokens) > _MAX_PUBLIC_TOKENS_PER_SESSION:
        log.warning("SESSION_FINISHED with %d public_tokens — capping to %d",
                    len(public_tokens), _MAX_PUBLIC_TOKENS_PER_SESSION)
        public_tokens = public_tokens[:_MAX_PUBLIC_TOKENS_PER_SESSION]

    for ptoken in public_tokens:
        try:
            ex = await _exchange_public_token(ptoken)
            access_token = ex.get("access_token")
            item_id = ex.get("item_id")
            if not (access_token and item_id):
                log.warning("Exchange missing fields: %s", ex)
                continue

            accts = await _accounts_get(access_token)
            inst_id = (accts.get("item") or {}).get("institution_id")
            accounts = accts.get("accounts") or []

            plaid_store.save_item(
                item_id=item_id,
                access_token=access_token,
                institution_id=inst_id,
                institution_name=None,
            )
            for a in accounts:
                plaid_store.upsert_account(
                    account_id=a.get("account_id", ""),
                    item_id=item_id,
                    name=a.get("name"),
                    official_name=a.get("official_name"),
                    type_=str(a.get("type") or ""),
                    subtype=str(a.get("subtype") or ""),
                    mask=a.get("mask"),
                    currency=(a.get("balances") or {}).get("iso_currency_code"),
                )

            log.info("Plaid item linked: item_id=%s institution=%s accounts=%d",
                     item_id[:12], inst_id, len(accounts))

            acct_lines = "\n".join(
                f"• {a.get('name','?')} ({a.get('type','?')}/{a.get('subtype','?')})"
                + (f" ····{a.get('mask')}" if a.get('mask') else "")
                for a in accounts
            ) or "(no accounts returned)"
            await _post_to_accountant(
                f"✅ **Plaid item linked** — institution `{inst_id}`\n"
                f"{acct_lines}\n"
                f"Item id: `{item_id[:18]}…`"
            )
        except Exception as e:
            log.exception("Plaid finalize error for token: %s", e)
            await _post_to_accountant(f"⚠️ Plaid finalize error: `{e}`")


def _html_response(title: str, body_html: str, status: int = 200) -> web.Response:
    html = (
        f"<!doctype html><html><head><meta charset='utf-8'><title>{title}</title>"
        f"<style>body{{font-family:-apple-system,BlinkMacSystemFont,sans-serif;"
        f"max-width:560px;margin:80px auto;padding:0 20px;color:#222}}"
        f"code{{background:#f4f4f4;padding:2px 6px;border-radius:4px}}</style>"
        f"</head><body><h1>{title}</h1>{body_html}</body></html>"
    )
    return web.Response(text=html, content_type="text/html", status=status)


def build_app() -> web.Application:
    # Cap request body at 256KB. Plaid webhooks are ~1-3KB. A larger body
    # is either a bug or an attempted DoS — reject before reading into RAM.
    app = web.Application(client_max_size=256 * 1024)
    app.add_routes([
        web.get("/", health),
        web.get("/health", health),
        web.get("/plaid/redirect", plaid_redirect),
        web.post("/plaid/webhook", plaid_webhook),
    ])
    return app


async def start_server(bot: discord.Client) -> web.TCPSite:
    """Start the aiohttp server bound to localhost:PLAID_LOCAL_PORT.
    Cloudflare Tunnel handles public ingress.

    Stash the Discord bot so webhook handlers can post into #accountant.
    """
    global _BOT
    _BOT = bot
    app = build_app()
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, host="127.0.0.1", port=PLAID_LOCAL_PORT)
    await site.start()
    log.info("Plaid web server listening on http://127.0.0.1:%d", PLAID_LOCAL_PORT)
    return site
