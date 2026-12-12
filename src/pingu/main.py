"""
Ported from the original bot's main.py. Two things worth knowing if
you're comparing against the original:

1. Config moved from config.json + bot.config.get("key") to this
   project's config.py (env-var attributes) -- same values, one system
   instead of two. Anywhere the original said config.get("hoster_role_id")
   this now says config.HOSTER_ROLE_ID, etc.

2. SignupView/SixsSignupView (from the original views.py) and
   thread_date_str/post_to_ongoing (from the original schedule.py) are
   referenced below but not yet ported -- they're the next two pieces.
   This file is otherwise complete and will run once those land.
"""

import asyncio
import logging
import time as _time

import discord
from discord.ext import commands

from pingu import config
import pingu.db as db
from pingu.db import matches as matches_db
from pingu.ui.ui_updater import UIUpdater
from pingu.scheduler import start_scheduler
from pingu.templates.pingu_prompt import PINGU_SYSTEM

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s"
)
log = logging.getLogger("bot")

GUILD_OBJ = discord.Object(id=config.GUILD_ID) if config.GUILD_ID else None

# ── Pingu LLM chatbot ─────────────────────────────────────────────────────────

_pingu_cooldowns     = {}   # user_id -> last response timestamp
_pingu_history       = {}   # user_id -> list of {role, content} dicts (last 5)
_pingu_request_count = 0    # daily request counter
PINGU_COOLDOWN      = 10    # seconds
PINGU_DAILY_LIMIT   = 950   # buffer before Groq's 1000/day limit
PINGU_HISTORY_LEN   = 5     # messages to remember per user


async def _reset_pingu_counter_daily():
    """Reset the daily request counter at midnight UTC."""
    import datetime
    while True:
        now = datetime.datetime.now(datetime.timezone.utc)
        next_midnight = (now + datetime.timedelta(days=1)).replace(
            hour=0, minute=0, second=0, microsecond=0
        )
        wait = (next_midnight - now).total_seconds()
        await asyncio.sleep(wait)
        global _pingu_request_count
        _pingu_request_count = 0
        log.info("Pingu daily request counter reset.")


async def pingu_reply(message, has_hoster_role):
    """Call Groq and reply to a Discord message as Pingu."""
    global _pingu_request_count

    if not config.GROQ_API_KEY:
        return

    from groq import Groq

    if _pingu_request_count >= PINGU_DAILY_LIMIT:
        await message.reply("i'm tired, come back tomorrow", mention_author=False)
        return

    now = _time.time()
    last = _pingu_cooldowns.get(message.author.id, 0)
    if now - last < PINGU_COOLDOWN:
        remaining = int(PINGU_COOLDOWN - (now - last))
        await message.reply(f"chill, ask me again in {remaining}s", mention_author=False)
        return

    _pingu_cooldowns[message.author.id] = now

    content = message.content
    for mention in message.mentions:
        content = content.replace(f"<@{mention.id}>", "").replace(f"<@!{mention.id}>", "")
    content = content.strip()

    if not content:
        await message.reply("yeah? what do you want", mention_author=False)
        return

    history = _pingu_history.get(message.author.id, [])
    hosting_keywords = ("host", "hosting", "schedule", "/host")
    is_hosting_related = any(kw in content.lower() for kw in hosting_keywords)

    name_context = f"The user you are currently talking to is named {message.author.display_name}."

    if is_hosting_related:
        role_context = ("The user you are talking to HAS the hoster role."
                         if has_hoster_role else
                         "The user you are talking to does NOT have the hoster role.")
        system_prompt = PINGU_SYSTEM + f"\n\n{name_context}\n\n{role_context}"
    else:
        system_prompt = PINGU_SYSTEM + f"\n\n{name_context}"

    messages = (
        [{"role": "system", "content": system_prompt}]
        + history
        + [{"role": "user", "content": content}]
    )

    try:
        client = Groq(api_key=config.GROQ_API_KEY)

        def _call():
            # gpt-oss is a reasoning model: max_tokens covers its hidden
            # thinking AND the visible answer. At 200 it could burn the
            # whole budget thinking and return an empty answer, so keep
            # reasoning low and leave plenty of headroom. The 500-char
            # cap below is what actually keeps replies short.
            return client.chat.completions.create(
                model="openai/gpt-oss-120b",
                messages=messages,
                max_tokens=1000,
                reasoning_effort="low",
            ).choices[0].message.content

        response = await asyncio.to_thread(_call)
        response = (response or "").strip()

        if not response:
            # Empty answer (model ran out of budget, or filtered) --
            # Discord rejects empty replies (error 50006), so say
            # something instead, and don't make them wait out the cooldown.
            log.warning("Pingu Groq returned an empty response")
            _pingu_cooldowns.pop(message.author.id, None)
            await message.reply("my brain blanked, ask me again", mention_author=False)
            return

        if len(response) > 500:
            # Cut back to the last complete sentence within the limit
            # rather than mid-word; only fall back to a hard cut if there
            # is no sentence end in the first 200 characters.
            cut = response[:500]
            end = max(cut.rfind(". "), cut.rfind("! "), cut.rfind("? "),
                      cut.rfind(".\n"), cut.rfind("!\n"), cut.rfind("?\n"))
            if cut[-1] in ".!?":
                end = len(cut) - 1
            response = cut[:end + 1] if end >= 200 else cut[:497].rstrip() + "..."

        response = response.replace("@everyone", "@\u200beveryone").replace("@here", "@\u200bhere")

        history.append({"role": "user", "content": content})
        history.append({"role": "assistant", "content": response})
        _pingu_history[message.author.id] = history[-(PINGU_HISTORY_LEN * 2):]

        _pingu_request_count += 1
        await message.reply(response, mention_author=False, allowed_mentions=discord.AllowedMentions.none())
    except Exception as e:
        log.warning(f"Pingu Groq error: {type(e).__name__}: {e}")
        await message.reply("can't talk rn, don't be clingy", mention_author=False)


