import asyncio
import copy
import sys
import unittest
from importlib import import_module
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import discord

from scripts.prepare_serbia import serbian_slots, setup_sql
from src import record_slots
from src.wca_official_records import SERBIA_REQUIRED_RECORDS


CONFIG = {"guild_id": "3", "records_channel": "31", "userfinder_channel": "32"}


def guild_modules(config):
    settings = {
        2: [42],
        3: {"records_targets": [{"key": "si"}, {"key": "hr"}]},
        5: {"announcer_channel": "51"},
        7: {"userfinder_targets": [{"key": "si"}, {"key": "hr-obavijesti"}]},
        8: {"primary_guild_id": "1", "croatian_guild_id": "2", "serbia": config},
    }
    db = Mock()
    db.load_second_table_idd.side_effect = lambda key: {"data": settings[key]}
    with patch.dict(sys.modules, {"src.db": db}):
        for name in list(sys.modules):
            if name in {"src", "src.guild_access", "src.functions"} or name.startswith("src.Cogs."):
                sys.modules.pop(name)
        return {
            name: import_module(f"src.Cogs.{name}") for name in (
                "00_basic.ping", "01_normal.01_results", "02_wca.01_change_id",
                "02_wca.02_competition", "02_wca.03_nr", "02_wca.03_wr", "02_wca.03_er",
                "02_wca.05_wcaprofile", "02_wca.06_live_records", "02_wca.07_userFinder",
            )
        }


def baseline_rows():
    return [
        {
            "event_id": event, "type": kind, "value": 500, "country_id": "Serbia",
            "person_id": "2026TEST01", "competition_id": "Test2026", "round_id": 1,
        }
        for event, kind in SERBIA_REQUIRED_RECORDS
    ]


