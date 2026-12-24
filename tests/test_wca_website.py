import importlib.util
import sys
import types
import unittest
from datetime import date, datetime, timezone
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

import requests

from src import wca_countries, wca_official_records
from src.record_slots import RECORD_TYPES_BY_EVENT
from src.wca_function import basic, comps


def response(payload, *, status=200, content_type="application/json; charset=utf-8"):
    result = Mock(status_code=status, headers={"Content-Type": content_type})
    result.json.return_value = payload
    if status >= 400:
        result.raise_for_status.side_effect = requests.HTTPError(str(status))
    return result


def record(country, tag, **extra):
    return {
        "event_id": "333", "type": "average", "value": 480,
        "person_id": "2026TEST01", "competition_id": "Test2026",
        "country_id": country, "round_id": 321,
        "regional_average_record": tag, "attempts": [400, 440, 500, -1, 500],
        "best": 400, "average": 480,
        **extra,
    }


def record_groups(country, tag):
    return {
        event: [
            record(
                country, tag, event_id=event, type=kind,
                value=400 if kind == "single" else 480, regional_single_record=tag,
            )
            for kind in kinds
        ]
        for event, kinds in RECORD_TYPES_BY_EVENT.items() if event != "fto"
    }


class OfficialRecordsTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(wca_official_records, "_fallback_regions", set()))
        self.log = self.enterContext(patch("builtins.print"))

    def test_api_keeps_ties_and_skips_retired_events_for_all_monitored_regions(self):
        examples = (
            ("World", "world", "China", "WR"),
            ("_Europe", "_Europe", "Poland", "ER"),
            ("Slovenia", "SI", "Slovenia", "NR"),
            ("Croatia", "HR", "Croatia", "NR"),
            ("Serbia", "RS", "Serbia", "NR"),
        )
        for region, page_region, country, tag in examples:
            groups = record_groups(country, tag)
            groups["333"].append({**groups["333"][1], "person_id": "2026TEST02"})
            groups["fto"] = [record(country, tag, event_id="fto")]
            expected = [row for group in groups.values() for row in group]
            groups["magic"] = [record(country, tag, event_id="magic", round_id=None)]
            with (
                self.subTest(region=region),
                patch.object(wca_countries, "load_countries", return_value=True),
                patch.object(wca_countries, "c_data", [{"id": "Poland", "iso2": "PL"}]),
                patch.object(wca_official_records.requests, "get", return_value=response({"records": groups})) as get,
            ):
                self.assertEqual(wca_official_records.fetch_official_record_rows(region), expected)
                get.assert_called_once()
                self.assertTrue(get.call_args.args[0].endswith("/api/v0/results/records"))
                self.assertEqual(get.call_args.kwargs["params"], {"region": page_region, "show": "mixed"})
                self.assertIn(f"/results/records?region={page_region}&show=mixed",
                              wca_official_records.records_page_url(region))
        self.log.assert_not_called()

    def test_serbia_allows_unset_blind_records_but_rejects_missing_established_records(self):
        groups = record_groups("Serbia", "NR")
        del groups["555bf"]
        groups["444bf"] = groups["444bf"][:1]
        rows = [row for group in groups.values() for row in group]
        self.assertEqual(len(rows), 30)
        with patch.object(wca_official_records.requests, "get", side_effect=[
            response({"records": groups}), requests.Timeout(), response({"rows": rows[1:]}),
        ]) as get:
            self.assertEqual(wca_official_records.fetch_official_record_rows("Serbia"), rows)
            with self.assertRaisesRegex(ValueError, "incomplete"):
                wca_official_records.fetch_official_record_rows("Serbia")
        self.assertEqual(get.call_args.kwargs["params"]["region"], "Serbia")

    def test_other_country_uses_iso2_then_legacy_name_and_validates_country_id(self):
        country = {"id": "USA", "name": "United States", "iso2": "US"}
        row = record("USA", "NR")
        with (
            patch.object(wca_countries, "load_countries", return_value=True),
            patch.object(wca_countries, "c_data", [country]),
            patch.object(wca_official_records.requests, "get", side_effect=[
                response({"records": {"333": [record("Canada", "NR")]}}),
                response({"rows": [row]}),
            ]) as get,
        ):
            self.assertEqual(wca_official_records.fetch_official_record_rows("United States"), [row])
            self.assertEqual([call.kwargs["params"]["region"] for call in get.call_args_list],
                             ["US", "United States"])

    def test_bad_api_uses_only_the_validated_legacy_snapshot(self):
        groups = record_groups("Slovenia", "NR")
        legacy = [row for group in groups.values() for row in group]
        bad_groups = (
            None, [], {}, {"333": groups["333"]}, {**groups, "333": None},
            {**groups, "333": groups["444"]},
            {**groups, "333": [*groups["333"], record("Croatia", "NR")]},
            {**groups, "333": [*groups["333"], record("Slovenia", "NR", average=490)]},
            {**groups, "333": [*groups["333"], record("Slovenia", "NR", value=490, average=490)]},
            {**groups, "333": [*groups["333"], record("Slovenia", "NR", round_id=None)]},
        )
        for failure in (
            requests.Timeout(), response(None, status=403), response(None, content_type="text/html"),
            *(response({"records": bad}) for bad in bad_groups),
        ):
            with self.subTest(failure=failure), patch.object(
                wca_official_records.requests, "get", side_effect=[failure, response({"rows": legacy})],
            ) as get:
                self.assertEqual(wca_official_records.fetch_official_record_rows("Slovenia"), legacy)
                self.assertEqual(get.call_count, 2)
                self.assertTrue(get.call_args.args[0].endswith("/results/records.json"))
                self.assertEqual(get.call_args.kwargs["params"], {"region": "Slovenia", "show": "mixed"})
        self.log.assert_called_once()

    def test_api_is_retried_after_fallback_and_logs_the_next_outage(self):
        groups = record_groups("China", "WR")
        rows = [row for group in groups.values() for row in group]
        with patch.object(wca_official_records.requests, "get", side_effect=[
            requests.Timeout(), response({"rows": rows}), response({"records": groups}),
            requests.Timeout(), response({"rows": rows}),
        ]) as get:
            for _ in range(3):
                self.assertEqual(wca_official_records.fetch_official_record_rows("World"), rows)
        self.assertEqual(get.call_count, 5)
        self.assertEqual(get.call_args.kwargs["params"]["region"], "World")
        self.assertEqual(self.log.call_count, 2)

    def test_wrong_world_tag_identifies_the_round_and_still_rejects_both_feeds(self):
        row = record("Poland", "ER")
        detail = "World: 333 average, round=321, tag='ER', country='Poland'"
        with patch.object(wca_official_records.requests, "get", side_effect=[
            response({"records": {"333": [row]}}), response({"rows": [row]}),
        ]), self.assertRaisesRegex(ValueError, detail):
            wca_official_records.fetch_official_record_rows("World")
        self.assertIn(detail, self.log.call_args.args[0])
        self.assertNotIn(row["person_id"], self.log.call_args.args[0])

    def test_bad_record_responses_are_rejected(self):
        cases = (
            (response(None, content_type="text/html"), "non-JSON"),
            (response(None, status=403), "403"),
            (response({"rows": []}), "no usable"),
            (response({"records": {"333": []}}), "no usable"),
            (response({"rows": [record("Slovenia", "NR", value=True)]}), "malformed"),
            (response({"rows": [record("Slovenia", "NR", attempts=[None])]}), "malformed"),
            (response({"rows": [record("Slovenia", "NR")]}), "incomplete"),
            (response({"rows": [record("Croatia", "NR")]}), "outside the requested region"),
        )
        for reply, message in cases:
            with self.subTest(message=message), patch.object(
                wca_official_records.requests, "get", return_value=reply,
            ), self.assertRaisesRegex((ValueError, requests.HTTPError), message):
                wca_official_records.fetch_official_record_rows("Slovenia")


