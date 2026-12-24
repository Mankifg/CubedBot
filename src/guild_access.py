from dataclasses import dataclass
from functools import cache

import discord

import src.db as db


def _load_guild_config():
    row = db.load_second_table_idd(8)
    data = row.get("data")
    if isinstance(data, dict):
        return data
    return {}


def primary_guild_id():
    data = _load_guild_config()
    guild_id = data.get("primary_guild_id")
    try:
        return int(guild_id)
    except (TypeError, ValueError):
        return None


def croatian_guild_id():
    data = _load_guild_config()
    guild_id = data.get("croatian_guild_id")
    try:
        return int(guild_id)
    except (TypeError, ValueError):
        return None


def is_primary_guild(guild_id):
    return guild_id == primary_guild_id()


def primary_guild_ids():
    guild_id = primary_guild_id()
    if guild_id is None:
        return []
    return [guild_id]


@dataclass(frozen=True)
class SerbianGuild:
    guild_id: int
    records_channel: int
    userfinder_channel: int


@cache
def serbian_guild():
    # Register commands and enable both targets together at the next startup.
    # Older builds ignore this entire block, even if configured before rollout.
    data = _load_guild_config()
    config = data.get("serbia")
    if config is None:
        return None
    try:
        ids = [
            int(str(config[key])) for key in ("guild_id", "records_channel", "userfinder_channel")
        ]
        if not all(0 < value < 2**64 for value in ids) or ids[0] in ids[1:]:
            raise ValueError
        if str(ids[0]) in {
            str(data.get("primary_guild_id")), str(data.get("croatian_guild_id")),
        }:
            raise ValueError
    except (KeyError, TypeError, ValueError):
        print("[WARN] Invalid Serbian guild configuration, skipping Serbia")
        return None
    return SerbianGuild(*ids)


def shared_guild_ids():
    guild_ids = []
    serbia = serbian_guild()
    for guild_id in (primary_guild_id(), croatian_guild_id(), serbia.guild_id if serbia else None):
        if guild_id is not None and guild_id not in guild_ids:
            guild_ids.append(guild_id)
    return guild_ids


def national_records_country(guild_id):
    serbia = serbian_guild()
    if serbia and guild_id == serbia.guild_id:
        return "Serbia"
    if guild_id is not None and guild_id == croatian_guild_id():
        return "Croatia"
    return "Slovenia"


async def ensure_primary_guild(ctx, bot, *, guild_ids=None):
    guild_id = getattr(ctx, "guild_id", None)
    allowed = is_primary_guild(guild_id) if guild_ids is None else guild_id in guild_ids
    if allowed:
        return True

    q = discord.Embed(
        title="Command unavailable here",
        description="This command is only available in the Slovenian server.",
        color=discord.Colour.orange(),
    )
    await ctx.respond(embed=q, ephemeral=True)
    return False
