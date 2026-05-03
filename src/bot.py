"""Accountant Agent — Phase 1.

C1: bot online (done)
C2: SQLite schema with GST + audit log; /income /expense /undo /balance
C3: NL parsing + USD->CAD live + confirmation flow
C4: dashboard + write-off tracker + year-end report

Phase 2 Day 2:
  • Plaid /transactions/sync engine + classifier + Discord ask flow
  • Auto-learning vendor rules from user replies/confirms

Runs as a systemd service on the VPS at /root/accountant-agent.
"""
from __future__ import annotations
import logging
import os
import sys
from pathlib import Path

import discord
from discord import app_commands
from discord.ext import commands
from dotenv import load_dotenv


_HERE = Path(__file__).resolve().parent
load_dotenv(_HERE.parent / ".env")
sys.path.insert(0, str(_HERE))

import db
import commands as bot_commands
import c4 as c4_commands
import cc_reminder
import cc_statement
import digest
import nl as nl_handler
import gmail_poller
import plaid_commands
import plaid_health
import plaid_store
import plaid_sync
import plaid_web

DISCORD_BOT_TOKEN = os.environ["DISCORD_BOT_TOKEN"]
ACCOUNTANT_CHANNEL_ID = int(os.environ["ACCOUNTANT_CHANNEL_ID"])

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    handlers=[logging.StreamHandler(sys.stdout)],
)
log = logging.getLogger("accountant")


intents = discord.Intents.default()
intents.message_content = True            # Required to read message text
intents.messages = True
bot = commands.Bot(command_prefix="!", intents=intents)

# Initialize DB schema on import — idempotent. Order matters: db.init_db()
# creates the base tables first; the others add their own tables and depend
# on the base SQLite file existing.
db.init_db()
plaid_store.ensure_schema()
plaid_health.ensure_schema()
cc_statement.ensure_schema()
log.info("DB initialized at %s", os.environ.get("DB_PATH", "(default)"))

# Validate BOT_OWNER_ID at startup — a typo here silently grants/denies
# state-changing power. Warn loudly if missing or non-numeric (won't refuse
# to boot — that would brick the bot if env is mid-rotation — but the user
# will see it).
_owner_raw = (os.getenv("BOT_OWNER_ID") or "").strip()
if not _owner_raw:
    log.warning("BOT_OWNER_ID NOT SET — Plaid asks, /plaid_backfill, "
                "/plaid_status, and CC statements will all be unusable. "
                "Set it in .env to your Discord user id.")
elif not _owner_raw.isdigit():
    log.warning("BOT_OWNER_ID=%r is not numeric — Discord user IDs are int. "
                "Owner-gated commands will reject everyone.", _owner_raw)

# Register C2 + C4 + Plaid slash commands
bot_commands.register(bot.tree)
c4_commands.register(bot.tree)
plaid_commands.register(bot.tree)


