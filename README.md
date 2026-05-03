# Accountant Bot

A Discord-native personal accountant bot for self-employed devs. Lives in
your Discord server, talks to you in natural language, and quietly does
your books in the background:

- 🏦 **Auto-syncs bank transactions** via Plaid (any bank Plaid supports)
- 📧 **Parses email receipts** (SaaS subs, hardware, hosting) via Gmail polling + LLM
- 📷 **OCRs credit-card statement screenshots** via Gemini Flash vision (for CCs Plaid can't reach)
- 💬 **Asks you in Discord** when it can't auto-classify a transaction
- 🧠 **Learns your vendor patterns** so it stops asking after one answer
- 🍁 **Canadian self-employed tax-aware** — GST split, tax set-aside %, T2125 line hints
- 📊 **Weekly digest** every Sunday morning with income / expenses / pending items
- 🔒 **Plaid webhooks ES256 JWT-verified** with replay protection + body-size cap
- 🩺 **Item health monitor** — pings you when sync stalls or 90-day re-auth is due

Single-tenant. Built for one user (you, in your private Discord server).
Not a SaaS.

> **Heads up:** the GST math, T2125 references, and tax-set-aside defaults
> are written for **Canadian self-employed** users. The code works fine
> elsewhere but you'll want to adjust the tax math (`src/money.py`,
> `src/db.py` defaults) for your jurisdiction.

---

## Architecture (one paragraph)

A `discord.py` bot runs as a single Python process under systemd. On
startup it spawns 5 background loops (Gmail poll, Plaid sync, Plaid health
monitor, Sunday digest, monthly CC reminder) and an aiohttp server on
`localhost:8801` to receive Plaid webhooks (you expose that port publicly
via Cloudflare Tunnel / ngrok / fly proxy / whatever). New Plaid
transactions get classified — silent for clear cases (transfers, interest,
CC bill payments), pre-filled when a Gmail receipt matches the same
amount + date, or `@`-pinged in `#accountant` for genuinely unknown ones.
You reply once in Discord; the bot logs the expense + auto-learns a
vendor rule so future identical transactions auto-classify silently.
Everything writes to a single SQLite (WAL) file with an append-only audit
log.

---

## What you need before starting

| | |
|---|---|
| A Discord server you control | Free; create one if needed |
| A VPS (or any always-on Linux box) | Tested on Hetzner Debian; any Python 3.12 host works |
| A domain you can put a CNAME under | Required for the public Plaid webhook URL |
| A Plaid developer account | https://plaid.com/docs/quickstart — start in Sandbox; Production approval is free + instant |
| An OpenRouter account | https://openrouter.ai — needed for LLM calls (Claude Haiku for receipts, Gemini Flash for CC vision) |
| Gmail account(s) you receive receipts at | Standard Gmail OAuth flow; you can connect multiple |
| (Optional) Open Exchange Rates API key | For live USD→CAD conversion. Free tier is fine |

---

## Setup walkthrough

### 1. Create the Discord bot

1. Go to https://discord.com/developers/applications → **New Application**
2. **Bot** tab → **Reset Token** → save the token (this is `DISCORD_BOT_TOKEN`)
3. **Bot** tab → enable **MESSAGE CONTENT INTENT** (the bot needs this to read message text)
4. **OAuth2 → URL Generator**:
   - Scopes: `bot`, `applications.commands`
   - Bot permissions: `Send Messages`, `Read Message History`, `Add Reactions`,
     `Manage Messages` (last one is for cleanup)
5. Copy the generated URL, open it, invite the bot to your server
6. In your Discord server, create a channel named `#accountant` (or anything;
   just need its ID)
7. Right-click the channel → **Copy Channel ID** (this is `ACCOUNTANT_CHANNEL_ID`).
   If you don't see "Copy Channel ID", enable Developer Mode in Discord settings.
8. Right-click your own user → **Copy User ID** (this is `BOT_OWNER_ID`).
   Only this user can confirm Plaid asks / approve CC statement uploads.

### 2. Get a Plaid account

