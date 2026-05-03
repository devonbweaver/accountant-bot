# AGENTS.md

Context file for AI coding assistants (Claude Code, Cursor, Aider, etc.)
helping a user set up or modify this project. If you're a human, read
`README.md` instead.

---

## What this project is

A Discord-native personal accountant bot for self-employed devs. Single
Python process running under systemd. Auto-syncs Plaid bank transactions
+ Gmail receipts + manual entries into a SQLite ledger with Canadian
self-employed tax math (GST split, tax-set-aside %, T2125 line hints).

When the bot can't auto-classify a transaction, it pings the user in
Discord; the user replies once and the bot learns a vendor rule so future
identical transactions auto-classify silently.

**Single-tenant.** One Discord user owns everything. Not a SaaS template.

---

## Read these in order to orient (5 min)

1. **`README.md`** — full setup walkthrough + module map + known limits
2. **`src/_user_config.py`** — the ONE file the user customizes for their
   business. Single source of truth for income sources, vendor allowlists,
   classifier patterns, bot identity
3. **`.env.example`** — every required and optional env var with inline
   comments (what it is + where to get it)
4. **`src/bot.py`** — entry point. Shows what loops start, what handlers
   exist, what schemas get initialized

That's enough context to help with 90% of setup questions and 70% of
modification requests.

---

## Setup priorities (when helping a user deploy)

**Required for the bot to start at all:**
- `DISCORD_BOT_TOKEN` — from Discord Developer Portal
- `ACCOUNTANT_CHANNEL_ID` — Discord channel ID (right-click → Copy ID)
- `BOT_OWNER_ID` — user's Discord user ID (right-click own user → Copy ID)
- `OPENROUTER_API_KEY` — for the LLM parser; bot starts without but NL
  flow returns "unknown" for everything
- `TOKEN_ENCRYPTION_KEY` — 44-char Fernet key. Generate with
  `python3 -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"`
- `PLAID_CLIENT_ID` + `PLAID_SANDBOX_SECRET` (or `PLAID_PRODUCTION_SECRET`)
  — at minimum sandbox to start
- `PLAID_ENV` — `sandbox` or `production`
- `PLAID_WEBHOOK_URL` — must be a public HTTPS URL pointing at the bot's
  port 8801 (use Cloudflare Tunnel)

**Optional (features degrade gracefully if missing):**
- Gmail OAuth — bot still works without it; just no auto-receipt parsing
- `OXR_APP_ID` — Open Exchange Rates; falls back to `FALLBACK_USD_CAD`
  if missing
- `VISION_MODEL` — defaults to `google/gemini-2.5-flash`; can swap to
  `openai/gpt-4o` for the CC OCR

**Order of setup (chronologically minimal-friction):**
1. Discord bot + invite to server
2. Plaid Sandbox keys
3. OpenRouter key
4. Generate encryption key
5. Edit `_user_config.py` with sources + USER_CONTEXT
6. Fill `.env`
7. Set up Cloudflare Tunnel (last, requires the bot to be running locally)
8. Start bot
9. Run the link-token-create snippet from README to connect a bank
10. Optional: Gmail OAuth (steps in README)

---

## Customization map: what's safe to change vs what's not

### ✅ Safe to change without thinking
- **`src/_user_config.py`** — entire file is meant for the user to edit
- **Env vars** in `.env` — change anytime, restart bot
- **Category aliases** in `src/categories.py` — adding aliases is safe
- **Background loop intervals** — env vars `GMAIL_POLL_INTERVAL_SECS`,
  `PLAID_SYNC_INTERVAL_SECS`, `PLAID_HEALTH_INTERVAL_SECS`, etc.

### 🤔 Change carefully
- **`src/categories.py` `CATEGORIES` list** — adding a new category needs
  the LLM prompt in `parser.py` to know about it; existing flows depend
  on the canonical names ("software", "hardware", etc.)
- **`src/db.py` schema** — additive changes (new columns) are fine via
  `ALTER TABLE` in `init_db`; renames break the audit log invariant
- **LLM prompts** in `parser.py`, `receipt_parser.py`, `cc_statement.py` —
  test against your typical messages after changing
- **Plaid classifier patterns** in `_user_config.py` — wrong patterns
  cause silent miscategorization; test with `/plaid_backfill` after

