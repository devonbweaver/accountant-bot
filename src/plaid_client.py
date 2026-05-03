"""Plaid API wrapper.

Single source of truth for Plaid SDK calls. Auto-selects sandbox vs production
based on PLAID_ENV. All access_tokens are encrypted before being passed to
storage; only this module + storage layer ever sees them in plaintext.
"""
from __future__ import annotations
import logging
import os
from typing import Optional

import plaid
from plaid.api import plaid_api
from plaid.model.country_code import CountryCode
from plaid.model.products import Products
from plaid.model.link_token_create_request import LinkTokenCreateRequest
from plaid.model.link_token_create_request_user import LinkTokenCreateRequestUser
from plaid.model.item_public_token_exchange_request import ItemPublicTokenExchangeRequest
from plaid.model.transactions_sync_request import TransactionsSyncRequest
from plaid.model.accounts_get_request import AccountsGetRequest
from plaid.model.item_remove_request import ItemRemoveRequest
from plaid.model.webhook_verification_key_get_request import WebhookVerificationKeyGetRequest


log = logging.getLogger("accountant.plaid_client")

PLAID_ENV = os.getenv("PLAID_ENV", "sandbox").lower()
PLAID_CLIENT_ID = os.getenv("PLAID_CLIENT_ID", "").strip()
_SECRET_VAR = "PLAID_PRODUCTION_SECRET" if PLAID_ENV == "production" else "PLAID_SANDBOX_SECRET"
PLAID_SECRET = os.getenv(_SECRET_VAR, "").strip()

PLAID_REDIRECT_URI = os.getenv("PLAID_REDIRECT_URI", "").strip() or None
PLAID_WEBHOOK_URL = os.getenv("PLAID_WEBHOOK_URL", "").strip() or None


_HOSTS = {
    "sandbox": plaid.Environment.Sandbox,
    "production": plaid.Environment.Production,
}


def _client() -> plaid_api.PlaidApi:
    if not (PLAID_CLIENT_ID and PLAID_SECRET):
        raise RuntimeError(
            f"Plaid creds missing — set PLAID_CLIENT_ID + {_SECRET_VAR} in .env"
        )
    config = plaid.Configuration(
        host=_HOSTS.get(PLAID_ENV, plaid.Environment.Sandbox),
        api_key={
            "clientId": PLAID_CLIENT_ID,
            "secret": PLAID_SECRET,
        },
    )
    api_client = plaid.ApiClient(config)
    return plaid_api.PlaidApi(api_client)


# ─── Link flow ────────────────────────────────────────────────────────────────

def create_link_token(user_id: str, *, hosted: bool = True) -> dict:
    """Create a Plaid link_token. With hosted=True, response includes the
    hosted_link_url that we hand to the user as a one-click connect link.

    Returns the raw Plaid response dict (link_token, expiration, hosted_link_url).
    """
    # client_name shows up in the Plaid Link UI. BOT_DISPLAY_NAME comes from
    # _user_config.py — change it there.
    from _user_config import BOT_DISPLAY_NAME
    req_kwargs = dict(
        user=LinkTokenCreateRequestUser(client_user_id=user_id),
        client_name=BOT_DISPLAY_NAME,
        products=[Products("transactions")],
        country_codes=[CountryCode("CA"), CountryCode("US")],
        language="en",
    )
    if PLAID_WEBHOOK_URL:
        req_kwargs["webhook"] = PLAID_WEBHOOK_URL
    if PLAID_REDIRECT_URI:
        req_kwargs["redirect_uri"] = PLAID_REDIRECT_URI
    if hosted:
        try:
            from plaid.model.link_token_create_request_hosted_link import (
                LinkTokenCreateRequestHostedLink,
            )
            req_kwargs["hosted_link"] = LinkTokenCreateRequestHostedLink()
        except Exception:
            log.warning("Hosted Link model not available — falling back to non-hosted")

    resp = _client().link_token_create(LinkTokenCreateRequest(**req_kwargs))
    return resp.to_dict()


def exchange_public_token(public_token: str) -> dict:
    """Exchange a Plaid Link public_token for a long-lived access_token + item_id."""
    resp = _client().item_public_token_exchange(
        ItemPublicTokenExchangeRequest(public_token=public_token)
    )
    return resp.to_dict()


# ─── Data sync ────────────────────────────────────────────────────────────────

def transactions_sync(access_token: str, cursor: Optional[str] = None,
                      count: int = 100) -> dict:
    """Incremental transaction sync. Plaid returns added/modified/removed
    relative to the cursor. First call passes cursor=None or empty string.
    """
    req = TransactionsSyncRequest(
        access_token=access_token,
        cursor=cursor or "",
        count=count,
    )
    resp = _client().transactions_sync(req)
    return resp.to_dict()


def accounts_get(access_token: str) -> dict:
    """Fetch the accounts attached to an Item."""
    resp = _client().accounts_get(AccountsGetRequest(access_token=access_token))
    return resp.to_dict()


def item_remove(access_token: str) -> dict:
    """Disconnect an Item (revokes Plaid access). Use on /plaid unlink."""
    resp = _client().item_remove(ItemRemoveRequest(access_token=access_token))
    return resp.to_dict()


# ─── Webhook verification ─────────────────────────────────────────────────────

def get_webhook_verification_key(key_id: str) -> dict:
    """Fetch Plaid's JWK for verifying webhook signatures."""
    resp = _client().webhook_verification_key_get(
        WebhookVerificationKeyGetRequest(key_id=key_id)
    )
    return resp.to_dict()


# ─── Diagnostics ──────────────────────────────────────────────────────────────

def env_summary() -> dict:
    """Return non-secret env summary for logging/health checks."""
    return {
        "env": PLAID_ENV,
        "client_id_prefix": PLAID_CLIENT_ID[:8] + "..." if PLAID_CLIENT_ID else None,
        "has_secret": bool(PLAID_SECRET),
        "webhook_url": PLAID_WEBHOOK_URL,
        "redirect_uri": PLAID_REDIRECT_URI,
    }