@bot.event
async def on_ready() -> None:
    log.info("Connected as %s (id=%s)", bot.user, bot.user.id if bot.user else "?")
    log.info("Guilds: %s", [g.name for g in bot.guilds])

    # Kick off the Gmail polling background task. Idempotent — only spawn once.
    if not getattr(bot, "_gmail_task_started", False):
        bot.loop.create_task(gmail_poller.poll_loop(bot))
        bot._gmail_task_started = True
        log.info("Gmail polling task scheduled")

    # Start the Plaid web server (link redirect + webhook receiver) once.
    # Set the flag BEFORE the await — discord.py fires on_ready on every
    # reconnect, and a second start_server() would fail with "port in use"
    # but the try/except would leave _plaid_web_started=False, retrying
    # forever. Setting first ensures we attempt exactly once per process.
    if not getattr(bot, "_plaid_web_started", False):
        bot._plaid_web_started = True
        try:
            await plaid_web.start_server(bot)
        except Exception as e:
            log.exception("Plaid web server failed to start: %s", e)

    # Kick off the Plaid transactions sync background task.
    if not getattr(bot, "_plaid_sync_started", False):
        bot.loop.create_task(plaid_sync.run_loop(bot))
        bot._plaid_sync_started = True
        log.info("Plaid sync task scheduled")

    # Kick off the Plaid item health monitor (stale syncs, re-auth, errors).
    if not getattr(bot, "_plaid_health_started", False):
        bot.loop.create_task(plaid_health.run_loop(bot))
        bot._plaid_health_started = True
        log.info("Plaid health monitor scheduled")

    # Kick off the Sunday weekly digest scheduler.
    if not getattr(bot, "_digest_started", False):
        bot.loop.create_task(digest.run_loop(bot))
        bot._digest_started = True
        log.info("Weekly digest scheduler scheduled")

    # Kick off the monthly Capital One statement reminder.
    if not getattr(bot, "_cc_reminder_started", False):
        bot.loop.create_task(cc_reminder.run_loop(bot))
        bot._cc_reminder_started = True
        log.info("CC reminder scheduler scheduled")

    try:
        # Sync per-guild for instant client-side propagation. Global sync
        # can take up to 1 hour to appear in Discord clients.
        total = 0
        for guild in bot.guilds:
            bot.tree.copy_global_to(guild=guild)
            synced = await bot.tree.sync(guild=guild)
            total += len(synced)
            log.info("Synced %d cmd(s) to %s (id=%s)", len(synced), guild.name, guild.id)
        log.info("Total: %d slash command(s) synced", total)
    except Exception as e:
        log.exception("Slash command sync failed: %s", e)

    # Optional restart greeting — only if explicitly enabled to avoid
    # spamming the channel on every restart while we iterate.
    if os.getenv("ANNOUNCE_RESTART", "false").lower() == "true":
        channel = bot.get_channel(ACCOUNTANT_CHANNEL_ID)
        if channel is not None:
            try:
                await channel.send("Accountant restarted — Day 2 online.")
            except discord.Forbidden:
                log.warning("Cannot send to #accountant (id=%s)", ACCOUNTANT_CHANNEL_ID)


@bot.event
async def on_message(message: discord.Message) -> None:
    # Ignore self + other bots
    if message.author == bot.user or message.author.bot:
        return

    # Only respond in the dedicated #accountant channel
    if message.channel.id != ACCOUNTANT_CHANNEL_ID:
        await bot.process_commands(message)
        return

    # Image attachments → CC statement vision pipeline. Handle BEFORE the
    # text check so caption-less screenshots still route correctly.
    if message.attachments:
        for att in message.attachments:
            if (att.content_type or "").startswith("image/"):
                try:
                    await cc_statement.handle_image(bot, message, att)
                except Exception as e:
                    log.exception("CC image handler crashed: %s", e)
                # One image per message routes; ignore any second attachment
                await bot.process_commands(message)
                return

    # Skip empty / pure-mention messages
    text = (message.content or "").strip()
    if not text:
        await bot.process_commands(message)
        return

    # NL parser flow — every non-empty message in #accountant gets parsed
    try:
        await nl_handler.handle_message(bot, message)
    except Exception as e:
        # Log full detail server-side; surface a generic message to Discord.
        # Raw exception strings can leak schema details, file paths, or
        # connection-error fragments containing secrets — even on a private
        # channel, screenshots happen.
        log.exception("NL handler crashed: %s", e)
        try:
            await message.reply(
                "⚠️ Parser hit an error — check VPS logs for detail.",
                mention_author=False,
            )
        except discord.HTTPException:
            pass

    await bot.process_commands(message)


@bot.event
async def on_raw_reaction_add(payload: discord.RawReactionActionEvent) -> None:
    if payload.channel_id != ACCOUNTANT_CHANNEL_ID:
        return
    try:
        await nl_handler.handle_reaction(bot, payload)
    except Exception as e:
        log.exception("Reaction handler crashed: %s", e)


@bot.tree.command(name="ping", description="Health check — confirm the bot is responsive.")
async def ping(interaction: discord.Interaction) -> None:
    latency_ms = round(bot.latency * 1000)
    await interaction.response.send_message(
        f"pong • gateway latency {latency_ms} ms • Phase 1 + Plaid Day 2 online",
        ephemeral=True,
    )


def main() -> None:
    log.info("Starting Accountant bot…")
    bot.run(DISCORD_BOT_TOKEN, log_handler=None)


if __name__ == "__main__":
    main()
