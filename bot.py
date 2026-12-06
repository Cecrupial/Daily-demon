import os
import random
import sqlite3
import logging
from datetime import time
from zoneinfo import ZoneInfo

import aiohttp
import discord
from discord import app_commands
from discord.ext import commands, tasks
from dotenv import load_dotenv

load_dotenv()
TOKEN = os.getenv("DISCORD_TOKEN")
DATABASE = os.getenv("DATABASE_PATH", "daily_demon.sqlite3")
TIMEZONE = ZoneInfo("America/New_York")
API_BASE = "https://gdbrowser.com/api"
DIFFICULTIES = {
    1: "Easy Demon",
    2: "Medium Demon",
    3: "Hard Demon",
    4: "Insane Demon",
    5: "Extreme Demon",
}

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("daily-demon")


def db():
    conn = sqlite3.connect(DATABASE)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS guild_settings (
            guild_id INTEGER PRIMARY KEY,
            channel_id INTEGER NOT NULL
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS recent_levels (
            level_id TEXT PRIMARY KEY,
            selected_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)
    conn.commit()
    return conn


def configured_channels():
    with db() as conn:
        return conn.execute("SELECT guild_id, channel_id FROM guild_settings").fetchall()


def remember_level(level_id: str):
    with db() as conn:
        conn.execute("INSERT OR IGNORE INTO recent_levels(level_id) VALUES (?)", (str(level_id),))
        # Keep a rolling history so repeats are less likely, not impossible.
        conn.execute("""
            DELETE FROM recent_levels
            WHERE level_id NOT IN (
                SELECT level_id FROM recent_levels ORDER BY selected_at DESC LIMIT 100
            )
        """)
        conn.commit()


def recently_used():
    with db() as conn:
        return {row[0] for row in conn.execute("SELECT level_id FROM recent_levels")}


async def fetch_random_demon():
    """Pick a random rated demon using GDBrowser's community API."""
    timeout = aiohttp.ClientTimeout(total=20)
    headers = {"User-Agent": "DailyDemonDiscordBot/1.0 (personal community bot)"}
    async with aiohttp.ClientSession(timeout=timeout, headers=headers) as session:
        # Try several times to avoid a level from the recent history.
        for _ in range(12):
            demon_type = random.randint(1, 5)
            url = f"{API_BASE}/search/*"
            params = {"diff": "-2", "demonFilter": str(demon_type), "page": "0"}
            async with session.get(url, params=params) as response:
                response.raise_for_status()
                data = await response.json(content_type=None)

            if not isinstance(data, list) or not data:
                continue

            # The first result may include the total page count.
            page_count = 1
            try:
                page_count = max(1, min(int(data[0].get("pages", 1)), 999))
            except (AttributeError, TypeError, ValueError):
                pass

            page = random.randrange(page_count)
            if page:
                params["page"] = str(page)
                async with session.get(url, params=params) as response:
                    response.raise_for_status()
                    data = await response.json(content_type=None)

            if not isinstance(data, list):
                continue

            candidates = [
                item for item in data
                if isinstance(item, dict) and item.get("id") and item.get("name")
            ]
            if not candidates:
                continue

            used = recently_used()
            fresh = [item for item in candidates if str(item["id"]) not in used]
            level = random.choice(fresh or candidates)
            level["_daily_demon_type"] = demon_type
            remember_level(str(level["id"]))
            return level

    raise RuntimeError("The Geometry Dash level service did not return a usable demon. Try again later.")


def make_embed(level: dict, challenge_label="Daily Demon"):
    level_id = str(level.get("id", ""))
    name = level.get("name", "Unknown level")
    creator = level.get("author") or level.get("creator") or "Unknown"
    demon_type = int(level.get("_daily_demon_type", 0) or 0)
    difficulty = DIFFICULTIES.get(demon_type, "Demon")
    embed = discord.Embed(
        title=f"🔥 {challenge_label}: {name}",
        description=f"**{difficulty}**\n\nYour Geometry Dash challenge is here. Good luck!",
        color=discord.Color.red(),
        url=f"https://gdbrowser.com/{level_id}",
    )
    embed.add_field(name="Level ID", value=f"`{level_id}`", inline=True)
    embed.add_field(name="Creator", value=creator, inline=True)
    embed.add_field(name="Find the level", value=f"[Open in GDBrowser](https://gdbrowser.com/{level_id})", inline=False)
    embed.set_footer(text="Daily Demon • Beat it, then post your progress!")
    return embed


class DailyDemonBot(commands.Bot):
    async def setup_hook(self):
        await self.tree.sync()
        daily_post.start()


intents = discord.Intents.default()
bot = DailyDemonBot(command_prefix="!", intents=intents)


@bot.event
async def on_ready():
    log.info("Logged in as %s (ID: %s)", bot.user, bot.user.id)


@bot.tree.command(name="setchannel", description="Choose the channel where the daily demon will be posted.")
@app_commands.checks.has_permissions(manage_guild=True)
@app_commands.describe(channel="The channel for daily demon posts")
async def setchannel(interaction: discord.Interaction, channel: discord.TextChannel):
    with db() as conn:
        conn.execute(
            "INSERT INTO guild_settings(guild_id, channel_id) VALUES (?, ?) "
            "ON CONFLICT(guild_id) DO UPDATE SET channel_id=excluded.channel_id",
            (interaction.guild_id, channel.id),
        )
        conn.commit()
    await interaction.response.send_message(
        f"Done! I'll post the daily demon in {channel.mention} every day at **12:00 PM Eastern**.",
        ephemeral=True,
    )


@bot.tree.command(name="daily", description="Show today's random Geometry Dash demon.")
async def daily(interaction: discord.Interaction):
    await interaction.response.defer(thinking=True)
    try:
        level = await fetch_random_demon()
        await interaction.followup.send(embed=make_embed(level, "Random Demon"))
    except Exception as exc:
        log.exception("Could not fetch a demon")
        await interaction.followup.send(f"Couldn't fetch a demon right now: {exc}")


@bot.tree.command(name="nextdemon", description="Generate another random Geometry Dash demon.")
async def nextdemon(interaction: discord.Interaction):
    await interaction.response.defer(thinking=True)
    try:
        level = await fetch_random_demon()
        await interaction.followup.send(embed=make_embed(level, "Bonus Demon"))
    except Exception as exc:
        log.exception("Could not fetch a demon")
        await interaction.followup.send(f"Couldn't fetch a demon right now: {exc}")


@bot.tree.command(name="demonhelp", description="Show Daily Demon bot commands.")
async def demonhelp(interaction: discord.Interaction):
    embed = discord.Embed(title="Daily Demon commands", color=discord.Color.blurple())
    embed.add_field(name="/setchannel #channel", value="Set the channel for the daily post (Manage Server required).", inline=False)
    embed.add_field(name="/daily", value="Get a random demon right now.", inline=False)
    embed.add_field(name="/nextdemon", value="Get another random demon.", inline=False)
    embed.add_field(name="Schedule", value="Automatic post every day at 12:00 PM Eastern Time.", inline=False)
    await interaction.response.send_message(embed=embed, ephemeral=True)


@tasks.loop(time=time(hour=12, minute=0, tzinfo=TIMEZONE))
async def daily_post():
    settings = configured_channels()
    if not settings:
        log.info("No servers have configured a daily demon channel yet.")
        return
    try:
        level = await fetch_random_demon()
        embed = make_embed(level)
    except Exception:
        log.exception("Scheduled demon selection failed")
        return

    for guild_id, channel_id in settings:
        channel = bot.get_channel(channel_id)
        if channel is None:
            try:
                channel = await bot.fetch_channel(channel_id)
            except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                log.warning("Could not access configured channel %s in guild %s", channel_id, guild_id)
                continue
        try:
            await channel.send(content="📅 **Your daily Geometry Dash challenge is here!**", embed=embed)
        except discord.HTTPException:
            log.exception("Could not post to channel %s", channel_id)


@daily_post.before_loop
async def before_daily_post():
    await bot.wait_until_ready()


if __name__ == "__main__":
    if not TOKEN:
        raise RuntimeError("Set DISCORD_TOKEN in your .env file before starting the bot.")
    bot.run(TOKEN)
