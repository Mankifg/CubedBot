import discord
from discord.ext import commands, tasks
import requests

from datetime import datetime as dt
import datetime
from datetime import timedelta
import time
import asyncio
from collections import Counter

import src.db as db
from src.hardstorage import *

import src.wca_function as wca_function
from src.guild_access import serbian_guild, shared_guild_ids

COMP_URL = "https://www.worldcubeassociation.org/competitions/{}"
REGISTERED_URL = "https://www.worldcubeassociation.org/api/v1/competitions/{}/registrations"
NUMBER_OF_DAYS_TO_SEARCH = 7


def convert_to_abbreviated_form(full_name):
    name_parts = full_name.strip().split()
    if len(name_parts) < 2:
        raise ValueError("Full name must include at least a first name and a surname.")
    first_names_and_middle = name_parts[:-1]
    last_surname = name_parts[-1]
    abbreviated_names = [name[0].upper() + '.' for name in first_names_and_middle]
    return " ".join(abbreviated_names + [last_surname.capitalize()])


def max_len_in_collum(data):
    return [max(len(str(element)) for element in column) for column in zip(*data)]

def valid_time(time):
    if time is None:
        return False
    try:
        dt.strptime(time, '%Y-%m-%d')
    except ValueError:
        return False

    return True

def _sl_count_form(count):
    last_two = count % 100
    if last_two == 1:
        return "one"
    if last_two == 2:
        return "two"
    if last_two in (3, 4):
        return "few"
    return "many"


def _number_text(language, count):
    return str(count)


def _localize_competitor_label(language, count):
    if language == "sl":
        form = _sl_count_form(count)
        if form == "one":
            return "tekmovalec"
        if form == "two":
            return "tekmovalca"
        if form == "few":
            return "tekmovalci"
        return "tekmovalcev"
    return "competitor" if count == 1 else "competitors"


def _localize_competitions_label(language, count):
    if language == "sl":
        form = _sl_count_form(count)
        if form == "one":
            return "tekmovanje"
        if form == "two":
            return "tekmovanji"
        if form == "few":
            return "tekmovanja"
        return "tekmovanj"
    return "competition" if count == 1 else "competitions"

def _weekly_copy(language, country_code):
    country_name = wca_function.COUNTRIES_DICT.get(country_code.upper(), country_code.upper())
    if language == "sl":
        return {
            "title": "Iskalec tekmovanj",
            "period": "Obdobje",
            "competitions": f"Tekmovanja, kjer so prijavljeni tekmovalci regije: {country_code.title()} - {country_name}",
            "stats": "Statistika",
            "stats_value": lambda competitions_count, elapsed: f"Skenirano: {_number_text('sl', competitions_count)} {_localize_competitions_label('sl', competitions_count)}. Čas: {elapsed} sec",
            "empty": "Ni rezultatov.",
            "part": lambda idx: f"{idx}. del",
        }
    return {
        "title": "Competition Scanner",
        "period": "Period",
        "competitions": f"Competitions with registered competitors from: {country_code.upper()} - {country_name}",
        "stats": "Statistics",
        "stats_value": lambda competitions_count, elapsed: f"Scanned: {_number_text('en', competitions_count)} {_localize_competitions_label('en', competitions_count)}. Time: {elapsed} sec",
        "empty": "No results.",
        "part": lambda idx: f"Part {idx}",
    }

def _load_weekly_targets():
    row = db.load_second_table_idd(7)
    data = row.get("data")
    if not isinstance(data, dict):
        return []

    targets = data.get("userfinder_targets")
    if isinstance(targets, list):
        targets = [target for target in targets if isinstance(target, dict)]
        serbia = serbian_guild()
        if serbia and not any(target.get("key") == "rs" for target in targets):
            targets.append({
                "key": "rs", "guild_id": serbia.guild_id, "channel": serbia.userfinder_channel,
                "country": "RS", "language": "en",
            })
        return targets

    if isinstance(data.get("userfinder_channel"), str):
        return [{
            "key": "si",
            "channel": data["userfinder_channel"],
            "country": "SI",
            "language": "sl",
        }]

    return []


def _build_userfinder_item(competition_name, competition_id, matching_competitors, language):
    plural = _localize_competitor_label(language, matching_competitors)
    return f"* [{competition_name}]({COMP_URL.format(competition_id)})\n  • {_number_text(language, matching_competitors)} {plural}\n"