class SerbianGuildTests(unittest.TestCase):
    def test_registration_matches_croatia_but_keeps_primary_commands_private(self):
        modules = guild_modules(CONFIG)
        nr = modules["02_wca.03_nr"]
        live = modules["02_wca.06_live_records"]
        finder = modules["02_wca.07_userFinder"]
        for command in (
            modules["00_basic.ping"].PingCog.ping,
            modules["02_wca.01_change_id"].changewcaidCog.changewcaid,
            live.liveRecordsCog.recordsource,
            modules["01_normal.01_results"].resultsCog.results,
        ):
            self.assertEqual(command.guild_ids, [1])
        for command in (
            modules["02_wca.02_competition"].compCog.comp,
            modules["02_wca.05_wcaprofile"].wcaprofileCog.wcaprofile,
            modules["02_wca.03_wr"].wrCog.wr, modules["02_wca.03_er"].erCog.er,
            nr.nrCog.nr, finder.userfinderCog.compscanner,
        ):
            self.assertEqual(command.guild_ids, [1, 2, 3])
        self.assertEqual(finder.userfinderCog.compscanner.name, "compscanner")
        self.assertEqual([nr.national_records_country(i) for i in [1, 2, 3]],
                         ["Slovenia", "Croatia", "Serbia"])
        self.assertEqual(finder._load_weekly_targets()[-1], {
            "key": "rs", "guild_id": 3, "channel": 32, "country": "RS", "language": "en",
        })
        self.assertEqual(live.load_live_record_targets("wca_live"), [{"key": "si"}, {"key": "hr"}])
        live.db.load_second_table_idd(3)["data"]["records_targets"].append({
            "key": "rs", "record_sources": {"wca_live": True},
        })
        self.assertEqual(live.load_live_record_targets("wca_live")[-1], {
            "key": "rs", "guild_id": 3, "channel": 31, "countries": ["RS"],
            "include_wr": False, "include_er": False,
        })

    def test_old_and_incomplete_configs_leave_both_servers_alone(self):
        for config in (None, {"guild_id": 3}, {**CONFIG, "guild_id": "2"}):
            with self.subTest(config=config), patch("builtins.print"):
                modules = guild_modules(config)
                self.assertEqual(modules["02_wca.03_nr"].nrCog.nr.guild_ids, [1, 2])
                live = modules["02_wca.06_live_records"]
                live.db.load_second_table_idd(3)["data"]["records_targets"].append({
                    "key": "rs", "record_sources": {"wca_live": True},
                })
                self.assertEqual(len(live.load_live_record_targets("wca_live")), 2)
                self.assertEqual(len(modules["02_wca.07_userFinder"]._load_weekly_targets()), 2)

    def test_sql_switches_are_independent_for_every_source_and_fail_closed(self):
        live = guild_modules(CONFIG)["02_wca.06_live_records"]
        cog = object.__new__(live.liveRecordsCog)
        data = live.db.load_second_table_idd(3)["data"]
        targets = data["records_targets"]
        rs = {"key": "rs", "record_sources": {}}
        targets.append(rs)
        for source in live.RECORD_SOURCE_DEFAULTS:
            for primary, serbia in ((True, False), (False, True), (False, False), (True, True)):
                with self.subTest(source=source, primary=primary, serbia=serbia):
                    data["record_sources"] = {source: primary}
                    rs["record_sources"] = {source: serbia}
                    cog._refresh_record_source_states()
                    self.assertEqual(cog._record_source_enabled(source), primary or serbia)
                    self.assertEqual(
                        [t["key"] for t in live.load_live_record_targets(source)],
                        (["si", "hr"] if primary else []) + (["rs"] if serbia else []),
                    )
        data["record_sources"] = dict.fromkeys(live.RECORD_SOURCE_DEFAULTS, True)
        for settings in (None, {}, "yes", {"wca_live": "true"}, {"wca_live": 1}):
            rs["record_sources"] = settings
            self.assertEqual(live.load_live_record_targets("wca_live"), targets[:2])
        rs["record_sources"] = {"wca_live": True}
        targets.append(rs)
        self.assertEqual(live.load_live_record_targets("wca_live"), targets[:2])

    def test_seed_blocks_old_records_and_allows_only_new_serbian_nrs(self):
        live = guild_modules(CONFIG)["02_wca.06_live_records"]
        live.db.load_second_table_idd(3)["data"]["records_targets"].append({
            "key": "rs", "record_sources": {"wca_live": True},
        })
        target = live.load_live_record_targets("wca_live")[-1]
        slots = record_slots.empty_record_slots()
        data = {"record_storage_version": 2, "record_slots": slots}
        channel = SimpleNamespace(guild=SimpleNamespace(id=3))
        with patch("builtins.print"):
            self.assertFalse(live.record_destination_ready(target, channel, {"data": data}, "wca_live", "NR"))
        rows = baseline_rows()
        rows.append({**rows[0], "person_id": "2026TEST02"})
        record_slots.merge_record_slots(slots, serbian_slots(rows))
        self.assertEqual(len(slots), 175)
        self.assertTrue(live.record_destination_ready(target, channel, {"data": data}, "wca_live", "NR"))
        channel.guild.id = 1
        with patch("builtins.print"):
            self.assertFalse(live.record_destination_ready(target, channel, {"data": data}, "wca_live", "NR"))
        with patch.object(live, "country_iso2_from_wca_id", return_value="RS"):
            for row in rows:
                record = live.official_record_row_to_record(row, "NR")
                self.assertTrue(live.target_should_post_record(record, target))
                self.assertTrue(record_slots.already_delivered(slots, "rs", record))
        record["attemptResult"] -= 1
        self.assertFalse(record_slots.already_delivered(slots, "rs", record))
        for tag in ("WR", "ER", "CR"):
            self.assertFalse(live.target_should_post_record({**record, "tag": tag}, target))
        record_slots.record_delivery(slots, "rs", record, "cubing_china")
        self.assertTrue(record_slots.already_delivered(slots, "rs", record))
        self.assertFalse(record_slots.already_delivered(slots, "hr", record))

    def test_optional_wr_channel_never_falls_back_to_nr_and_uses_serbian_switches(self):
        for channel in ("33", None, "invalid", "0", str(2**64), "3", "31", "32"):
            with self.subTest(channel=channel), patch("builtins.print"):
                live = guild_modules({**CONFIG, "wr_channel": channel})["02_wca.06_live_records"]
                data = live.db.load_second_table_idd(3)["data"]
                data["record_sources"] = dict.fromkeys(live.RECORD_SOURCE_DEFAULTS, True)
                switches = dict.fromkeys(live.RECORD_SOURCE_DEFAULTS, False)
                data["records_targets"].append({
                    "key": "rs", "record_sources": switches, "wr_sources": switches,
                })
                for source in switches:
                    self.assertEqual([t["key"] for t in live.load_live_record_targets(source)], ["si", "hr"])
                    switches[source] = True
                    target = live.load_live_record_targets(source)[-1]
                    self.assertEqual(target["key"], "rs")
                    self.assertEqual(live.record_channel_for_tag(target, "NR"), 31)
                    self.assertEqual(live.record_channel_for_tag(target, "WR"), 33 if channel == "33" else None)
                    self.assertEqual(target["include_wr"], channel == "33")
                    self.assertFalse(target["include_er"])
                    switches[source] = False

    def test_serbian_wr_and_nr_sources_are_independent_and_default_off(self):
        live = guild_modules({**CONFIG, "wr_channel": "33"})["02_wca.06_live_records"]
        cog = object.__new__(live.liveRecordsCog)
        data = live.db.load_second_table_idd(3)["data"]
        data["record_sources"] = dict.fromkeys(live.RECORD_SOURCE_DEFAULTS, False)
        rs = {"key": "rs"}
        data["records_targets"].append(rs)
        for source in live.RECORD_SOURCE_DEFAULTS:
            for wr, nr in ((True, False), (False, True), (True, True), (False, False)):
                with self.subTest(source=source, wr=wr, nr=nr):
                    rs.update(wr_sources={source: wr}, record_sources={source: nr})
                    cog._refresh_record_source_states()
                    self.assertEqual(cog._record_source_enabled(source), wr or nr)
                    targets = live.load_live_record_targets(source)
                    self.assertEqual(len(targets), int(wr or nr))
                    if not targets:
                        continue
                    target, = targets
                    self.assertEqual(live.integrated_live_target_countries(targets), {"RS"} if nr else set())
                    self.assertEqual(live.record_channel_for_tag(target, "WR"), 33 if wr else None)
                    self.assertEqual(live.record_channel_for_tag(target, "NR"), 31 if nr else None)
                    if wr and not nr:
                        self.assertEqual(live.official_record_regions_for_target(target), [("World", "WR")])
        rs["record_sources"] = {"wca_live": True}
        for invalid in (None, {}, "yes", {"wca_live": 1}, {"wca_live": "true"}):
            rs["wr_sources"] = invalid
            target, = live.load_live_record_targets("wca_live")
            self.assertFalse(target["include_wr"])
            self.assertEqual(target["countries"], ["RS"])

    def test_setup_rejects_missing_records_and_quotes_external_names(self):
        rows = baseline_rows()
        with self.assertRaises(ValueError):
            setup_sql(rows[:-1], 3, 31, 32)
        rows[0]["person_name"] = "Example $setup$ $json$"
        sql = setup_sql(rows, 3, 31, 32)
        self.assertNotIn(rows[0]["person_name"], sql)
        self.assertEqual(sql.count("$setup$"), 2)
        self.assertNotIn("NR:HR:", sql)


