"""At-rest encryption for sensitive tokens (Plaid access tokens, etc.).

Uses Fernet (symmetric AES-128 in CBC + HMAC-SHA256). Key lives in .env
under TOKEN_ENCRYPTION_KEY. Loss of that key makes encrypted blobs
unrecoverable — back it up before rotating.

Plaid security questionnaire commits to encrypting "sensitive consumer data"
at-rest; this module is the implementation of that commitment.
"""
from __future__ import annotations
import os

from cryptography.fernet import Fernet, InvalidToken


_KEY = os.getenv("TOKEN_ENCRYPTION_KEY", "").encode().strip()
if not _KEY:
    raise RuntimeError(
        "TOKEN_ENCRYPTION_KEY missing from environment. Generate via "
        "`python -c 'from cryptography.fernet import Fernet; "
        "print(Fernet.generate_key().decode())'` and add to .env."
    )

_FERNET = Fernet(_KEY)


def encrypt(plaintext: str) -> str:
    """Encrypt a string. Returns base64-urlsafe ciphertext as ASCII string."""
    if plaintext is None:
        return ""
    return _FERNET.encrypt(plaintext.encode("utf-8")).decode("ascii")


def decrypt(ciphertext: str) -> str:
    """Decrypt a Fernet ciphertext. Raises InvalidToken on bad data/key."""
    if not ciphertext:
        return ""
    return _FERNET.decrypt(ciphertext.encode("ascii")).decode("utf-8")


def safe_decrypt(ciphertext: str) -> str | None:
    """Best-effort decrypt — returns None on bad data/key instead of raising."""
    try:
        return decrypt(ciphertext)
    except (InvalidToken, ValueError):
        return None