1. Sign up at https://dashboard.plaid.com/signup
2. Start in **Sandbox** mode (free, no approval needed) for testing
3. **Team Settings → Keys** — copy `client_id`, `Sandbox secret`, and later
   `Production secret`
4. **Team Settings → API** → set the **Webhook URL** to
   `https://<your-domain>/plaid/webhook` (you'll set up the domain in step 5)
5. (Once you're testing for real) Apply for **Production access** via the
   dashboard. Approval is usually instant.

### 3. Get an OpenRouter API key

1. Sign up at https://openrouter.ai
2. **Keys** → create one → save it as `OPENROUTER_API_KEY`
3. Top up a few dollars in credits — at this app's volumes it's basically
   free (~$1/month for typical usage)
4. Default models used:
   - `anthropic/claude-haiku-4-5-20251001` — receipt classifier + NL parser
   - `google/gemini-2.5-flash` — CC statement vision (configurable via `VISION_MODEL`)

### 4. Set up Gmail OAuth (optional but recommended)

This is what lets the bot auto-detect SaaS receipts.

1. https://console.cloud.google.com → create a project (or use an existing one)
2. Enable **Gmail API** for the project
3. **OAuth consent screen** → External, Testing mode, add yourself as a test user
4. Add the scope `https://www.googleapis.com/auth/gmail.readonly`
5. **Credentials** → Create Credentials → **OAuth client ID** → Desktop app
6. Download the JSON; save it as `gmail_oauth_client.json` in the project root
   (this file is gitignored — never commit it)
7. After deploying, run on the VPS:
   ```bash
   .venv/bin/python -c "
   from google_auth_oauthlib.flow import InstalledAppFlow
   flow = InstalledAppFlow.from_client_secrets_file(
       'gmail_oauth_client.json',
       ['https://www.googleapis.com/auth/gmail.readonly'])
   creds = flow.run_local_server(port=0)
   print('refresh_token:', creds.refresh_token)
   "
   ```
8. Use the printed refresh_token:
   ```bash
   .venv/bin/python src/gmail_link.py your.email@gmail.com <refresh_token>
   ```
9. Repeat steps 7-8 for each Gmail account you want connected.

### 5. Expose the local webhook port publicly

Plaid needs to POST to a public HTTPS URL when transactions update. The
bot binds to `localhost:8801` — you need to expose that port.

**Cloudflare Tunnel (recommended, free, no inbound port):**
1. Add your domain to Cloudflare
2. **Zero Trust → Networks → Tunnels** → create a tunnel
3. Run the tunnel daemon on your VPS (Cloudflare gives you the install command)
4. Add a public hostname: `webhook.yourdomain.com` → service `HTTP://localhost:8801`
5. Set in `.env`:
   ```
   PLAID_WEBHOOK_URL=https://webhook.yourdomain.com/plaid/webhook
   PLAID_REDIRECT_URI=https://webhook.yourdomain.com/plaid/redirect
   ```

**Alternatives:** ngrok (paid for stable URLs), fly.io proxy, traefik on
your own VPS, nginx reverse proxy with Let's Encrypt — anything that
terminates HTTPS and forwards to `localhost:8801`.

### 6. Generate the at-rest encryption key

```bash
python3 -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
```

Save the output as `TOKEN_ENCRYPTION_KEY` in `.env`. **Back this up
somewhere safe** (password manager works) — losing it means you can't
decrypt your stored Plaid access tokens, and you'll have to re-link
your bank.

### 7. Customize for your business

Edit **`src/_user_config.py`** — this is the single place to set your
business-specific data without touching the rest of the code:

```python
INCOME_SOURCES = ["Client A", "Client B", "Freelance", "Other"]

SOURCE_ALIASES = {
    "alex": "Acme Corp",   # so typing "alex paid me" logs as "Acme Corp"
    "ss":   "Side Studio",
}

RECEIPT_SENDER_DOMAINS = (
    "anthropic.com", "openai.com", "github.com", "vercel.com",
    # ...add the vendors you receive receipts from
)

USER_CONTEXT = "a Canadian self-employed individual (Alberta, GST-registered)"
BOT_DISPLAY_NAME = "Personal Accountant"   # shown in the Plaid Link UI
```

### 8. Deploy

```bash
# On your VPS, as a non-root user (recommended):
git clone https://github.com/devonbweaver/accountant-bot.git /opt/accountant-bot
cd /opt/accountant-bot

# Python 3.12+ required
python3.12 -m venv .venv
.venv/bin/pip install -r requirements.txt

cp .env.example .env
chmod 600 .env
# Fill in every value from the steps above

mkdir -p data logs

# Install systemd unit (edit User= and WorkingDirectory= in the unit first
# if you put the project somewhere other than /opt/accountant-bot)
sudo cp deploy/accountant-bot.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now accountant-bot

# Watch the startup
journalctl -u accountant-bot -f
# or
tail -f logs/accountant.log
```

You should see:
```
Connected as YourBot#1234 (id=...)
Gmail polling task scheduled
Plaid web server listening on http://127.0.0.1:8801
Plaid sync task scheduled
Plaid health monitor scheduled
Weekly digest scheduler scheduled
CC reminder scheduler scheduled
Synced N slash command(s) to <your guild>
```

### 9. Connect your bank via Plaid

1. Generate a Plaid Hosted Link URL (for now, manually — a `/plaid_link`
   slash command is on the roadmap):
   ```bash
   .venv/bin/python -c "
   import os, json, httpx
   from dotenv import load_dotenv; load_dotenv('.env')
   env = os.getenv('PLAID_ENV', 'sandbox').lower()
   base = 'https://production.plaid.com' if env == 'production' else 'https://sandbox.plaid.com'
   secret_var = 'PLAID_PRODUCTION_SECRET' if env == 'production' else 'PLAID_SANDBOX_SECRET'
   r = httpx.post(f'{base}/link/token/create', json={
       'client_id': os.getenv('PLAID_CLIENT_ID'),
       'secret': os.getenv(secret_var),
       'user': {'client_user_id': 'me'},
       'client_name': 'Personal Accountant',
       'products': ['transactions'],
       'country_codes': ['US', 'CA'],
       'language': 'en',
       'webhook': os.getenv('PLAID_WEBHOOK_URL'),
       'hosted_link': {},
   }, timeout=20).json()
   print('Link URL:', r['hosted_link_url'])
   print('Expires:', r['expiration'])
   "
   ```
2. Open the URL → pick your bank → complete the auth flow
3. Within ~30 seconds you should see `✅ Plaid item linked` post in
   `#accountant`. The bot is now syncing your transactions.

### 10. Try it

In your `#accountant` channel:

- `got paid 900 from Client A` → bot replies with confirmation embed → ✅
- `bought a chatgpt sub for 20` → confirmation → ✅
- `dashboard` → month-to-date + YTD totals
- `/income`, `/expense`, `/balance`, `/dashboard`, `/writeoffs`, `/yearend`,
  `/plaid_status`, `/plaid_backfill` — all available as slash commands

When a new bank transaction lands that the bot can't auto-classify, it'll
@-mention you with the amount + date + bank-supplied label. Reply with a
short description, the bot logs it as an expense and remembers the
vendor for next time.

For credit cards Plaid can't reach (Capital One Canada is the canonical
example): drop a screenshot of the statement in `#accountant`. Within ~3
seconds the bot extracts every line and shows you a bulk-confirm embed.
✅ logs all the business lines.

---

## Slash commands

| | |
|---|---|
| `/income` | Log income manually |
| `/expense` | Log expense manually |
| `/balance` | Quick income/expense snapshot |
| `/dashboard` | Month-to-date + FYTD totals, top 5 expenses, GST owing |
| `/writeoffs` | Per-category deductible breakdown |
| `/yearend [year]` | Full report + .txt attachment with T2125 hints |
| `/undo` | Void the most recent entry |
| `/edit` | Amend a logged entry |
| `/plaid_status` | Per-item snapshot (institution, accounts, tx breakdown) |
| `/plaid_backfill [days] [max_items]` | Surface skipped backlog as live asks |
| `/ping` | Health check |

---

## Background loops

| Loop | Cadence | What |
|---|---|---|
| Gmail poll | 15 min | Pull unseen receipt-like email, post pending confirms |
| Plaid sync | 30 min | Drain `/transactions/sync` per item, classify + route |
| Plaid health | 6 h | Stale + error + 90-day re-auth alerts |
| Sunday digest | 1 h check, fires Sun 09:00 local | Weekly income/expense/GST summary |
| CC reminder | 1 h check, fires day-N 09:00 local | "Drop your CC statement screenshot" |

---

## Module map

| Module | What |
|---|---|
| `src/_user_config.py` | **EDIT THIS** — your business sources, allowlists, bot name |
| `src/bot.py` | Discord client + background task scheduler |
| `src/db.py` | SQLite schema (income, expenses, audit_log, settings) |
| `src/core.py` | `record_income` / `record_expense` — only valid write paths |
| `src/categories.py` | Expense categories + GST-exempt flags + deductible % |
| `src/money.py` | Integer-cents math, GST split, FX rate apply |
| `src/fx.py` | Open Exchange Rates wrapper, per-date DB cache |
| `src/parser.py` | Claude Haiku NL parser (intent extraction) |
| `src/nl.py` | Discord message + reaction handler, Plaid Q&A reply flow |
| `src/queries.py` | Read-only query embeds (`/dashboard`, `/writeoffs`, …) |
| `src/commands.py` | Base slash commands (`/income`, `/expense`, `/balance`) |
| `src/c4.py` | Dashboard / write-off / year-end commands |
| `src/crypto.py` | Fernet encryption for at-rest Plaid access tokens |
| `src/plaid_client.py` | Plaid SDK wrapper |
| `src/plaid_store.py` | Plaid items / accounts / transactions / vendor rules |
| `src/plaid_classifier.py` | silent/prefill/ask routing rules |
| `src/plaid_sync.py` | `/transactions/sync` drainer + Discord ask poster |
| `src/plaid_web.py` | aiohttp webhook receiver |
| `src/plaid_webhook_verify.py` | ES256 JWT verification + replay protection |
| `src/plaid_health.py` | Item health monitor + ITEM webhook handler |
| `src/plaid_commands.py` | `/plaid_backfill`, `/plaid_status` |
| `src/gmail_poller.py` | Gmail polling, receipt → pending |
| `src/gmail_store.py` | Gmail accounts + seen-message dedup |
| `src/gmail_link.py` | One-shot helper to register a Gmail account |
| `src/receipt_parser.py` | Claude Haiku receipt classifier |
| `src/cc_statement.py` | CC screenshot vision pipeline |
| `src/cc_reminder.py` | Monthly statement reminder |
| `src/digest.py` | Sunday weekly digest |
| `deploy/accountant-bot.service` | systemd unit |

---

## Known limitations

This is a personal-tooling-grade project, not a SaaS. Things you should
know:

- **No DB backup built in.** `data/accountant.db` IS your books. Set up
  Litestream → S3, or any nightly cron, before you have meaningful data
  in there.
- **Floats for amounts in some paths.** Money math is integer cents
  internally, but Plaid amounts come in as floats and there's a tiny
  rounding edge case (~$0.05/year drift estimate).
- **No `/plaid_rules` command.** Misfired vendor rules require SSH +
  `sqlite3` edit. List + delete from Discord is on the roadmap.
- **No Plaid `removed[]` cascade.** When Plaid removes a tx (duplicate,
  fraud reversal) after you already confirmed it as an expense, the
  expense stays on the books.
- **Tax math is Canadian-specific.** Non-Canadian users will need to
  adjust GST→VAT/HST/sales-tax in `money.py` and the tax_settings
  defaults in `db.py`.
- **The 10-minute pending TTL** is short. If you don't see a Plaid ask in
  Discord for 10+ minutes, it gets demoted to `skipped`. Use
  `/plaid_backfill` to resurrect.

---

## License

MIT — do whatever you want, no warranty. See `LICENSE`.

---

## Credits

Built by [@devonbweaver](https://github.com/devonbweaver). Companion
private repo (`accountant-agent`) is the live deployment with personal
config. This repo is the same architecture, generic.
