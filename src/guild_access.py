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
    wr_channel: int | None = None


@cache
def serbian_guild():
    # Register commands and cache channels at startup. Automatic records also
    # require the separate per-source switches in row 3.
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
    wr_channel = config.get("wr_channel")
    if wr_channel is not None:
        try:
            wr_channel = int(str(wr_channel))
            if not 0 < wr_channel < 2**64 or wr_channel in ids:
                raise ValueError
        except ValueError:
            print("[WARN] Invalid Serbian WR channel, skipping Serbian WR delivery")
            wr_channel = None
    return SerbianGuild(*ids, wr_channel=wr_channel)


@cache
def _shared_guild_languages():
    # Resolve at command registration, independently of the weekly delivery channels.
    languages = {}
    serbia = serbian_guild()
    for guild_id, language in (
        (primary_guild_id(), "sl"),
        (croatian_guild_id(), "en"),
        (serbia.guild_id if serbia else None, "en"),
    ):
        if guild_id is not None:
            languages.setdefault(guild_id, language)
    return languages


def shared_guild_ids():
    return list(_shared_guild_languages())


def guild_language(guild_id):
    return _shared_guild_languages().get(guild_id, "sl")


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