# ── Bot setup ──────────────────────────────────────────────────────────────

COGS = [
    "pingu.cogs.hosting",       # original /host, /edit, /connect-string, /ping wizard
    "pingu.cogs.host_request",
    "pingu.cogs.manage",
    "pingu.cogs.linking",
    "pingu.cogs.moderation",
    "pingu.cogs.tickets",
]

intents = discord.Intents.default()
intents.message_content = True
intents.members = True

bot = commands.Bot(command_prefix="!", intents=intents, help_command=None)
bot.config = config  # kept for any not-yet-ported code still calling bot.config.get(...)
bot.ongoing_channel = config.ONGOING_CHANNEL_ID
bot._pending_roster = {}  # user_id -> {channel_id, match_id, expires, edit_class}


async def _reregister_persistent_views():
    """
    Discord buttons only stay clickable for as long as the specific View
    object that sent them exists in memory -- a bot restart wipes every
    view from the previous process, mix and opug and fresh pug alike.
    Without this, every button on every match message posted before a
    restart silently stops responding ("didn't respond in time") until
    something ELSE happens to refresh that specific message and
    incidentally re-attaches a fresh view -- which is why this looked
    inconsistent across matches rather than uniformly broken: it was
    really about which messages had gotten touched by something since
    the restart, nothing to do with match type specifically.

    message_id is passed to add_view() so each reconstructed view binds
    to its own specific message, rather than relying purely on globally
    unique custom_ids across every registered view.
    """
    from pingu.views.signup_views import SignupView, SixsSignupView, OPugSignupView, OpenForAllSignupView
    from pingu.views.fresh_pug_manage_views import FreshPugSignupView

    matches = await matches_db.get_all_active_matches()
    count = 0
    for match in matches:
        if not match["message_id"]:
            continue

        match_type = match["type"]
        division = match["division"]

        try:
            if match_type == "mix":
                view = SignupView(match["id"])
            elif match_type == "6s_mix":
                view = SixsSignupView(match["id"])
            elif match_type == "opug":
                if division == "Open For All":
                    view = OpenForAllSignupView(match["id"], is_sixs=False)
                else:
                    view = OPugSignupView(match["id"])
            elif match_type == "6s_opug":
                if division == "Open For All":
                    view = OpenForAllSignupView(match["id"], is_sixs=True)
                else:
                    view = SixsSignupView(match["id"])
            elif match_type in ("fresh_pug", "6s_fresh_pug"):
                view = FreshPugSignupView(match["id"])
            else:
                continue

            bot.add_view(view, message_id=match["message_id"])
            count += 1
        except Exception as e:
            log.warning(f"Failed to re-register view for match #{match['id']} ({match_type}): {e}")

    log.info(f"Re-registered persistent views for {count} active match(es).")


