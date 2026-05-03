"""Plaid webhook signature verification.

Plaid signs every webhook with an ES256 JWT in the `Plaid-Verification`
header. The JWT's payload contains `request_body_sha256` — a SHA-256 hash
of the raw request body. To verify a webhook is authentic:

  1. Read the JWT from `Plaid-Verification` header.
  2. Decode header (without verification) to extract `kid` (key id).
  3. Fetch the JWK for that kid via /webhook_verification_key/get.
     Cache it (Plaid rotates rarely; reuse for 24h).
  4. Verify the JWT signature using the JWK as an ES256 public key.
  5. Compare `request_body_sha256` claim against SHA256 of actual body.
  6. Reject if `iat` is older than 5 minutes (replay protection).

If any step fails, the webhook is treated as unauthentic — we log + drop.

Reference: https://plaid.com/docs/api/webhooks/webhook-verification/
"""
from __future__ import annotations
import asyncio
import hashlib
import json
import logging
import time
from dataclasses import dataclass
from typing import Optional

import jwt
from jwt.algorithms import ECAlgorithm

import plaid_client


log = logging.getLogger("accountant.plaid_webhook_verify")

# Max accepted clock skew between us and Plaid for the iat (issued-at) claim.
# 5 minutes per Plaid docs; replay attacks beyond this are rejected.
MAX_AGE_SECONDS = 5 * 60

# JWK cache: kid → (public_key, fetched_at_unix). Plaid rotates keys
# infrequently; re-fetching every 24h is plenty.
JWK_CACHE_TTL_SECONDS = 24 * 60 * 60
NEGATIVE_CACHE_TTL_SECONDS = 5 * 60   # how long to remember "kid doesn't exist"
NEGATIVE_CACHE_MAX_ENTRIES = 256       # cap for unknown-kid spam protection

# Cache uses sentinel `None` for negative entries (kid does not exist per Plaid)
_JWK_CACHE: dict[str, tuple[Optional[object], float]] = {}

# Per-kid locks so two concurrent webhooks for the SAME kid de-dup the
# /webhook_verification_key/get call. The dict-of-locks itself is guarded
# by _LOCKS_LOCK so we don't race on lock creation.
_PER_KID_LOCKS: dict[str, asyncio.Lock] = {}
_LOCKS_LOCK = asyncio.Lock()

# Replay protection — remember (iat, body_sha256) tuples we've already
# accepted in the last MAX_AGE_SECONDS window. Bounded.
SEEN_MAX_ENTRIES = 1024
_SEEN_REPLAYS: dict[tuple[int, str], float] = {}
_SEEN_LOCK = asyncio.Lock()


@dataclass
class VerifyResult:
    valid: bool
    reason: str = ""


async def verify(*, header_jwt: Optional[str], body_bytes: bytes) -> VerifyResult:
    """Verify a Plaid webhook. Returns VerifyResult(valid=True/False, reason).
    Safe to call from an async handler.
    """
    if not header_jwt:
        return VerifyResult(False, "missing Plaid-Verification header")

    # 1. Decode header to read kid + alg
    try:
        unverified_header = jwt.get_unverified_header(header_jwt)
    except jwt.exceptions.DecodeError as e:
        return VerifyResult(False, f"malformed JWT header: {e}")

    kid = unverified_header.get("kid")
    alg = unverified_header.get("alg")
    if not kid:
        return VerifyResult(False, "missing kid in JWT header")
    if alg != "ES256":
        return VerifyResult(False, f"unexpected alg {alg!r} (require ES256)")

    # 2. Fetch the public key for this kid (cached)
    try:
        public_key = await _get_public_key(kid)
    except Exception as e:
        log.exception("public_key fetch failed for kid=%s", kid)
        return VerifyResult(False, f"key fetch failed: {e}")
    if public_key is None:
        return VerifyResult(False, f"unknown or expired kid {kid}")

    # 3. Verify the JWT signature + claims (iat ≤ MAX_AGE)
    try:
        # NOTE: PyJWT verifies signature, alg, and (if `iat` present) freshness
        # only when explicitly configured. We disable iss/aud — Plaid doesn't set
        # them — and check iat manually below.
        payload = jwt.decode(
            header_jwt, key=public_key, algorithms=["ES256"],
            options={"verify_signature": True, "verify_iat": False,
                     "require": ["iat"]},
        )
    except jwt.exceptions.InvalidSignatureError:
        return VerifyResult(False, "invalid signature")
    except jwt.exceptions.PyJWTError as e:
        return VerifyResult(False, f"JWT decode error: {e}")

    iat = payload.get("iat")
    try:
        iat_int = int(iat)
    except (TypeError, ValueError):
        return VerifyResult(False, "missing or non-numeric iat")
    age = time.time() - iat_int
    if age > MAX_AGE_SECONDS:
        return VerifyResult(False, f"webhook too old ({int(age)}s)")
    if age < -MAX_AGE_SECONDS:
        return VerifyResult(False, f"webhook iat in future ({int(-age)}s)")

    # 4. Verify body hash matches the claim
    expected_body_sha256 = payload.get("request_body_sha256")
    if not expected_body_sha256:
        return VerifyResult(False, "missing request_body_sha256 claim")
    actual_body_sha256 = hashlib.sha256(body_bytes).hexdigest()
    # Constant-time compare to avoid timing leaks
    if not _ct_eq(expected_body_sha256, actual_body_sha256):
        return VerifyResult(False, "body hash mismatch")

    # 5. Replay protection — same (iat, body_sha256) accepted twice in the
    # 5-minute freshness window means an attacker is replaying a captured
    # payload. Reject the second occurrence.
    if not await _claim_replay_token(iat_int, actual_body_sha256):
        return VerifyResult(False, "duplicate webhook (replay)")

    return VerifyResult(True, "")