class userfinderCog(commands.Cog, name="compscanner command"):
    def __init__(self, bot: commands.bot):
        self.bot = bot
        self._last_weekly_run = None
        self.weekly_userfinder.start()

    def _resolve_manual_language(self, guild_id):
        if guild_id is None:
            return "sl"

        serbia = serbian_guild()
        if serbia and guild_id == serbia.guild_id:
            return "en"

        for target in _load_weekly_targets():
            channel = target.get("channel")
            try:
                channel = int(channel)
            except (TypeError, ValueError):
                continue

            target_channel = self.bot.get_channel(channel)
            if target_channel is None or target_channel.guild is None:
                continue

            if target_channel.guild.id == guild_id:
                return str(target.get("language", "sl")).lower().strip() or "sl"

        return "sl"

    @staticmethod
    def _fetch_registration_counts(competition_id):
        for _ in range(4):
            try:
                response = requests.get(REGISTERED_URL.format(competition_id), timeout=4)
                response.raise_for_status()
                registrations = response.json()
                if not isinstance(registrations, list):
                    raise ValueError("unexpected registration list")

                counts = Counter()
                for registration in registrations:
                    user = registration.get("user") if isinstance(registration, dict) else None
                    country = user.get("country_iso2") if isinstance(user, dict) else None
                    if (
                        not isinstance(country, str)
                        or len(country) != 2
                        or not country.isascii()
                        or not country.isalpha()
                    ):
                        raise ValueError("registration has no valid country")
                    counts[country.lower()] += 1
                return counts
            except (requests.RequestException, ValueError) as exc:
                error = exc

        raise ValueError(f"{competition_id}: registrations unavailable after 4 attempts: {error}") from error

    async def _scan_weekly_targets(self, targets, start_date, end_date):
        if end_date.date() < start_date.date():
            raise ValueError("competition scan end date precedes its start date")
        competitions = await asyncio.to_thread(
            wca_function.find_by_date_range,
            start_date.date(),
            end_date.date(),
            require_complete=True,
        )
        target_meta = {}
        for target in targets:
            key = str(target.get("key", "")).strip()
            country = str(target.get("country", "")).lower().strip()
            language = str(target.get("language", "en")).lower().strip() or "en"
            if not key or not country or key in target_meta:
                raise ValueError("invalid or duplicate Userfinder target")
            target_meta[key] = {"country": country, "language": language, "items": []}

        started = time.monotonic()
        for competition in competitions:
            competition_id = competition["id"]
            counts = await asyncio.to_thread(self._fetch_registration_counts, competition_id)
            for meta in target_meta.values():
                count = counts[meta["country"]]
                if count:
                    meta["items"].append(_build_userfinder_item(
                        competition.get("name") or competition_id,
                        competition_id,
                        count,
                        meta["language"],
                    ))

        return competitions, target_meta, round(time.monotonic() - started)

    def _chunk_weekly_items(self, items, empty_text):
        chunks = []
        current = ""
        for item in items:
            if len(current) + len(item) > 1024:
                if not current or len(item) > 1024:
                    raise ValueError("Userfinder item exceeds Discord's embed field limit")
                chunks.append(current)
                current = item
            else:
                current += item
        if current:
            chunks.append(current)
        return chunks or [empty_text]

    def _serbian_embeds(self, meta, competition_count, start_date, end_date):
        country = meta["country"].upper()
        competitors = (
            "Serbian competitors" if country == "RS"
            else f"competitors from {wca_function.COUNTRIES_DICT.get(country, country)}"
        )
        period = f"<t:{int(start_date.timestamp())}:D> – <t:{int(end_date.timestamp())}:D>"
        label = _localize_competitions_label("en", competition_count)
        stats = f"Scanned: {competition_count} {label}."
        if not meta["items"]:
            body = f"{period}\n\n**No comps with {competitors}.**\n\n{stats}"
            return [discord.Embed(title="Comp Scanner", description=body)]

        chunks = self._chunk_weekly_items(meta["items"], "")
        chunks[0] = f"{period}\n\n**Comps with {competitors}:**\n{chunks[0]}"
        chunks[-1] = f"{chunks[-1].rstrip()}\n\n{stats}"
        return [
            discord.Embed(title="Comp Scanner" if i == 1 else f"Part {i}", description=chunk)
            for i, chunk in enumerate(chunks, start=1)
        ]

    def _result_embeds(self, meta, competition_count, elapsed, start_date, end_date, *, guild_id=None):
        serbia = serbian_guild()
        if serbia and guild_id == serbia.guild_id:
            return self._serbian_embeds(meta, competition_count, start_date, end_date)

        copy = _weekly_copy(meta["language"], meta["country"])
        chunks = self._chunk_weekly_items(meta["items"], copy["empty"])
        first = discord.Embed(title=copy["title"])
        first.add_field(
            name=copy["period"],
            value=f"<t:{int(start_date.timestamp())}:D> - <t:{int(end_date.timestamp())}:D>",
        )
        first.add_field(name=copy["competitions"], value=chunks[0], inline=False)
        first.add_field(name=copy["stats"], value=copy["stats_value"](competition_count, elapsed))

        embeds = [first]
        for index, chunk in enumerate(chunks[1:], start=2):
            part = discord.Embed(title=copy["part"](index))
            part.add_field(name=".", value=chunk)
            embeds.append(part)
        return embeds

    async def _prepare_weekly_delivery(self, target, meta, count, elapsed, start_date, end_date):
        channel_id = int(target["channel"])
        channel = self.bot.get_channel(channel_id)
        if channel is None:
            channel = await self.bot.fetch_channel(channel_id)
        if target.get("guild_id") and getattr(channel.guild, "id", None) != target["guild_id"]:
            raise ValueError("Userfinder channel belongs to another guild")
        return channel, self._result_embeds(
            meta, count, elapsed, start_date, end_date, guild_id=target.get("guild_id"),
        )

    @tasks.loop(time=datetime.time(hour=16, minute=0, tzinfo=datetime.timezone.utc))
    async def weekly_userfinder(self):
        try:
            now_utc = datetime.datetime.now(datetime.timezone.utc)
            if now_utc.weekday() != 2:  # Wednesday
                return

            run_key = (now_utc.year, now_utc.isocalendar().week)
            if self._last_weekly_run == run_key:
                return

            start_date = dt.now()
            end_date = start_date + timedelta(days=NUMBER_OF_DAYS_TO_SEARCH)
            targets = _load_weekly_targets()
            if not targets:
                print("[WARN] no userfinder targets configured")
                return

            if not await asyncio.to_thread(wca_function.load_countries):
                raise ValueError("WCA country list unavailable")
            competitions, target_meta, elapsed = await self._scan_weekly_targets(
                targets, start_date, end_date
            )
            # A complete scan is shared. A missing channel must only affect its own guild.
            for target in targets:
                target_key = target["key"].strip()
                try:
                    channel, embeds = await self._prepare_weekly_delivery(
                        target, target_meta[target_key], len(competitions),
                        elapsed, start_date, end_date,
                    )
                    for embed in embeds:
                        await channel.send(embed=embed)
                    print(f"[INFO] weekly_userfinder sent target {target_key} to channel {channel.id}")
                except Exception as exc:
                    print(f"[ERROR] weekly_userfinder failed for {target_key}: {exc}")

            self._last_weekly_run = run_key
        except Exception as exc:
            print(f"[ERROR] weekly_userfinder failed: {exc}")

    @weekly_userfinder.before_loop
    async def before_weekly_userfinder(self):
        await self.bot.wait_until_ready()
    async def get_regions(ctx: discord.AutocompleteContext):
        await asyncio.to_thread(wca_function.load_countries)
        return [
            f"{iso2.lower()} - {name}"
            for iso2, name in wca_function.COUNTRIES_DICT.items()
        ]

    @discord.command(
        name="compscanner",
        usage="(nationality) [start date: YYYY-MM-DD] [end date: YYYY-MM-DD]",
        description="Given nationality and time frame finds competitors who are competing",
        guild_ids=shared_guild_ids(),
    )
    @commands.cooldown(1, 2, commands.BucketType.member)
    async def compscanner(
        self, ctx: discord.ApplicationContext,
        nationality: discord.Option(str, autocomplete=discord.utils.basic_autocomplete(get_regions)), # type: ignore
        #   test: discord.Option(Attachment), # type: ignore
        user_start_date:str=None,
        end_date:str=None,
        ):

        try:
            await ctx.defer()
        except discord.HTTPException as exc:
            print(f"[ERROR] /compscanner could not acknowledge interaction: {exc}")
            return

        try:
            nat = nationality.split("-")[0].strip().lower()
            if not await asyncio.to_thread(wca_function.load_countries):
                raise ValueError("WCA country list unavailable")
            if nat.upper() not in wca_function.COUNTRIES_DICT:
                raise ValueError("unknown Userfinder country")
            language = self._resolve_manual_language(ctx.guild_id)

            start_date = (
                dt.strptime(user_start_date, "%Y-%m-%d")
                if valid_time(user_start_date) else dt.now()
            )
            if end_date is not None and end_date.isnumeric():
                finish = start_date + timedelta(days=int(end_date))
            elif valid_time(end_date):
                finish = dt.strptime(end_date, "%Y-%m-%d")
            else:
                finish = start_date + timedelta(days=NUMBER_OF_DAYS_TO_SEARCH)

            targets = [{"key": "manual", "country": nat, "language": language}]
            competitions, metadata, elapsed = await self._scan_weekly_targets(targets, start_date, finish)
            embeds = self._result_embeds(
                metadata["manual"], len(competitions), elapsed, start_date, finish, guild_id=ctx.guild_id,
            )
        except Exception as exc:
            print(f"[ERROR] /compscanner failed: {exc}")
            try:
                await ctx.delete()
            except discord.NotFound:
                pass
            except discord.HTTPException as cleanup_exc:
                print(f"[WARN] /compscanner could not clear deferred response: {cleanup_exc}")
            return

        try:
            await ctx.respond(embed=embeds[0])
            for embed in embeds[1:]:
                await ctx.send(embed=embed)
        except discord.HTTPException as exc:
            print(f"[ERROR] /compscanner delivery failed: {exc}")



def setup(bot: commands.Bot):
    bot.add_cog(userfinderCog(bot))