@bot.event
async def setup_hook():
    await db.init_db()
    bot.ui_updater = UIUpdater(bot)
    for cog in COGS:
        try:
            await bot.load_extension(cog)
            log.info(f"Loaded {cog}")
        except Exception as e:
            log.exception(f"Failed to load {cog}")
    await _reregister_persistent_views()


@bot.event
async def on_ready():
    log.info(f"Logged in as {bot.user} ({bot.user.id})")
    start_scheduler(bot)
    asyncio.create_task(_reset_pingu_counter_daily())
    if GUILD_OBJ:
        bot.tree.copy_global_to(guild=GUILD_OBJ)
        synced = await bot.tree.sync(guild=GUILD_OBJ)
    else:
        synced = await bot.tree.sync()
    log.info(f"Synced {len(synced)} commands: {[s.name for s in synced]}")


@bot.event
async def on_message(message):
    await bot.process_commands(message)
    if message.author.bot:
        return

    # Pingu LLM chatbot -- fires when bot is @mentioned (not in DMs), skipped
    # while the author has a pending roster input in flight.
    if (
        not isinstance(message.channel, discord.DMChannel)
        and bot.user in message.mentions
        and message.author.id not in bot._pending_roster
    ):
        has_hoster = (
            any(r.id == config.HOSTER_ROLE_ID for r in message.author.roles)
            if config.HOSTER_ROLE_ID else False
        )
        await pingu_reply(message, has_hoster)
        return

    # Roster input handler -- fires in the mix channel (not DMs). The hoster
    # types their roster as a plain message rather than a modal (modals cap
    # out awkwardly for a 9-line roster); this picks that message up.
    if isinstance(message.channel, discord.DMChannel):
        return

    pending_r = bot._pending_roster.get(message.author.id)
    if not (pending_r and _time.time() < pending_r["expires"]):
        return
    if message.channel.id != pending_r["channel_id"]:
        return

    del bot._pending_roster[message.author.id]

    from pingu.embeds import (
        build_mix_message, build_6s_mix_message, build_opug_message,
        build_6s_opug_message, build_pending_message, build_denied_message,
        build_subs_message, TF2_CLASSES, SIXS_CLASSES, CLASS_EMOJI, SIXS_CLASS_EMOJI,
    )
    # Not yet ported (see module docstring) -- these two land with the
    # schedule.py / views.py port that follows this file.
    from pingu.views.signup_views import SignupView, SixsSignupView
    from pingu.cogs.hosting import thread_date_str, post_to_ongoing

    edit_class = pending_r.get("edit_class")

    try:
        await message.delete()
    except Exception:
        pass

    old_val = new_val = None

    if edit_class:
        match = await matches_db.get_match(pending_r["match_id"])
        is_sixs = match["type"] in ("6s_mix", "6s_opug")
        class_list = SIXS_CLASSES if is_sixs else TF2_CLASSES
        existing = match["host_roster"] or ""
        entries = existing.split("\n") if existing else []
        while len(entries) < len(class_list):
            entries.append("")
        idx = class_list.index(edit_class)
        old_val = entries[idx].strip()
        new_val = message.content.strip()
        entries[idx] = new_val
        await matches_db.update_match_fields(pending_r["match_id"], host_roster="\n".join(entries))
    else:
        from pingu.cogs.hosting import parse_class_ordered_roster
        roster_str = parse_class_ordered_roster(message.content)
        await matches_db.update_match_fields(pending_r["match_id"], host_roster=roster_str)

    match = await matches_db.get_match(pending_r["match_id"])
    signups = await db.signups.get_signups_for_match(pending_r["match_id"])
    pug_role_id = config.PUG_ROLE_ID
    channel = bot.get_channel(pending_r["channel_id"])

    if not channel:
        return

    if edit_class and match["message_id"]:
        try:
            msg = await channel.fetch_message(match["message_id"])
            if match["type"] == "6s_mix":
                content = build_6s_mix_message(match, signups, pug_role_id=pug_role_id)
            elif match["type"] == "6s_opug":
                content = build_6s_opug_message(match, signups, pug_role_id=pug_role_id)
            elif match["type"] == "opug":
                content = build_opug_message(match, signups, pug_role_id=pug_role_id)
            else:
                content = build_mix_message(match, signups, pug_role_id=pug_role_id)
            await msg.edit(content=content)
        except Exception:
            pass

        if match["type"] in ("mix", "6s_mix"):
            ts = int(_time.time())
            is_sixs = match["type"] == "6s_mix"
            emoji_map = SIXS_CLASS_EMOJI if is_sixs else CLASS_EMOJI
            cls_emoji = emoji_map.get(edit_class, edit_class)
            if old_val and new_val:
                edit_line = f"> <t:{ts}:t> \u2014 {cls_emoji}: {old_val} out, {new_val} in"
            elif new_val:
                edit_line = f"> <t:{ts}:t> \u2014 {cls_emoji}: {new_val} added"
            else:
                edit_line = f"> <t:{ts}:t> \u2014 {cls_emoji}: {old_val} removed"

            roster_edit_msg_id = match["roster_edit_msg_id"]
            if roster_edit_msg_id:
                try:
                    edit_msg = await channel.fetch_message(roster_edit_msg_id)
                    await edit_msg.edit(content=edit_msg.content + f"\n{edit_line}")
                except Exception:
                    roster_edit_msg_id = None
            if not roster_edit_msg_id:
                try:
                    new_edit_msg = await channel.send(f"> \U0001f4cb **Roster Edits**\n{edit_line}")
                    await matches_db.set_roster_edit_msg_id(match["id"], new_edit_msg.id)
                except Exception:
                    pass
    else:
        if match["type"] == "6s_mix":
            content_msg = build_6s_mix_message(match, signups, pug_role_id=pug_role_id)
            view = SixsSignupView(match["id"])
            thread_name = f"{match['team_name']} vs Mix 6s \u2014 {match['division']}, {thread_date_str(match['timestamp'])}"
        else:
            content_msg = build_mix_message(match, signups, pug_role_id=pug_role_id)
            view = SignupView(match["id"])
            thread_name = f"{match['team_name']} vs Mix \u2014 {match['division']}, {thread_date_str(match['timestamp'])}"

        msg = await channel.send(content=content_msg, view=view)
        await matches_db.set_message_id(match["id"], msg.id, channel.id)
        log.info(f"Posted mix message for match #{match['id']}: message_id={msg.id}, channel_id={channel.id} ({channel.name})")

        # The "post your roster here within 5 minutes" instructions
        # message has served its purpose now that the real match post is
        # up -- delete it rather than leave it sitting there permanently
        # next to the finished post.
        instructions_msg_id = pending_r.get("instructions_msg_id")
        if instructions_msg_id:
            try:
                old_instructions = await channel.fetch_message(instructions_msg_id)
                await old_instructions.delete()
            except Exception:
                pass

        subs_msg = await channel.send(content=build_subs_message(match, signups))
        await matches_db.set_subs_msg_id(match["id"], subs_msg.id)

        if match["type"] in ("mix", "6s_mix"):
            pending_msg = await channel.send(content=build_pending_message(match, signups))
            denied_msg = await channel.send(content=build_denied_message(match, signups))
            await matches_db.set_pending_msg_id(match["id"], pending_msg.id)
            await matches_db.set_denied_msg_id(match["id"], denied_msg.id)

        try:
            thread = await msg.create_thread(name=thread_name, auto_archive_duration=1440)
            await matches_db.set_thread_id(match["id"], thread.id)
        except Exception:
            pass

        await post_to_ongoing(bot, match["id"], channel.id)


@bot.command()
async def sync(ctx):
    if GUILD_OBJ:
        bot.tree.copy_global_to(guild=GUILD_OBJ)
        synced = await bot.tree.sync(guild=GUILD_OBJ)
    else:
        synced = await bot.tree.sync()
    await ctx.send(f"Synced {len(synced)} commands: {[s.name for s in synced]}")


def main():
    """Entry point for `uv run pingu` (see pyproject.toml [project.scripts])."""
    asyncio.run(bot.start(config.BOT_TOKEN))


if __name__ == "__main__":
    main()