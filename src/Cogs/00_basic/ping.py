import discord
from discord.ext import commands
import time
import subprocess
from src.guild_access import ensure_primary_guild, primary_guild_ids


BUILD_COMMITS_URL = "https://github.com/Mankifg/CubedBot/commits/main/"


def _current_version():
    try:
        return subprocess.check_output(
            ["git", "rev-parse", "--short", "HEAD"],
            text=True,
        ).strip()
    except Exception:
        return "unknown"


def _build_version_link(version):
    return f"[`{version}`]({BUILD_COMMITS_URL})"


async def _respond_suppressing_embeds(ctx, content):
    for kwargs in ({"suppress_embeds": True}, {"suppress": True}, {}):
        try:
            return await ctx.respond(content, **kwargs)
        except TypeError:
            if not kwargs:
                raise
    return None


class PingCog(commands.Cog, name="pping command"):
    def __init__(self, bot: commands.bot):
        self.bot = bot
        self.version = _current_version()

    @discord.command(
        name="ping",
        usage="",
        description="Display the bot's ping.",
        guild_ids=primary_guild_ids(),
    )
    @commands.cooldown(1, 2, commands.BucketType.member)
    async def ping(self, ctx):
        if not await ensure_primary_guild(ctx, self.bot, guild_ids=self.ping.guild_ids):
            return
        ping = self.bot.latency * 1000
        await _respond_suppressing_embeds(
            ctx,
            f"🏓 Pong !  `{int(ping)} ms`\n⚙️ Build: {_build_version_link(self.version)}",
        )


def setup(bot: commands.Bot):
    bot.add_cog(PingCog(bot))