class GuildCommandTests(unittest.IsolatedAsyncioTestCase):
    async def test_comp_labels_follow_guild_and_preserve_slovenian_dual(self):
        module = guild_modules(CONFIG)["02_wca.02_competition"]
        cog = module.compCog(Mock())
        data = {
            "id": "Test2026", "name": "Test 2026", "city": "Ljubljana", "country": "SI",
            "date": {"from": "2026-12-01", "till": "2026-12-01", "numberOfDays": 1},
            "events": ["333"], "organisers": [{"name": "A"}, {"name": "B"}],
            "wcaDelegates": [{"name": "C"}], "venue": {"name": "Hall", "address": "Street"},
            "externalWebsite": "https://example.org",
        }
        sl = ["Datum", "Discipline", "Organizatorja", "WCA delegat", "Prizorišče", "Spletna stran"]
        en = ["Date", "Events", "Organizers", "WCA Delegate", "Venue", "Website"]
        with (
            patch.object(module.wca_function, "get_comp_data", return_value=(True, data)),
            patch.object(module.wca_function, "load_countries"),
        ):
            for guild_id, labels in ((1, sl), (2, en), (3, en)):
                ctx = SimpleNamespace(
                    guild_id=guild_id, channel=SimpleNamespace(id=42),
                    defer=AsyncMock(), respond=AsyncMock(),
                )
                await cog.comp.callback(cog, ctx, data["id"])
                embed = ctx.respond.await_args.kwargs["embed"]
                self.assertEqual([field.name for field in embed.fields], labels)
                self.assertEqual(embed.fields[2].value, "A\nB")

    async def test_manual_scanner_uses_guild_language_without_weekly_channel(self):
        module = guild_modules(CONFIG)["02_wca.07_userFinder"]
        cog = object.__new__(module.userfinderCog)
        cog.bot = Mock(get_channel=Mock(return_value=None))
        with (
            patch.object(module.wca_function, "load_countries", return_value=True),
            patch.object(module.wca_function, "COUNTRIES_DICT", {"SI": "Slovenia"}),
            patch.object(module.wca_function, "find_by_date_range", return_value=[]),
        ):
            for guild_id, title in (
                (1, "Iskalec tekmovanj"), (2, "Competition Scanner"), (3, "Comp Scanner"),
            ):
                ctx = SimpleNamespace(guild_id=guild_id, defer=AsyncMock(), respond=AsyncMock())
                await cog.compscanner.callback(cog, ctx, "si - Slovenia")
                self.assertEqual(ctx.respond.await_args.kwargs["embed"].title, title)
        cog.bot.get_channel.assert_not_called()

    async def test_stale_ping_and_changewcaid_only_work_in_primary_guild(self):
        modules = guild_modules(CONFIG)
        ping = modules["00_basic.ping"]
        change = modules["02_wca.01_change_id"]
        bot = SimpleNamespace(latency=0.1)
        with patch.object(ping, "_current_version", return_value="test"):
            ping_cog = ping.PingCog(bot)
        change_cog = change.changewcaidCog(bot)
        change.db.reset_mock()
        for guild_id in (2, 3):
            for command, cog in ((ping_cog.ping, ping_cog), (change_cog.changewcaid, change_cog)):
                ctx = SimpleNamespace(guild_id=guild_id, respond=AsyncMock())
                await command.callback(cog, ctx)
                self.assertTrue(ctx.respond.await_args.kwargs["ephemeral"])
        change.db.get_user_data.assert_not_called()
        change.db.save_user_data.assert_not_called()
        change.db.load_second_table_idd.assert_not_called()

        ctx = SimpleNamespace(guild_id=1, author=SimpleNamespace(id=42), respond=AsyncMock())
        await ping_cog.ping.callback(ping_cog, ctx)
        self.assertIn("Pong", ctx.respond.await_args.args[0])
        change.db.get_user_data.return_value = {"wca_id": "2026TEST01"}
        await change_cog.changewcaid.callback(change_cog, ctx)
        self.assertIn("2026TEST01", ctx.respond.await_args.kwargs["embed"].description)

    async def test_wcaprofile_only_accepts_a_required_explicit_id_in_all_guilds(self):
        modules = guild_modules(CONFIG)
        profile = modules["02_wca.05_wcaprofile"]
        bot = discord.Bot(intents=discord.Intents.none())
        self.addAsyncCleanup(bot.close)
        profile.setup(bot)
        command, = bot.pending_application_commands
        self.assertEqual(command.name, "wcaprofile")
        self.assertEqual([(o.name, o.required) for o in command.options], [("user_wca_id", True)])
        with patch.object(profile, "wca_function") as wca:
            ctx = SimpleNamespace(guild_id=1, respond=AsyncMock())
            await command.callback(command.cog, ctx, "  ")
            ctx.respond.assert_awaited_once_with("Enter a WCA ID.", ephemeral=True)
            wca.wca_id_exists.assert_not_called()

            wca.wca_id_exists.return_value = True
            wca.get_wca_data.return_value = {
                "id": "2026TEST01", "country": "RS", "name": "Test", "numberOfCompetitions": 1,
                "rank": {"singles": [], "averages": []},
            }
            for guild_id in (1, 2, 3):
                ctx = SimpleNamespace(guild_id=guild_id, defer=AsyncMock(), respond=AsyncMock())
                await command.callback(command.cog, ctx, " 2026teSt01 ")
                wca.wca_id_exists.assert_called_with("2026TEST01")
                wca.get_wca_data.assert_called_with("2026TEST01")
                self.assertIn("2026TEST01", ctx.respond.await_args.kwargs["embed"].description)
        modules["02_wca.01_change_id"].db.get_user_data.assert_not_called()