class CountryAndProfileTests(unittest.TestCase):
    def test_country_catalogue_is_retried_and_then_shared(self):
        countries = [{"id": "Slovenia", "iso2": "SI", "name": "Slovenia"}]
        with (
            patch.object(wca_countries, "c_data", []),
            patch.object(wca_countries, "COUNTRIES_DICT", {}),
            patch.object(wca_countries, "_countries_retry_at", 0.0),
            patch.object(wca_countries, "monotonic", return_value=0) as now,
            patch.object(wca_countries.requests, "get", side_effect=[
                requests.Timeout("test timeout"),
                response(countries),
            ]) as get,
            patch("builtins.print"),
        ):
            self.assertFalse(wca_countries.load_countries())
            self.assertEqual(wca_countries.COUNTRIES_DICT, {})
            self.assertFalse(wca_countries.load_countries())
            get.assert_called_once()
            now.return_value = 61
            self.assertTrue(wca_countries.load_countries())
            self.assertTrue(wca_countries.load_countries())
            self.assertEqual(wca_countries.COUNTRIES_DICT, {"SI": "Slovenia"})
            self.assertEqual(get.call_count, 2)

    def test_person_response_supplies_an_optional_avatar_without_html(self):
        for avatar, expected in (
            ({"thumb_url": "https://wca.test/thumb", "url": "https://wca.test/full"}, "https://wca.test/thumb"),
            ({"thumb_url": None, "url": "https://wca.test/full"}, "https://wca.test/full"),
            (None, ""),
        ):
            person = {"id": "2026TEST01", "name": "Test Person", "avatar": avatar}
            with self.subTest(avatar=avatar), patch.object(
                basic.requests, "get", return_value=response({"person": person}),
            ) as get:
                self.assertEqual(basic.get_wca_data("2026TEST01")["picture_url"], expected)
                get.assert_called_once_with(url=basic.USER_ENDPOINT.format("2026TEST01"), timeout=10)

    def test_incomplete_index_errors_only_for_strict_consumers(self):
        dates = date(2026, 12, 2), date(2026, 12, 9)
        first_page = [{"id": "Example2026", "name": "Example"}]
        for require_complete in (False, True):
            with patch.object(comps.requests, "get", side_effect=[
                response(first_page), response(None, status=503),
            ]), patch("builtins.print"):
                if require_complete:
                    with self.assertRaisesRegex(ValueError, "page 2.*503"):
                        comps.find_by_date_range(*dates, require_complete=True)
                else:
                    self.assertEqual(comps.find_by_date_range(*dates), first_page)


