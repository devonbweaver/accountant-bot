"""Helper to register a Gmail OAuth refresh token in the bot's DB.

Run on the VPS:
    python3 src/gmail_link.py <email> <refresh_token>

Reads the gmail_oauth_client.json for client_id/secret (so the bot can
refresh access tokens later) and writes everything to the gmail_accounts
table. Idempotent — re-running with the same email replaces the token.
"""
from __future__ import annotations
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import gmail_store


def main() -> None:
    if len(sys.argv) != 3:
        print("Usage: python3 src/gmail_link.py <email> <refresh_token>")
        sys.exit(1)

    email = sys.argv[1].strip().lower()
    refresh_token = sys.argv[2].strip()

    client_path = Path("/root/accountant-agent/gmail_oauth_client.json")
    if not client_path.exists():
        print(f"OAuth client JSON not found at {client_path}")
        sys.exit(1)

    with open(client_path) as f:
        data = json.load(f)
    cfg = data.get("installed") or data.get("web") or {}
    client_id = cfg.get("client_id")
    client_secret = cfg.get("client_secret")
    if not (client_id and client_secret):
        print("client_id/client_secret missing from JSON")
        sys.exit(1)

    gmail_store.save_account(
        email=email,
        refresh_token=refresh_token,
        client_id=client_id,
        client_secret=client_secret,
    )
    print(f"✅ Linked {email}")


if __name__ == "__main__":
    main()