class SerbianDeliveryTests(unittest.IsolatedAsyncioTestCase):
    def wr_fixture(self):
        live = guild_modules({**CONFIG, "wr_channel": "33"})["02_wca.06_live_records"]
        switches = dict.fromkeys(live.RECORD_SOURCE_DEFAULTS, True)
        rs = {"key": "rs", "record_sources": switches.copy(), "wr_sources": switches.copy()}
        settings = {"data": {
            "record_sources": dict.fromkeys(switches, False),
            "records_targets": [rs],
        }}
        slots = {**record_slots.empty_record_slots(), **serbian_slots(baseline_rows())}
        stored = {"id": 4, "data": {"record_storage_version": 2, "record_slots": slots}}
        live.db.load_second_table_idd.side_effect = lambda key: copy.deepcopy(
            settings if key == 3 else stored
        )
        live.db.save_second_table_idd.side_effect = lambda row: stored.update(copy.deepcopy(row))
        cog = object.__new__(live.liveRecordsCog)
        channels = {
            i: SimpleNamespace(id=i, guild=SimpleNamespace(id=3),
                               send=AsyncMock(return_value=SimpleNamespace(id=i * 10)))
            for i in (31, 33)
        }
        cog.bot = Mock(get_channel=channels.get)
        with patch.object(live, "country_iso2_from_wca_id", return_value="US"):
            for event, kind in live.REQUIRED_RECORDS:
                old = live.official_record_row_to_record({
                    "event_id": event, "type": kind, "value": 450,
                    "person_id": "2026TEST02", "competition_id": "Example2026",
                    "country_id": "USA",
                }, "WR")
                record_slots.seed_record(slots, old, deliveries={
                    key: {"announced_as": "WR", "message_id": None} for key in ("si", "rs")
                })
        with patch.object(live, "country_iso2_from_wca_id", return_value="RS"):
            pair = [
                live.official_record_row_to_record({**row, "value": 410}, "WR")
                for row in baseline_rows() if row["event_id"] == "333"
            ]
        return live, cog, channels, stored, rs, pair, old

    async def test_wr_channel_requires_history_correct_guild_and_active_source(self):
        live, cog, channels, stored, rs, pair, old = self.wr_fixture()
        target, = live.load_live_record_targets("wca_live")
        with patch("builtins.print"):
            await cog._process_official_records([old], target, "rs", "WR", {}, {}, copy.deepcopy(stored))
            incomplete = copy.deepcopy(stored)
            incomplete["data"]["record_slots"]["WR:333:single"] = []
            await cog._process_wca_live_records(pair, [target], {}, {}, incomplete)
            channels[33].guild.id = 1
            await cog._process_wca_live_records(pair, [target], {}, {}, copy.deepcopy(stored))
            channels[33].guild.id = 3
            rs["wr_sources"]["wca_live"] = False
            await cog._process_wca_live_records(pair, [target], {}, {}, copy.deepcopy(stored))
        channels[33].send.assert_not_awaited()
        channels[31].send.assert_not_awaited()
        live.db.save_second_table_idd.assert_not_called()

    async def test_wr_only_blocks_nrs_even_if_selected_before_sql_change(self):
        live, cog, channels, stored, rs, pair, _ = self.wr_fixture()
        old, = live.load_live_record_targets("wca_live")
        rs["record_sources"] = dict.fromkeys(live.RECORD_SOURCE_DEFAULTS, False)
        current, = live.load_live_record_targets("wca_live")
        national = [{**pair[0], "tag": "NR", "attemptResult": 430}]
        for target in (old, current):
            await cog._process_wca_live_records(national, [target], {}, {}, copy.deepcopy(stored))
            await cog._process_official_records(
                national, target, "rs", "NR", {}, {}, copy.deepcopy(stored),
            )
        channels[31].send.assert_not_awaited()
        live.db.save_second_table_idd.assert_not_called()
        with (
            patch("builtins.print"),
            patch.object(live.wca_function, "load_countries", return_value=True),
            patch.object(live, "fetch_official_records", return_value=pair) as fetch,
        ):
            await cog._wca_official_records_check()
        fetch.assert_called_once_with("World", "WR")
        channels[33].send.assert_awaited_once()
        channels[31].send.assert_not_awaited()

    async def test_wr_pair_shares_dedupe_with_nr_but_not_slovenia(self):
        live, cog, channels, stored, _, pair, _ = self.wr_fixture()
        target, = live.load_live_record_targets("cubing_china")
        for record in pair:
            record_slots.record_delivery(stored["data"]["record_slots"], "si", record, "wca_live")
        row = copy.deepcopy(stored)
        with patch("builtins.print"):
            await cog._process_wca_live_records(
                pair, [target], {}, live.ensure_pending_map(row, ["rs"]), row, source="cubing_china",
            )
        for record in pair:
            entry = stored["data"]["record_slots"][f"WR:333:{record['type']}"][-1]
            self.assertEqual(entry["deliveries"]["rs"]["message_id"], "330")
            self.assertIn("si", entry["deliveries"])
        for tag in ("WR", "NR"):
            await cog._process_official_records(
                [{**r, "tag": tag} for r in pair], target, "rs", tag, {}, {}, copy.deepcopy(stored)
            )
        channels[33].send.assert_awaited_once()
        channels[31].send.assert_not_awaited()

    async def test_official_wr_retries_only_in_wr_channel_even_if_nr_feed_fails(self):
        live, cog, channels, stored, _, pair, _ = self.wr_fixture()
        world = pair[0]
        national = {**pair[1], "tag": "NR"}
        channels[33].send.side_effect = [RuntimeError("no permissions"), SimpleNamespace(id=330)]
        with (
            patch("builtins.print"),
            patch.object(live.wca_function, "load_countries", return_value=True),
            patch.object(live, "country_name_from_iso2", return_value="Serbia"),
            patch.object(live, "fetch_official_records", side_effect=[
                [world], [{**world, "tag": "NR"}, national],
                [world], ValueError("NR feed unavailable"),
            ]),
        ):
            await cog._wca_official_records_check()
            channels[33].send.assert_awaited_once()
            channels[31].send.assert_awaited_once()
            self.assertEqual(stored["data"]["records_pending"]["rs"], {})
            slots = stored["data"]["record_slots"]
            self.assertFalse(record_slots.already_delivered(slots, "rs", world))
            self.assertTrue(record_slots.already_delivered(slots, "rs", national))
            await cog._wca_official_records_check()
        self.assertEqual(channels[33].send.await_count, 2)
        channels[31].send.assert_awaited_once()
        self.assertTrue(record_slots.already_delivered(stored["data"]["record_slots"], "rs", world))

    async def test_primary_all_off_preserves_serbian_workers_and_reports_only_si_hr(self):
        live = guild_modules({**CONFIG, "wr_channel": "33"})["02_wca.06_live_records"]
        data = live.db.load_second_table_idd(3)["data"]
        switches = dict.fromkeys(live.RECORD_SOURCE_DEFAULTS, True)
        rs = {"key": "rs", "record_sources": dict.fromkeys(switches, False), "wr_sources": switches}
        data["records_targets"].append(copy.deepcopy(rs))
        cog = object.__new__(live.liveRecordsCog)
        cog.bot = Mock()
        cog.records_check_lock = asyncio.Lock()
        cog._stop_wca_live_confirmation = Mock()
        cog._sync_cubing_china_workers = AsyncMock()
        cog._shutdown_integrated_live = AsyncMock()
        ctx = SimpleNamespace(
            guild_id=1, author=SimpleNamespace(id=next(iter(live.RECORD_SOURCE_CONTROL_USER_IDS))),
            defer=AsyncMock(), edit=AsyncMock(),
        )
        await live.liveRecordsCog.recordsource.callback(cog, ctx, "all", "off")
        self.assertEqual(data["records_targets"][-1], rs)
        self.assertEqual(data["record_sources"], dict.fromkeys(switches, False))
        for source in switches:
            self.assertEqual([t["key"] for t in live.load_live_record_targets(source)], ["rs"])
        self.assertIn("Slovenia & Croatia", ctx.edit.await_args.kwargs["content"])
        self.assertEqual(ctx.edit.await_args.kwargs["content"].count(":** Off"), 4)
        cog._stop_wca_live_confirmation.assert_not_called()
        cog._sync_cubing_china_workers.assert_not_awaited()
        cog._shutdown_integrated_live.assert_not_awaited()
        cog.integrated_live_pause_reason = "contract changed"
        self.assertFalse(cog._record_source_enabled("wca_integrated"))
        with patch.object(live, "CUBING_CHINA_ENABLED", False):
            self.assertFalse(cog._record_source_enabled("cubing_china"))

    async def test_paired_live_delivery_survives_reload_without_official_repost(self):
        live = guild_modules(CONFIG)["02_wca.06_live_records"]
        live.db.load_second_table_idd(3)["data"]["records_targets"].append({
            "key": "rs", "record_sources": {"wca_live": True, "wca_official": True},
        })
        target = live.load_live_record_targets("wca_live")[-1]
        slots = {**record_slots.empty_record_slots(), **serbian_slots(baseline_rows())}
        stored = {"id": 4, "data": {
            "record_storage_version": 2, "record_slots": slots,
            "records_pending": {"hr": {"other": {"created_at": 1}}},
        }}
        channel = SimpleNamespace(guild=SimpleNamespace(id=3), send=AsyncMock(
            return_value=SimpleNamespace(id=789),
        ))
        cog = object.__new__(live.liveRecordsCog)
        cog.bot = Mock(get_channel=Mock(return_value=channel))
        settings = live.db.load_second_table_idd(3)
        live.db.load_second_table_idd.side_effect = lambda key: copy.deepcopy(
            settings if key == 3 else stored
        )
        live.db.save_second_table_idd.side_effect = lambda row: stored.update(copy.deepcopy(row))
        with patch.object(live, "country_iso2_from_wca_id", return_value="RS"):
            pair = [
                live.official_record_row_to_record({**row, "value": 480}, "NR")
                for row in baseline_rows() if row["event_id"] == "333"
            ]
        row = copy.deepcopy(stored)
        # The target was selected while both sources were on. Simulate SQL
        # turning them off while the checked records were in flight.
        switches = settings["data"]["records_targets"][-1]["record_sources"]
        switches.update(wca_live=False, wca_official=False)
        await cog._process_wca_live_records(pair, [target], {}, {}, row)
        await cog._process_official_records(pair, target, "rs", "NR", {}, {}, row)
        channel.send.assert_not_awaited()
        live.db.save_second_table_idd.assert_not_called()
        switches.update(wca_live=True, wca_official=True)
        with patch("builtins.print"):
            await cog._process_wca_live_records(
                pair, [target], {}, live.ensure_pending_map(row, ["rs"]), row,
            )
        self.assertEqual(stored["data"]["records_pending"]["rs"], {})
        self.assertIn("other", stored["data"]["records_pending"]["hr"])
        for kind in ("single", "average"):
            entry = stored["data"]["record_slots"][f"NR:RS:333:{kind}"][-1]
            self.assertEqual(entry["deliveries"]["rs"]["message_id"], "789")
        await cog._process_official_records(pair, target, "rs", "NR", {}, {}, copy.deepcopy(stored))
        channel.send.assert_awaited_once()