def load_userfinder():
    path = Path(__file__).parents[1] / "src/Cogs/02_wca/07_userFinder.py"
    spec = importlib.util.spec_from_file_location("userfinder_under_test", path)
    module = importlib.util.module_from_spec(spec)
    with patch.dict(sys.modules, {
        "src.db": types.ModuleType("src.db"),
        "src.guild_access": types.SimpleNamespace(
            shared_guild_ids=lambda: [1, 2], serbian_guild=lambda: None,
            guild_language=lambda guild_id: "en" if guild_id in (2, 3) else "sl",
        ),
    }):
        spec.loader.exec_module(module)
    return module


class UserfinderTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.module = load_userfinder()
        self.cog = object.__new__(self.module.userfinderCog)
        self.cog._last_weekly_run = None
        self.target = {"key": "si", "country": "SI", "language": "sl", "channel": "11"}
        self.channel = types.SimpleNamespace(id=11, send=AsyncMock())
        self.cog.bot = types.SimpleNamespace(get_channel=Mock(return_value=self.channel))
        self.ctx = types.SimpleNamespace(
            guild_id=None, defer=AsyncMock(), delete=AsyncMock(),
            respond=AsyncMock(), send=AsyncMock(),
        )

    async def run_manual(self):
        with (
            patch.object(self.module.wca_function, "load_countries", return_value=True),
            patch.object(self.module.wca_function, "COUNTRIES_DICT", {"SI": "Slovenia"}),
        ):
            await self.module.userfinderCog.compscanner.callback(
                self.cog, self.ctx, "si - Slovenia", "2026-12-02", "7",
            )

    async def run_weekly(self, targets=None):
        with (
            patch.object(self.module.datetime, "datetime", wraps=datetime) as clock,
            patch.object(self.module, "dt", wraps=datetime) as local_clock,
            patch.object(self.module, "_load_weekly_targets", return_value=targets or [self.target]),
            patch.object(self.module.wca_function, "load_countries", return_value=True),
        ):
            clock.now.return_value = datetime(2026, 12, 2, 16, tzinfo=timezone.utc)
            local_clock.now.return_value = datetime(2026, 12, 2, 17)
            await self.module.userfinderCog.weekly_userfinder.coro(self.cog)

    async def test_incomplete_manual_scan_logs_and_clears_the_defer(self):
        self.cog._scan_weekly_targets = AsyncMock(side_effect=ValueError("WCA index failed"))
        with patch("builtins.print") as log:
            await self.run_manual()
        self.ctx.defer.assert_awaited_once()
        self.ctx.delete.assert_awaited_once()
        self.ctx.respond.assert_not_awaited()
        self.ctx.send.assert_not_awaited()
        self.assertIn("WCA index failed", log.call_args.args[0])

    async def test_failed_weekly_scan_does_not_send_partial_matches(self):
        index = [{"id": "First2026", "name": "First"}, {"id": "Second2026", "name": "Second"}]
        first = response([{"user": {"country_iso2": "SI"}}])
        broken = response([{"user": {}}])
        with (
            patch.object(self.module.wca_function, "find_by_date_range", return_value=index) as load,
            patch.object(self.module.requests, "get", side_effect=[first] + [broken] * 4) as fetch,
            patch("builtins.print") as log,
        ):
            await self.run_weekly()
        self.assertTrue(load.call_args.kwargs["require_complete"])
        self.assertEqual(fetch.call_count, 5)
        self.channel.send.assert_not_awaited()
        self.cog.bot.get_channel.assert_not_called()
        self.assertIsNone(self.cog._last_weekly_run)
        self.assertIn("Second2026", log.call_args.args[0])

    async def test_empty_success_sends_one_complete_weekly_embed(self):
        with (
            patch.object(self.module.wca_function, "find_by_date_range", return_value=[]),
            patch("builtins.print"),
        ):
            await self.run_weekly()
        self.channel.send.assert_awaited_once()
        fields = self.channel.send.await_args.kwargs["embed"].fields
        self.assertEqual(len(fields), 3)
        self.assertEqual(fields[1].value, "Ni rezultatov.")

    async def test_serbian_weekly_finder_with_and_without_matches(self):
        target = {"key": "rs", "guild_id": 3, "country": "RS", "language": "en", "channel": "33"}
        self.channel.guild = types.SimpleNamespace(id=3)
        start = datetime(2026, 12, 30, 16, tzinfo=timezone.utc)
        end = datetime(2027, 1, 6, 16, tzinfo=timezone.utc)
        first = self.module._build_userfinder_item("Novi Sad Open 2027", "NoviSadOpen2027", 4, "en")
        second = self.module._build_userfinder_item("Zagreb Open 2027", "ZagrebOpen2027", 1, "en")
        self.assertIn("• 4 competitors", first)
        self.assertIn("• 1 competitor\n", second)
        for items, expected in (
            ([first, second], f"**Comps with Serbian competitors:**\n{first}{second.rstrip()}"),
            ([], "**No comps with Serbian competitors.**"),
        ):
            meta = {"country": "rs", "language": "en", "items": items}
            with self.subTest(items=items), patch.object(
                self.module, "serbian_guild", return_value=types.SimpleNamespace(guild_id=3),
            ):
                _, embeds = await self.cog._prepare_weekly_delivery(target, meta, 42, 8, start, end)
                self.assertEqual(len(embeds), 1)
                self.assertEqual(embeds[0].title, "Comp Scanner")
                self.assertFalse(embeds[0].fields)
                self.assertEqual(embeds[0].description, (
                    f"<t:1798646400:D> – <t:1799251200:D>\n\n{expected}\n\nScanned: 42 competitions."
                ))

    async def test_serbian_manual_finder_respects_selected_country(self):
        self.ctx.guild_id = 3
        self.cog._scan_weekly_targets = AsyncMock(return_value=(
            [{}], {"manual": {"country": "si", "language": "en", "items": []}}, 8,
        ))
        with patch.object(self.module, "serbian_guild", return_value=types.SimpleNamespace(guild_id=3)):
            await self.run_manual()
        embed = self.ctx.respond.await_args.kwargs["embed"]
        self.assertEqual(embed.title, "Comp Scanner")
        self.assertTrue(embed.description.endswith(
            "**No comps with competitors from Slovenia.**\n\nScanned: 1 competition."
        ))

    def test_serbia_search_in_other_guilds_keeps_original_fields(self):
        start = datetime(2026, 12, 30, tzinfo=timezone.utc)
        for guild, lang, title, labels in (
            (1, "sl", "Iskalec tekmovanj", ("Obdobje", "Statistika")),
            (2, "en", "Competition Scanner", ("Period", "Statistics")),
        ):
            meta = {"country": "rs", "language": lang, "items": []}
            with patch.object(self.module, "serbian_guild", return_value=types.SimpleNamespace(guild_id=3)):
                embed, = self.cog._result_embeds(meta, 42, 8, start, start, guild_id=guild)
            self.assertEqual(embed.title, title)
            self.assertEqual((embed.fields[0].name, embed.fields[2].name), labels)
            self.assertIn("8 sec", embed.fields[2].value)

    async def test_wrong_serbian_channel_cannot_break_other_weekly_deliveries(self):
        rs = {"key": "rs", "guild_id": 3, "country": "RS", "language": "en", "channel": "33"}
        wrong = types.SimpleNamespace(id=33, guild=types.SimpleNamespace(id=1), send=AsyncMock())
        self.cog.bot.get_channel.side_effect = {33: wrong, 11: self.channel}.__getitem__
        with (
            patch.object(self.module.wca_function, "find_by_date_range", return_value=[]),
            patch("builtins.print") as log,
        ):
            await self.run_weekly([rs, self.target])
        wrong.send.assert_not_awaited()
        self.channel.send.assert_awaited_once()
        self.assertIn("failed for rs", log.call_args_list[0].args[0])

    async def test_successful_manual_scan_sends_complete_results_after_retry(self):
        with (
            patch.object(self.module.wca_function, "find_by_date_range", return_value=[
                {"id": "Test2026", "name": "Test Competition"},
            ]),
            patch.object(self.module.requests, "get", side_effect=[
                response(None, status=503), response([{"user": {"country_iso2": "SI"}}]),
            ]) as fetch,
        ):
            await self.run_manual()
        self.assertEqual(fetch.call_count, 2)
        self.ctx.respond.assert_awaited_once()
        self.ctx.delete.assert_not_awaited()
        field = self.ctx.respond.await_args.kwargs["embed"].fields[1].value
        self.assertIn("[Test Competition]", field)
        self.assertIn("1 tekmovalec", field)