### ⛔ Don't change unless you understand the consequences
- **`src/crypto.py`** — Fernet encryption for at-rest tokens. If you
  rotate the key without re-encrypting, every stored Plaid access_token
  becomes unreadable and every linked bank needs to be reconnected
- **`src/plaid_webhook_verify.py`** — ES256 JWT verification + replay
  protection. Bypassing this on a public endpoint is a real vulnerability
- **`src/core.py` `record_income` / `record_expense`** — the only valid
  paths to write to the ledger. The audit log invariant depends on every
  insert flowing through these
- **`src/db.py` `audit_log` table** — append-only. Never UPDATE or DELETE
  audit rows. Year-end report integrity depends on it

---

## How to verify the bot is working

After a fresh deploy, run through this in order:

1. **Service is up:**
   ```bash
   systemctl is-active accountant-bot
   tail -25 logs/accountant.log
   ```
   Should see: `Connected as ...`, all 5 background loops `scheduled`,
   `Plaid web server listening`, `Synced N slash command(s)`.

2. **Webhook reachable + verifying signatures:**
   ```bash
   curl -X POST https://YOUR-WEBHOOK-URL/plaid/webhook \
     -H "Content-Type: application/json" -d '{"webhook_type":"PING"}'
   # Expect: {"acknowledged": false, "error": "verification_failed"}
   ```
   `verification_failed` means the JWT verifier is correctly rejecting
   unsigned requests.

3. **Body size cap working:**
   ```bash
   curl -o /dev/null -w "%{http_code}\n" -X POST https://YOUR-WEBHOOK-URL/plaid/webhook \
     --data-binary @<(head -c 500000 /dev/urandom | base64)
   # Expect: 413
   ```

4. **Discord NL parser:**
   In `#accountant`, type: `got paid 100 from Client A`
   Bot should reply with a yellow confirmation embed showing the parsed
   amount, source, and GST split. React ✅ to log.

5. **Slash commands synced:**
   In Discord, type `/` — you should see `/income`, `/expense`,
   `/balance`, `/dashboard`, `/writeoffs`, `/yearend`, `/undo`, `/edit`,
   `/plaid_status`, `/plaid_backfill`, `/ping`.

---

## How to read the codebase

- **Background loops** all follow the same pattern: `ensure_schema()` →
  log start → `while True: try/except + sleep`. See `src/digest.py` for
  the cleanest example.
- **Slash commands** all live in `register(tree)` functions. Three
  registrars: `commands.register`, `c4.register`, `plaid_commands.register`.
- **The Q&A flow** is the heart of the bot. Read in order:
  `src/plaid_sync.py:_post_ask` (constructs the ask) →
  `src/nl.py:_maybe_handle_plaid_reply` (handles user's text reply) →
  `src/nl.py:handle_reaction` (handles user's ✅/❌) →
  `src/plaid_store.py:learn_vendor_rule` (the auto-learning).
- **Audit log invariant**: every write to `income` / `expenses` /
  `tax_settings` / `plaid_items` produces an `audit_log` row via
  `db.write_audit`. Never bypass this.

---

## Common modification requests + where to point the user

| User wants… | Edit |
|---|---|
| Add a new income source / client | `src/_user_config.py` `INCOME_SOURCES` |
| Map "alex" → "Acme Corp" | `src/_user_config.py` `SOURCE_ALIASES` |
| Add a new SaaS sender to Gmail watch list | `src/_user_config.py` `RECEIPT_SENDER_DOMAINS` |
| Change the bot's name in Plaid Link UI | `src/_user_config.py` `BOT_DISPLAY_NAME` |
| Change tax % / province / GST rate | Discord: `set tax aside to 32%`, etc. — settings stored in DB |
| Add a new expense category | `src/categories.py` (and update parser prompt) |
| Change weekly digest day/time | env vars `DIGEST_DAY_OF_WEEK`, `DIGEST_HOUR_MT` |
| Change CC reminder day | env var `CC_REMINDER_DAY_OF_MONTH` |
| Use GPT-4o for CC OCR instead of Gemini | env var `VISION_MODEL=openai/gpt-4o` |
| Add a new slash command | New file or extend `src/commands.py`; register in `bot.py` |

---

## License + attribution

MIT. Built by [@devonbweaver](https://github.com/devonbweaver).