async def _claim_replay_token(iat: int, body_sha256: str) -> bool:
    """Try to claim a (iat, body_sha256) pair. Returns True on first sight,
    False if we've already accepted this exact webhook. Auto-purges entries
    older than MAX_AGE_SECONDS."""
    now = time.time()
    async with _SEEN_LOCK:
        # Purge stale
        cutoff = now - MAX_AGE_SECONDS - 30  # small grace
        if len(_SEEN_REPLAYS) > SEEN_MAX_ENTRIES // 2:
            stale = [k for k, t in _SEEN_REPLAYS.items() if t < cutoff]
            for k in stale:
                _SEEN_REPLAYS.pop(k, None)
        # Cap entries — if cache is full of recent items, drop oldest
        if len(_SEEN_REPLAYS) >= SEEN_MAX_ENTRIES:
            oldest_k = min(_SEEN_REPLAYS, key=_SEEN_REPLAYS.get)
            _SEEN_REPLAYS.pop(oldest_k, None)
        key = (iat, body_sha256)
        if key in _SEEN_REPLAYS:
            return False
        _SEEN_REPLAYS[key] = now
        return True


async def _get_public_key(kid: str):
    """Return cached or freshly-fetched ES256 public key for this kid.
    Returns None if Plaid says the key doesn't exist (negative-cached so
    we don't re-fetch known-bad kids on every spam request).

    Uses per-kid locks so concurrent webhooks for the same kid only fire
    one /webhook_verification_key/get call.
    """
    now = time.time()

    # Fast path — read cache without acquiring the per-kid lock
    cached = _JWK_CACHE.get(kid)
    if cached is not None:
        key, fetched_at = cached
        if key is None:
            # Negative cache hit — don't re-fetch in the negative-cache TTL
            if (now - fetched_at) < NEGATIVE_CACHE_TTL_SECONDS:
                return None
        elif (now - fetched_at) < JWK_CACHE_TTL_SECONDS:
            return key

    # Get (or create) the per-kid lock under a brief global lock
    async with _LOCKS_LOCK:
        # Cap the per-kid lock dict to bound memory under unknown-kid spam
        if len(_PER_KID_LOCKS) > NEGATIVE_CACHE_MAX_ENTRIES * 2:
            _PER_KID_LOCKS.clear()
        kid_lock = _PER_KID_LOCKS.setdefault(kid, asyncio.Lock())

    async with kid_lock:
        # Re-check cache inside the per-kid lock — a sibling task may have
        # populated it while we were waiting.
        now = time.time()
        cached = _JWK_CACHE.get(kid)
        if cached is not None:
            key, fetched_at = cached
            if key is None and (now - fetched_at) < NEGATIVE_CACHE_TTL_SECONDS:
                return None
            if key is not None and (now - fetched_at) < JWK_CACHE_TTL_SECONDS:
                return key

        # Fetch fresh — synchronous Plaid SDK call, run in thread
        try:
            resp = await asyncio.to_thread(
                plaid_client.get_webhook_verification_key, kid,
            )
        except Exception as e:
            log.warning("plaid /webhook_verification_key/get failed for kid=%s: %s",
                        kid, e)
            raise

        key_dict = resp.get("key") or {}
        if not key_dict:
            log.warning("plaid returned empty key for kid=%s — negative-caching",
                        kid)
            _negative_cache(kid)
            return None

        try:
            public_key = ECAlgorithm.from_jwk(json.dumps(key_dict))
        except Exception as e:
            log.warning("JWK→key conversion failed for kid=%s: %s", kid, e)
            _negative_cache(kid)
            return None

        # Cap positive cache too
        if len(_JWK_CACHE) > NEGATIVE_CACHE_MAX_ENTRIES * 2:
            _JWK_CACHE.clear()
        _JWK_CACHE[kid] = (public_key, time.time())
        return public_key


def _negative_cache(kid: str) -> None:
    """Record that we asked Plaid for this kid and got nothing — bounded."""
    if len(_JWK_CACHE) > NEGATIVE_CACHE_MAX_ENTRIES * 2:
        _JWK_CACHE.clear()
    _JWK_CACHE[kid] = (None, time.time())


def _ct_eq(a: str, b: str) -> bool:
    """Constant-time string equality."""
    if len(a) != len(b):
        return False
    diff = 0
    for x, y in zip(a, b):
        diff |= ord(x) ^ ord(y)
    return diff == 0
