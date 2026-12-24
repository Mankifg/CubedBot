import asyncio
import copy
import importlib.util
import sys
import types
import unittest
from datetime import date, datetime, timedelta, timezone
from itertools import product
from pathlib import Path
from unittest.mock import AsyncMock, Mock, call, patch

from src.wca_official_records import RECORDS_PAGE_URL


def load_live_records_module():
    fake_wca = types.ModuleType("src.wca_function")
    fake_wca.c_data = []
    fake_wca.COUNTRIES_DICT = {}
    fake_wca.load_countries = Mock(return_value=True)
    fake_db = types.ModuleType("src.db")
    fake_functions = types.ModuleType("src.functions")
    fake_guild_access = types.ModuleType("src.guild_access")
    fake_guild_access.primary_guild_ids = lambda: [123]
    fake_guild_access.serbian_guild = lambda: None
    fake_guild_access.ensure_primary_guild = AsyncMock(return_value=True)

    module_path = (
        Path(__file__).parents[1]
        / "src"
        / "Cogs"
        / "02_wca"
        / "06_live_records.py"
    )
    spec = importlib.util.spec_from_file_location("live_records_under_test", module_path)
    module = importlib.util.module_from_spec(spec)
    # Other tests may already have bound the real country loader on the package.
    with patch("src.wca_function", fake_wca, create=True), patch.dict(sys.modules, {
        "src.wca_function": fake_wca,
        "src.db": fake_db,
        "src.functions": fake_functions,
        "src.guild_access": fake_guild_access,
    }):
        spec.loader.exec_module(module)
    return module


LIVE_RECORDS = load_live_records_module()


def make_record(wca_id, tag="WR", record_type="average"):
    return {
        "type": record_type,
        "tag": tag,
        "attemptResult": 371,
        "result": {
            "attempts": [
                {"result": value}
                for value in [379, 433, 361, 374, 280]
            ],
            "person": {
                "name": "Xuanyi Geng (耿暄一)",
                "wcaId": wca_id,
                "country": {"iso2": "CN", "name": "China"},
            },
            "round": {
                "id": 11361,
                "competitionEvent": {
                    "event": {"id": "333", "name": "3x3x3 Cube"},
                    "competition": {
                        "id": "DeqingSmallSpecial2026",
                        "wcaId": "DeqingSmallSpecial2026",
                        "name": "Deqing Small & Special 2026",
                    },
                },
            },
        },
    }


def make_single(event, value, person="2023GENG02"):
    record = make_record(person, record_type="single")
    record["result"]["round"]["competitionEvent"]["event"]["id"] = event
    record["attemptResult"] = value
    record["result"]["attempts"] = [{"result": value}]
    return record


class LiveRecordHoldTests(unittest.TestCase):
    def check(self, records, now, baselines):
        groups, self.state = LIVE_RECORDS.reconcile_record_confirmations(
            records, self.state, now, 180,
        )
        return LIVE_RECORDS.ready_live_groups(groups, self.state, baselines, now)

    def setUp(self):
        self.state = {}

    def test_thresholds_for_world_europe_and_each_national_board(self):
        cases = {
            "444 555 666 777 minx": (10, 7, 15, 12),
            "333 333oh 333fm": (12, 8, 20, 12),
            "clock sq1 fto": (12, 10, 25, 20),
            "222 pyram skewb": (18, 12, 25, 20),
            "333bf": (12, 10, 35, 35),
            "444bf 555bf": (12, 20, 35, 35),
        }
        boards = [
            ("WR", "CN", "WR"), ("CR", "DE", "ER"), ("ER", "FR", "ER"),
            ("NR", "SI", "NR:SI"), ("NR", "HR", "NR:HR"), ("NR", "RS", "NR:RS"),
        ]
        for events, thresholds in cases.items():
            for event, board, kind in product(events.split(), boards, ("single", "average")):
                tag, country, level = board
                with self.subTest(event=event, tag=tag, country=country, kind=kind):
                    self.state = {}
                    index = (2 if tag == "NR" else 0) + (kind == "average")
                    baseline = {f"{level}:{event}:{kind}": 1000}
                    record = make_single(event, 1000 - 10 * thresholds[index])
                    record.update(tag=tag, type=kind)
                    record["result"]["person"]["country"]["iso2"] = country
                    normal = copy.deepcopy(record)
                    normal["attemptResult"] += 1
                    normal["result"]["person"]["wcaId"] = "2026TEST02"
                    self.assertEqual(self.check([record, normal], 0, baseline), [])
                    self.assertEqual(self.check([record, normal], 180, baseline), [[normal]])
                    self.assertEqual(self.check([record], 7200, baseline), [[record]])

    def test_multiblind_uses_points_then_time_for_equal_points(self):
        def score(points, seconds, missed=2):
            return (99 - points) * 10_000_000 + seconds * 100 + missed

        for tag, points, seconds in (("WR", 8, 2400), ("CR", 8, 2400), ("NR", 10, 2100)):
            level = {"WR": "WR", "CR": "ER", "NR": "NR:RS"}[tag]
            baseline = {f"{level}:333mbf:single": score(20, 3000)}
            for value, held in (
                (score(20 + points, 3300), True), (score(19 + points, 1800), False),
                (score(20, seconds), True), (score(20, seconds + 1), False),
                (score(20, 3000, 1), False),
            ):
                with self.subTest(tag=tag, value=value):
                    self.state = {}
                    record = make_single("333mbf", value)
                    record["tag"] = tag
                    record["result"]["person"]["country"]["iso2"] = "RS"
                    self.check([record], 0, baseline)
                    self.assertEqual(self.check([record], 180, baseline), [] if held else [[record]])
                    self.assertEqual(self.check([record], 7200, baseline), [[record]])

    def test_stale_tags_never_post_but_ties_and_first_records_can(self):
        for event, kind, tag, prior, bad in (
            ("333", "single", "WR", 276, 1752),
            ("clock", "average", "CR", 239, 513),
            ("clock", "average", "ER", 239, 587),
        ):
            with self.subTest(event=event, value=bad):
                record = make_single(event, bad)
                record.update(tag=tag, type=kind)
                record["result"]["person"]["country"]["iso2"] = "RU"
                level = "ER" if tag == "CR" else tag
                baseline = {f"{level}:{event}:{kind}": prior}
                self.check([record], 0, baseline)
                self.assertEqual(self.check([record], 180, baseline), [])
                self.assertEqual(self.check([record], 7200, {}), [])
                record["attemptResult"] = prior
                self.check([record], 7210, baseline)
                self.assertEqual(self.check([record], 7390, baseline), [[record]])
        first = make_single("fto", 100)
        self.check([first], 0, {})
        self.assertEqual(self.check([first], 180, {}), [[first]])

    def test_new_national_average_has_own_deadline_and_holds_its_paired_single(self):
        baseline = {"NR:SI:333:single": 600, "NR:SI:333:average": 800}
        single = make_single("333", 550)
        single["tag"] = "NR"
        single["result"]["person"]["country"]["iso2"] = "SI"
        self.check([single], 0, baseline)
        average = {**single, "type": "average", "attemptResult": 700}
        pair = [average, single]
        self.check(pair, 600, baseline)
        self.assertEqual(self.check(pair, 7200, baseline), [])
        self.assertEqual(self.check(pair, 7800, baseline), [pair])
        average["attemptResult"] = 810
        self.check(pair, 7810, baseline)
        self.assertEqual(self.check(pair, 7990, baseline), [[single]])

    def test_known_bad_singles_cannot_post_before_two_hours_and_can_disappear(self):
        for event, prior, bad in (
            ("333bf", 1156, 237), ("777", 8747, 6976), ("444", 1518, 1313), ("333", 276, 232),
        ):
            with self.subTest(event=event):
                baseline = {f"WR:{event}:single": prior}
                record = make_single(event, bad)
                for now in (0, 180, 7199):
                    self.assertEqual(self.check([record], now, baseline), [])
                self.assertEqual(self.check([], 7200, baseline), [])
                self.assertEqual(self.state, {})

    def test_edit_keeps_deadline_but_corrected_normal_record_needs_three_minutes(self):
        baseline = {"WR:444:single": 1518}
        self.check([make_single("444", 1313)], 0, baseline)
        corrected = make_single("444", 1500)
        self.assertEqual(self.check([corrected], 600, baseline), [])
        self.assertEqual(self.check([corrected], 779, baseline), [])
        self.assertEqual(self.check([corrected], 780, baseline), [[corrected]])

    def test_corrected_outlier_keeps_deadline_even_if_reference_disappears(self):
        baseline = {"WR:444:single": 1518}
        original = make_single("444", 1313)
        corrected = make_single("444", 1320)
        self.check([original], 0, baseline)
        self.assertEqual(self.check([original], 180, baseline), [])
        self.assertEqual(self.check([corrected], 900, {}), [])
        self.assertEqual(self.check([corrected], 7199, {}), [])
        self.assertEqual(self.check([corrected], 7200, {}), [[corrected]])

    def test_last_minute_edit_still_needs_three_minutes_and_preserves_pair(self):
        baseline = {"WR:444:single": 1518}
        self.check([make_single("444", 1313)], 0, baseline)
        edited = make_single("444", 1314)
        average = {**edited, "type": "average", "attemptResult": 1600}
        pair = [edited, average]
        self.assertEqual(self.check(pair, 7140, baseline), [])
        self.assertEqual(self.check(pair, 7200, baseline), [])
        self.assertEqual(self.check(pair, 7320, baseline), [[average, edited]])

    def test_other_person_and_other_round_do_not_inherit_deadline(self):
        baseline = {"WR:333:single": 300}
        self.check([make_single("333", 200)], 0, baseline)
        other = make_single("333", 200, "2026TEST01")
        later = make_single("333", 200)
        later["result"]["round"]["id"] += 1
        self.check([other, later], 7000, baseline)
        self.assertEqual(self.check([other, later], 7200, baseline), [])


class LiveRecordDedupeTests(unittest.TestCase):
    def test_v2_slot_delivery_replaces_flat_dedupe_for_migrated_database(self):
        record = make_record("2023GENG02")
        row = {
            "data": {
                "record_storage_version": 2,
                "record_slots": {},
                "records_pending": {"si": {}},
            },
        }
        dedupe_map = LIVE_RECORDS.ensure_dedupe_map(row, ["si"])
        pending_map = LIVE_RECORDS.ensure_pending_map(row, ["si"])

        self.assertFalse(
            LIVE_RECORDS.already_sent_record(
                dedupe_map,
                pending_map,
                "si",
                record,
                dedupe_row=row,
            )
        )

        with patch.object(LIVE_RECORDS, "save_live_record_dedupe_row"):
            LIVE_RECORDS.mark_sent_records_and_clear_pending(
                row,
                dedupe_map,
                pending_map,
                "si",
                [record],
                source="wca_live",
                sent_at="2026-10-05T10:00:00+00:00",
                message_id=123,
            )

        self.assertNotIn("records_dedupe", row["data"])
        self.assertTrue(
            LIVE_RECORDS.already_sent_record(
                dedupe_map,
                pending_map,
                "si",
                record,
                dedupe_row=row,
            )
        )
        entry = row["data"]["record_slots"]["WR:333:average"][0]
        self.assertEqual(entry["deliveries"]["si"]["message_id"], "123")

    def test_v1_database_remains_unchanged_until_explicit_migration(self):
        row = {"data": {"records_dedupe": {"si": []}}}

        dedupe_map = LIVE_RECORDS.ensure_dedupe_map(row, ["si"])
        LIVE_RECORDS.mark_sent_record(
            dedupe_map,
            "si",
            make_record("2023GENG02"),
        )

        self.assertNotIn("record_storage_version", row["data"])
        self.assertEqual(len(row["data"]["records_dedupe"]["si"]), 2)

    def test_existing_wca_id_canonical_key_is_unchanged(self):
        record = make_record("2023GENG02")

        self.assertEqual(
            LIVE_RECORDS.record_dedupe_key(record),
            "record:WR:333:average:2023GENG02:371:deqingsmallspecial2026",
        )

    def test_name_alias_blocks_later_official_wca_id_duplicate(self):
        live_record = make_record("")
        official_record = make_record("2023GENG02")
        dedupe_map = {"wr": []}
        pending_map = {"wr": {}}

        LIVE_RECORDS.mark_pending_record(
            pending_map,
            "wr",
            live_record,
            "cubing_china",
        )
        self.assertTrue(
            LIVE_RECORDS.already_sent_record(
                dedupe_map,
                pending_map,
                "wr",
                official_record,
            )
        )

        LIVE_RECORDS.clear_pending_record(pending_map, "wr", live_record)
        LIVE_RECORDS.mark_sent_record(dedupe_map, "wr", live_record)
        self.assertTrue(
            LIVE_RECORDS.already_sent_record(
                dedupe_map,
                pending_map,
                "wr",
                official_record,
            )
        )

    def test_higher_record_moniker_blocks_later_lower_level_duplicates(self):
        world_record = make_record("2023GENG02", tag="WR")
        european_record = make_record("2023GENG02", tag="ER")
        national_record = make_record("2023GENG02", tag="NR")
        dedupe_map = {"records": []}
        pending_map = {"records": {}}

        LIVE_RECORDS.mark_sent_record(dedupe_map, "records", world_record)

        self.assertTrue(
            LIVE_RECORDS.already_sent_record(
                dedupe_map,
                pending_map,
                "records",
                european_record,
            )
        )
        self.assertTrue(
            LIVE_RECORDS.already_sent_record(
                dedupe_map,
                pending_map,
                "records",
                national_record,
            )
        )

    def test_same_person_single_and_average_share_one_message_batch(self):
        single = make_record("2023GENG02", record_type="single")
        average = make_record("2023GENG02", record_type="average")

        batches = LIVE_RECORDS.grouped_record_batches([single, average])

        self.assertEqual(batches, [[average, single]])
        self.assertNotEqual(
            LIVE_RECORDS.record_dedupe_key(single),
            LIVE_RECORDS.record_dedupe_key(average),
        )

    def test_different_people_remain_separate_message_batches(self):
        single = make_record("2023GENG02", record_type="single")
        average = make_record("2019TARA09", record_type="average")

        batches = LIVE_RECORDS.grouped_record_batches([single, average])

        self.assertEqual(batches, [[single], [average]])

    def test_unchanged_candidate_is_confirmed_only_after_delay(self):
        record = make_record("2023GENG02")

        confirmed, state = LIVE_RECORDS.reconcile_record_confirmations(
            [record], {}, 100, 180,
        )
        self.assertEqual(confirmed, [])

        confirmed, state = LIVE_RECORDS.reconcile_record_confirmations(
            [record], state, 279, 180,
        )
        self.assertEqual(confirmed, [])

        confirmed, _state = LIVE_RECORDS.reconcile_record_confirmations(
            [record], state, 280, 180,
        )
        self.assertEqual(confirmed, [[record]])

    def test_confirmed_single_and_average_stay_grouped(self):
        single = make_record("2023GENG02", record_type="single")
        average = make_record("2023GENG02", record_type="average")

        _confirmed, state = LIVE_RECORDS.reconcile_record_confirmations(
            [single, average], {}, 0, 180,
        )
        confirmed, _state = LIVE_RECORDS.reconcile_record_confirmations(
            [single, average], state, 180, 180,
        )

        self.assertEqual(confirmed, [[average, single]])

    def test_confirmed_candidate_change_restarts_delay(self):
        original = make_record("2019WUJU07", record_type="single")
        original["attemptResult"] = 232
        corrected = copy.deepcopy(original)
        corrected["attemptResult"] = 1752

        _confirmed, state = LIVE_RECORDS.reconcile_record_confirmations(
            [original], {}, 0, 180,
        )
        confirmed, state = LIVE_RECORDS.reconcile_record_confirmations(
            [corrected], state, 180, 180,
        )
        self.assertEqual(confirmed, [])

        confirmed, _state = LIVE_RECORDS.reconcile_record_confirmations(
            [corrected], state, 360, 180,
        )
        self.assertEqual(confirmed, [[corrected]])

    def test_production_false_candidates_disappear_without_confirmation(self):
        false_records = []
        for person_id, person_name, event_id, tag, record_type, value in (
            ("2019WUJU07", "Junyuan Wu", "333", "WR", "single", 232),
            ("2019WUJU07", "Junyuan Wu", "333", "WR", "single", 1752),
            ("2019TARA09", "Timofei Tarasenko", "clock", "ER", "average", 513),
            ("2019TARA09", "Timofei Tarasenko", "clock", "ER", "average", 587),
        ):
            record = make_record(person_id, tag=tag, record_type=record_type)
            record["attemptResult"] = value
            record["result"]["person"]["name"] = person_name
            record["result"]["round"]["competitionEvent"]["event"] = {
                "id": event_id,
                "name": LIVE_RECORDS.event_display_name(event_id),
            }
            record["result"]["round"]["competitionEvent"]["competition"] = {
                "id": "GuangzhouGrandOpen2026",
                "wcaId": "GuangzhouGrandOpen2026",
                "name": "Guangzhou Grand Open 2026",
            }
            false_records.append(record)

        self.assertEqual(
            {
                key
                for record in false_records
                for key in LIVE_RECORDS.record_canonical_keys(record)
            },
            {
                "record:WR:333:single:2019WUJU07:232:guangzhougrandopen2026",
                "record:WR:333:single:name-junyuanwu:232:guangzhougrandopen2026",
                "record:WR:333:single:2019WUJU07:1752:guangzhougrandopen2026",
                "record:WR:333:single:name-junyuanwu:1752:guangzhougrandopen2026",
                "record:ER:clock:average:2019TARA09:513:guangzhougrandopen2026",
                "record:ER:clock:average:name-timofeitarasenko:513:guangzhougrandopen2026",
                "record:ER:clock:average:2019TARA09:587:guangzhougrandopen2026",
                "record:ER:clock:average:name-timofeitarasenko:587:guangzhougrandopen2026",
            },
        )

        for record in false_records:
            confirmed, state = LIVE_RECORDS.reconcile_record_confirmations(
                [record], {}, 0, 180,
            )
            self.assertEqual(confirmed, [])
            confirmed, state = LIVE_RECORDS.reconcile_record_confirmations(
                [], state, 180, 180,
            )
            self.assertEqual(confirmed, [])
            self.assertEqual(state, {})


class RecordSourceLinkTests(unittest.TestCase):
    def test_partial_single_shows_entered_attempts_without_computing_an_average(self):
        record = make_record("2023TEST01", record_type="single")
        for event, times, expected in (
            ("333", [371], "371"),
            ("333", [371, 400, 0, 0, 0], "371, 400"),
            ("333", [371, 400, 401, 405], "371, 400, 401, 405"),
            ("777", [371, 0, 0], "371"),
            ("333fm", [22], "22"),
            ("333", [], None),
        ):
            with (
                self.subTest(event=event, times=times),
                patch.object(LIVE_RECORDS.functions, "convert_to_human_frm",
                             side_effect=lambda value, event: str(value), create=True),
                patch.object(LIVE_RECORDS.functions, "avg_of", create=True) as avg,
            ):
                record["result"]["round"]["competitionEvent"]["event"]["id"] = event
                record["result"]["attempts"] = [{"result": value} for value in times]
                field = LIVE_RECORDS.build_record_embed(record, "wca_integrated").fields[1].value
                avg.assert_not_called()
                if expected is None:
                    self.assertNotIn("SOLVES:", field)
                else:
                    self.assertTrue(field.endswith(f"SOLVES: {expected}"), field)

    def test_wca_live_links_directly_to_round(self):
        record = make_record("2023GENG02")
        record["result"]["round"]["competitionEvent"]["competition"]["id"] = 42

        self.assertEqual(
            LIVE_RECORDS.record_competition_url(record, "wca_live"),
            "https://live.worldcubeassociation.org/competitions/42/rounds/11361",
        )
        with (
            patch.object(
                LIVE_RECORDS.functions,
                "convert_to_human_frm",
                return_value="3.71",
                create=True,
            ),
            patch.object(
                LIVE_RECORDS.functions,
                "avg_of",
                return_value=371,
                create=True,
            ),
        ):
            embed = LIVE_RECORDS.build_record_embed(record, source="wca_live")
        self.assertIn(
            "[Deqing Small & Special 2026](https://live.worldcubeassociation.org/competitions/42/rounds/11361)",
            embed.fields[1].value,
        )

    def test_cubing_china_links_directly_to_live_round(self):
        record = make_record("2023GENG02")
        competition = record["result"]["round"]["competitionEvent"]["competition"]
        competition["cubingChinaAlias"] = "Deqing-Small-Special-2026"
        record["result"]["round"]["number"] = 3

        self.assertEqual(
            LIVE_RECORDS.record_competition_url(record, "cubing_china"),
            "https://cubing.com/competition/Deqing-Small-Special-2026/live?eventId=333&roundNumber=3",
        )

    def test_integrated_wca_live_links_directly_to_round(self):
        record = make_record("2023GENG02")

        self.assertEqual(
            LIVE_RECORDS.record_competition_url(record, "wca_integrated"),
            "https://www.worldcubeassociation.org/competitions/"
            "DeqingSmallSpecial2026/live/rounds/11361",
        )

    def test_official_links_to_record_level_page(self):
        world = make_record("2023GENG02", tag="WR")
        europe = make_record("2019TARA09", tag="ER")
        national = make_record("2021SREC01", tag="NR")
        national["result"]["person"]["country"] = {
            "iso2": "SI",
            "name": "Slovenia",
        }

        self.assertEqual(
            LIVE_RECORDS.record_competition_url(world, "wca_official"),
            f"{RECORDS_PAGE_URL}?region=world&show=mixed",
        )
        self.assertEqual(
            LIVE_RECORDS.record_competition_url(europe, "wca_official"),
            f"{RECORDS_PAGE_URL}?region=_Europe&show=mixed",
        )
        self.assertEqual(
            LIVE_RECORDS.record_competition_url(national, "wca_official"),
            f"{RECORDS_PAGE_URL}?region=SI&show=mixed",
        )

    def test_link_metadata_does_not_change_canonical_identity(self):
        record = make_record("2023GENG02")
        key = LIVE_RECORDS.record_dedupe_key(record)
        competition = record["result"]["round"]["competitionEvent"]["competition"]
        competition["cubingChinaAlias"] = "Deqing-Small-Special-2026"
        record["result"]["round"]["number"] = 3

        self.assertEqual(LIVE_RECORDS.record_dedupe_key(record), key)


class CubingChinaEventTests(unittest.IsolatedAsyncioTestCase):
    async def test_empty_snapshot_timeout_logs_the_type_and_retries(self):
        cog = object.__new__(LIVE_RECORDS.liveRecordsCog)
        cog.cubing_china_competitions = {"test": {}}
        cog._fetch_cubing_china_snapshot = AsyncMock(side_effect=[
            TimeoutError(), asyncio.CancelledError(),
        ])
        with (
            patch.object(LIVE_RECORDS.asyncio, "sleep", new_callable=AsyncMock),
            patch("builtins.print") as log,
            self.assertRaises(asyncio.CancelledError),
        ):
            await cog._cubing_china_snapshot_loop("test")
        log.assert_called_once_with("[WARN] Cubing China record snapshot failed for test: TimeoutError")
        self.assertEqual(cog._fetch_cubing_china_snapshot.await_count, 2)

    def test_stable_stream_disconnect_reconnects_without_warning(self):
        self.assertEqual(
            LIVE_RECORDS.cubing_china_stream_failure_state(4, 7, 60),
            (0, 7, False),
        )

    def test_short_stream_failures_warn_first_and_every_tenth_time(self):
        backoff_failures = 0
        warning_failures = 0
        warnings = []
        for _ in range(30):
            (
                backoff_failures,
                warning_failures,
                should_warn,
            ) = LIVE_RECORDS.cubing_china_stream_failure_state(
                backoff_failures,
                warning_failures,
                10,
            )
            if should_warn:
                warnings.append(warning_failures)

        self.assertEqual(warnings, [1, 10, 20, 30])

    def test_stable_connections_reset_backoff_but_not_warning_cadence(self):
        backoff_failures = 0
        warning_failures = 0
        warnings = []

        for _ in range(10):
            (
                backoff_failures,
                warning_failures,
                should_warn,
            ) = LIVE_RECORDS.cubing_china_stream_failure_state(
                backoff_failures,
                warning_failures,
                10,
            )
            if should_warn:
                warnings.append(warning_failures)

            (
                backoff_failures,
                warning_failures,
                should_warn,
            ) = LIVE_RECORDS.cubing_china_stream_failure_state(
                backoff_failures,
                warning_failures,
                60,
            )
            self.assertEqual(backoff_failures, 0)
            self.assertFalse(should_warn)

        self.assertEqual(warning_failures, 10)
        self.assertEqual(warnings, [1, 10])

    async def test_sse_upserts_only_trigger_authoritative_snapshot(self):
        cog = object.__new__(LIVE_RECORDS.liveRecordsCog)
        cog.cubing_china_round_revisions = {}
        cog.cubing_china_etags = {"test-competition": "old-etag"}
        cog._process_cubing_china_results = AsyncMock()
        cog._fetch_cubing_china_snapshot = AsyncMock()

        await cog._handle_cubing_china_event(
            "test-competition",
            '{"type":"result.updated","payload":{"round":{"id":9,'
            '"revision":1},"upsertedResults":[{"id":1,"eventId":"333"}],'
            '"removedResultIds":[]}}',
        )
        await cog._handle_cubing_china_event(
            "test-competition",
            '{"type":"result.updated","payload":{"round":{"id":9,'
            '"revision":3},"upsertedResults":[{"id":1,"eventId":"333"}],'
            '"removedResultIds":[]}}',
        )

        cog._process_cubing_china_results.assert_not_awaited()
        self.assertEqual(cog._fetch_cubing_china_snapshot.await_count, 2)
        self.assertNotIn("test-competition", cog.cubing_china_etags)

    async def test_snapshot_candidate_must_survive_three_minutes(self):
        cog = object.__new__(LIVE_RECORDS.liveRecordsCog)
        cog.record_source_states = dict(LIVE_RECORDS.RECORD_SOURCE_DEFAULTS)
        cog.cubing_china_competitions = {
            "test-competition": {
                "alias": "Test-Competition-2026",
                "wcaCompetitionId": "TestCompetition2026",
                "name": "Test Competition 2026",
            },
        }
        cog.cubing_china_confirmations = {}
        cog.records_check_lock = asyncio.Lock()
        cog._process_wca_live_records = AsyncMock()
        result = {
            "id": 1,
            "competitionRoundId": 9,
            "eventId": "333",
            "roundNumber": 1,
            "attempts": [500, 600, 700, 800, 900],
            "best": 500,
            "average": 700,
            "regionalSingleRecord": "WR",
            "regionalAverageRecord": "",
            "competitor": {
                "name": "Stable Competitor",
                "wcaId": "2026STAB01",
                "regionIso2": "SI",
            },
        }

        with (
            patch.object(
                LIVE_RECORDS,
                "time",
                types.SimpleNamespace(monotonic=Mock(side_effect=[0, 180])),
            ),
            patch.object(
                LIVE_RECORDS,
                "load_live_record_targets",
                return_value=[{"key": "si"}],
            ),
            patch.object(
                LIVE_RECORDS,
                "load_live_record_dedupe_row",
                return_value={"data": {}},
            ),
        ):
            await cog._process_cubing_china_results(
                "test-competition",
                [result],
            )
            cog._process_wca_live_records.assert_not_awaited()

            await cog._process_cubing_china_results(
                "test-competition",
                [result],
            )

        cog._process_wca_live_records.assert_awaited_once()
        self.assertEqual(
            cog._process_wca_live_records.await_args.kwargs["source"],
            "cubing_china",
        )

    async def test_etag_304_revalidates_cached_snapshot_for_confirmation(self):
        cog = object.__new__(LIVE_RECORDS.liveRecordsCog)
        cog.cubing_china_etags = {"test-competition": '"etag-1"'}
        cached_results = [{"id": 1, "eventId": "333"}]
        cog.cubing_china_snapshot_cache = {
            "test-competition": cached_results,
        }
        cog.cubing_china_snapshot_locks = {}
        cog._process_cubing_china_results = AsyncMock()

        response = AsyncMock()
        response.status = 304
        response_context = AsyncMock()
        response_context.__aenter__.return_value = response
        session = types.SimpleNamespace(
            get=Mock(return_value=response_context),
        )
        cog._ensure_cubing_china_session = AsyncMock(return_value=session)

        await cog._fetch_cubing_china_snapshot("test-competition")

        request_headers = session.get.call_args.kwargs["headers"]
        self.assertEqual(request_headers, {"If-None-Match": '"etag-1"'})
        cog._process_cubing_china_results.assert_awaited_once_with(
            "test-competition",
            cached_results,
        )


class RecordSourceControlTests(unittest.IsolatedAsyncioTestCase):
    def test_wca_live_polls_every_five_minutes(self):
        self.assertEqual(
            LIVE_RECORDS.liveRecordsCog.wca_live_check.seconds,
            300,
        )

    async def test_integrated_etag_304_revalidates_ordinary_cached_round(self):
        cog = object.__new__(LIVE_RECORDS.liveRecordsCog)
        cog.integrated_live_confirmations = {}
        round_key = ("IntegratedTest2026", "333-r1")
        cached = [{"id": "cached"}]
        cog.integrated_live_etags = {round_key: 'W/"etag-1"'}
        cog.integrated_live_snapshot_cache = {round_key: cached}
        cog.integrated_live_snapshot_locks = {}
        cog._process_integrated_live_achievements = AsyncMock()
        cog._integrated_live_get_json = AsyncMock(
            return_value=(304, None, None),
        )

        await cog._fetch_integrated_live_snapshot(*round_key)

        self.assertEqual(
            cog._integrated_live_get_json.await_args.kwargs["headers"],
            {"If-None-Match": 'W/"etag-1"'},
        )
        self.assertTrue(
            cog._integrated_live_get_json.await_args.kwargs[
                "allow_not_modified"
            ]
        )
        cog._process_integrated_live_achievements.assert_awaited_once_with(
            round_key,
            cached,
        )

    async def test_integrated_confirmation_refreshes_identity_even_when_etag_is_unchanged(self):
        cog = self.make_integrated_baseline_cog()
        key = ("Event2026", "333-r1")
        cog.integrated_live_competitions = {key[0]: {"id": key[0], "name": "Event"}}
        cog.integrated_live_confirmations = {"pending": {"round_key": key}}
        cog.integrated_live_etags = {key: "results-only"}
        cog.integrated_live_snapshot_cache = {key: [{"id": "stale"}]}
        cog.integrated_live_snapshot_locks = {}
        cog._process_integrated_live_achievements = AsyncMock()
        snapshot = {"id": key[1], "state_hash": "same", "competitors": [], "results": []}
        cog._integrated_live_get_json = AsyncMock(return_value=(200, snapshot, None))
        await cog._fetch_integrated_live_snapshot(*key)
        self.assertEqual(cog._integrated_live_get_json.await_args.kwargs["headers"], {})
        self.assertNotIn(key, cog.integrated_live_etags)
        cog._process_integrated_live_achievements.assert_awaited_once_with(key, [])

    async def test_integrated_discovery_timeout_identifies_the_page(self):
        cog = object.__new__(LIVE_RECORDS.liveRecordsCog)
        cog._integrated_live_get_json = AsyncMock(side_effect=asyncio.TimeoutError())
        with patch.object(LIVE_RECORDS.asyncio, "sleep", new_callable=AsyncMock) as sleep:
            with self.assertRaisesRegex(TimeoutError, "page 1 timed out twice"):
                await cog._fetch_integrated_live_competitions(date(2026, 12, 12))
        self.assertEqual(cog._integrated_live_get_json.await_count, 2)
        sleep.assert_awaited_once()

    async def test_integrated_discovery_retries_just_the_timed_out_page(self):
        cog = object.__new__(LIVE_RECORDS.liveRecordsCog)
        first = [{"id": "First"}] * LIVE_RECORDS.INTEGRATED_LIVE_DISCOVERY_PAGE_SIZE
        last = [{"id": "Last"}]
        cog._integrated_live_get_json = AsyncMock(side_effect=[
            (200, first, None), asyncio.TimeoutError(), (200, last, None),
        ])
        with patch.object(LIVE_RECORDS.asyncio, "sleep", new_callable=AsyncMock):
            payload = await cog._fetch_integrated_live_competitions(date(2026, 12, 12))
        self.assertEqual(payload, first + last)
        calls = cog._integrated_live_get_json.await_args_list
        self.assertEqual([item.kwargs["params"]["page"] for item in calls], [1, 2, 2])

    async def test_integrated_discovery_reads_every_competition_page(self):
        cog = object.__new__(LIVE_RECORDS.liveRecordsCog)
        legacy_page = [
            {
                "id": f"Legacy{i}2026",
                "name": f"Legacy {i} 2026",
                "start_date": "2026-10-18",
                "end_date": "2026-10-18",
                "scoretaking_software": "wca_live",
            }
            for i in range(LIVE_RECORDS.INTEGRATED_LIVE_DISCOVERY_PAGE_SIZE)
        ]
        bibinje = {
            "id": "BibinjeOpen2026",
            "name": "Bibinje Open 2026",
            "start_date": "2026-10-17",
            "end_date": "2026-10-18",
            "scoretaking_software": "internal",
        }
        cog._integrated_live_get_json = AsyncMock(
            side_effect=[
                (200, legacy_page, None),
                (200, [bibinje], None),
            ]
        )

        payload = await cog._fetch_integrated_live_competitions(
            date(2026, 10, 18)
        )
        active = LIVE_RECORDS.active_internal_competitions(
            payload,
            date(2026, 10, 18),
        )

        self.assertEqual([competition["id"] for competition in active], [
            "BibinjeOpen2026",
        ])
        calls = cog._integrated_live_get_json.await_args_list
        self.assertEqual([item.kwargs["params"]["page"] for item in calls], [1, 2])
        self.assertTrue(all(
            item.kwargs["params"]["per_page"]
            == LIVE_RECORDS.INTEGRATED_LIVE_DISCOVERY_PAGE_SIZE
            for item in calls
        ))

    async def test_integrated_reconcile_fetches_missing_then_periodic_all(self):
        cog = object.__new__(LIVE_RECORDS.liveRecordsCog)
        competition_id = "BibinjeOpen2026"
        cog.integrated_live_rounds = {
            competition_id: {"222-r1": {}, "555-r1": {}},
        }
        cog.integrated_live_snapshot_cache = {
            (competition_id, "222-r1"): [],
        }
        cog.integrated_live_reconcile_locks = {}
        cog.integrated_live_last_full_reconciles = {competition_id: 100}
        cog._fetch_integrated_live_snapshot = AsyncMock()

        with patch.object(LIVE_RECORDS.time, "monotonic", return_value=200):
            await cog._reconcile_integrated_live_competition(competition_id)

        cog._fetch_integrated_live_snapshot.assert_awaited_once_with(
            competition_id,
            "555-r1",
        )

        cog._fetch_integrated_live_snapshot.reset_mock()
        with patch.object(LIVE_RECORDS.time, "monotonic", return_value=2000):
            await cog._reconcile_integrated_live_competition(competition_id)

        self.assertEqual(
            cog._fetch_integrated_live_snapshot.await_args_list,
            [
                call(competition_id, "222-r1"),
                call(competition_id, "555-r1"),
            ],
        )

    async def test_integrated_requests_retry_once_after_429(self):
        cog = object.__new__(LIVE_RECORDS.liveRecordsCog)
        cog.integrated_live_request_lock = asyncio.Lock()
        cog.integrated_live_next_request_at = 0.0

        limited = types.SimpleNamespace(
            status=429,
            headers={"Retry-After": "0"},
            raise_for_status=Mock(),
            json=AsyncMock(),
        )
        success = types.SimpleNamespace(
            status=200,
            headers={},
            raise_for_status=Mock(),
            json=AsyncMock(return_value={"rounds": []}),
        )
        limited_context = AsyncMock()
        limited_context.__aenter__.return_value = limited
        success_context = AsyncMock()
        success_context.__aenter__.return_value = success
        session = types.SimpleNamespace(
            get=Mock(side_effect=[limited_context, success_context]),
        )
        cog._ensure_integrated_live_session = AsyncMock(return_value=session)

        with patch.object(
            LIVE_RECORDS,
            "INTEGRATED_LIVE_REQUEST_MIN_INTERVAL_SECONDS",
            0,
        ):
            status, payload, _etag = await cog._integrated_live_get_json(
                "https://example.test/rounds"
            )

        self.assertEqual(status, 200)
        self.assertEqual(payload, {"rounds": []})
        self.assertEqual(session.get.call_count, 2)
        limited.raise_for_status.assert_not_called()
        success.raise_for_status.assert_called_once_with()

    def test_integrated_429_without_header_waits_past_rate_window(self):
        self.assertEqual(
            LIVE_RECORDS.integrated_live_retry_after_seconds({}),
            61,
        )

    async def test_wca_live_rechecks_candidate_after_three_minutes(self):
        cog = object.__new__(LIVE_RECORDS.liveRecordsCog)
        cog.wca_live_confirmations = {}
        cog._fetch_wca_live_records = Mock(
            return_value=[make_record("2023GENG02")]
        )
        cog._process_wca_live_records = AsyncMock()
        cog._schedule_wca_live_confirmation = Mock()

        with (
            patch.object(
                LIVE_RECORDS,
                "time",
                types.SimpleNamespace(monotonic=Mock(side_effect=[0, 180])),
            ),
            patch.object(
                LIVE_RECORDS,
                "load_live_record_targets",
                return_value=[{"key": "si"}],
            ),
            patch.object(
                LIVE_RECORDS,
                "load_live_record_dedupe_row",
                return_value={"data": {}},
            ),
        ):
            await cog._wca_live_check()
            cog._process_wca_live_records.assert_not_awaited()

            await cog._wca_live_check()

        cog._process_wca_live_records.assert_awaited_once()
        self.assertEqual(cog._fetch_wca_live_records.call_count, 2)

    def test_missing_or_invalid_source_settings_use_per_source_defaults(self):
        self.assertEqual(
            LIVE_RECORDS.normalize_record_source_states({}),
            LIVE_RECORDS.RECORD_SOURCE_DEFAULTS,
        )

    def test_integrated_source_is_off_when_state_has_not_loaded(self):
        cog = object.__new__(LIVE_RECORDS.liveRecordsCog)
        cog.record_source_states = {}
        cog.integrated_live_pause_reason = None

        self.assertFalse(cog._record_source_enabled("wca_integrated"))

    def test_integrated_classifier_always_loads_higher_level_baselines(self):
        cog = object.__new__(LIVE_RECORDS.liveRecordsCog)

        def records_for_region(_region, tag):
            records = []
            for event, kinds in LIVE_RECORDS.RECORD_TYPES_BY_EVENT.items():
                if event == "fto":
                    continue
                for kind in kinds:
                    record = make_record("2023TEST01", tag, kind)
                    result = record["result"]
                    result["person"]["country"]["iso2"] = "SI"
                    result["round"]["competitionEvent"]["event"]["id"] = event
                    records.append(record)
            return records

        with (
            patch.object(
                LIVE_RECORDS,
                "country_name_from_iso2",
                return_value="Slovenia",
            ),
            patch.object(
                LIVE_RECORDS,
                "fetch_official_records",
                side_effect=records_for_region,
            ) as fetch_records,
        ):
            cog._fetch_integrated_live_official_baselines([{
                "countries": ["SI"],
                "include_wr": False,
                "include_er": False,
            }])

        self.assertEqual(
            fetch_records.call_args_list,
            [
                call("World", "WR"),
                call("_Europe", "ER"),
                call("Slovenia", "NR"),
            ],
        )
        self.assertEqual(
            LIVE_RECORDS.normalize_record_source_states({
                "record_sources": {
                    "wca_live": False,
                    "cubing_china": "false",
                },
            }),
            {
                "wca_live": False,
                "cubing_china": True,
                "wca_official": True,
                "wca_integrated": False,
            },
        )

    def test_save_source_setting_preserves_record_target_configuration(self):
        row = {
            "id": 3,
            "data": {
                "records_targets": [{"key": "si"}],
                "record_sources": {"wca_live": False},
            },
        }
        LIVE_RECORDS.db.load_second_table_idd = Mock(return_value=row)
        LIVE_RECORDS.db.save_second_table_idd = Mock()

        states, _ = LIVE_RECORDS.save_record_source_state("cubing_china", False)

        self.assertEqual(row["data"]["records_targets"], [{"key": "si"}])
        self.assertEqual(states, {
            "wca_live": False,
            "cubing_china": False,
            "wca_official": True,
            "wca_integrated": False,
        })
        LIVE_RECORDS.db.save_second_table_idd.assert_called_once_with(row)

    def test_all_updates_every_source_in_one_database_save(self):
        row = {
            "id": 3,
            "data": {
                "records_targets": [{"key": "si"}],
                "record_sources": {"wca_live": False},
            },
        }
        LIVE_RECORDS.db.load_second_table_idd = Mock(return_value=row)
        LIVE_RECORDS.db.save_second_table_idd = Mock()

        states, _ = LIVE_RECORDS.save_record_source_state("all", True)

        self.assertEqual(states, {
            "wca_live": True,
            "cubing_china": True,
            "wca_official": True,
            "wca_integrated": True,
        })
        self.assertEqual(row["data"]["records_targets"], [{"key": "si"}])
        LIVE_RECORDS.db.save_second_table_idd.assert_called_once_with(row)

    def test_only_configured_user_can_control_sources(self):
        owner = types.SimpleNamespace(id=697176514676129933, roles=[])
        second_owner = types.SimpleNamespace(id=732917883591589920, roles=[])
        other = types.SimpleNamespace(id=1, roles=[])

        self.assertTrue(LIVE_RECORDS.can_control_record_sources(owner))
        self.assertTrue(LIVE_RECORDS.can_control_record_sources(second_owner))
        self.assertFalse(LIVE_RECORDS.can_control_record_sources(other))

    def test_command_choices_and_status_use_requested_labels(self):
        command = LIVE_RECORDS.liveRecordsCog.recordsource
        source_option = next(option for option in command.options if option.name == "source")
        state_option = next(option for option in command.options if option.name == "state")

        self.assertEqual(
            [(choice.name, choice.value) for choice in source_option.choices],
            [
                ("All", "all"),
                ("WCA Live", "wca_live"),
                ("Cubing China", "cubing_china"),
                ("WCA Official", "wca_official"),
                ("Integrated WCA Live", "wca_integrated"),
            ],
        )
        self.assertEqual(
            [(choice.name, choice.value) for choice in state_option.choices],
            [("On", "on"), ("Off", "off")],
        )
        self.assertEqual(command.guild_ids, [123])

        cog = object.__new__(LIVE_RECORDS.liveRecordsCog)
        cog.record_source_states = dict(LIVE_RECORDS.RECORD_SOURCE_DEFAULTS)
        self.assertEqual(
            cog._record_source_status_text(),
            "**WCA Live:** On\n**Cubing China:** On\n**WCA Official:** On\n"
            "**Integrated WCA Live:** Off",
        )

    def test_recordsources_command_is_removed(self):
        self.assertFalse(hasattr(LIVE_RECORDS.liveRecordsCog, "recordsources"))

    def test_integrated_source_auto_pauses_after_repeated_contract_errors(self):
        scheduled = []

        def consume_coroutine(coroutine):
            scheduled.append(coroutine)
            coroutine.close()
            return Mock()

        cog = object.__new__(LIVE_RECORDS.liveRecordsCog)
        cog.bot = types.SimpleNamespace(
            loop=types.SimpleNamespace(create_task=consume_coroutine)
        )
        cog.integrated_live_contract_error_times = []
        cog.integrated_live_pause_reason = None
        cog.integrated_live_confirmations = {}
        cog.integrated_live_confirmation_task = None
        cog.integrated_live_confirmation_deadline = None

        with patch.object(
            LIVE_RECORDS.time,
            "monotonic",
            side_effect=[0, 1, 2],
        ):
            for _ in range(3):
                cog._note_integrated_live_contract_error(
                    LIVE_RECORDS.IntegratedLiveContractError("schema changed")
                )

        self.assertEqual(cog.integrated_live_pause_reason, "schema changed")
        self.assertEqual(len(scheduled), 1)

    async def test_tagged_sources_use_slot_limits_without_integrated_or_extra_reads(self):
        cog = object.__new__(LIVE_RECORDS.liveRecordsCog)
        cog.record_source_states = dict(LIVE_RECORDS.RECORD_SOURCE_DEFAULTS)
        cog.records_check_lock = asyncio.Lock()
        cog.wca_live_confirmations = {}
        cog._schedule_wca_live_confirmation = Mock()
        cog._fetch_wca_live_records = Mock(return_value=[make_single("444", 1313)])
        cog.cubing_china_competitions = {"test": {
            "alias": "test", "wcaCompetitionId": "Test2026", "name": "Test 2026",
        }}
        china = {
            "eventId": "444", "competitionRoundId": 123, "attempts": [1313],
            "best": 1313, "regionalSingleRecord": "WR",
            "competitor": {"name": "Test", "wcaId": "2026TEST01", "regionIso2": "SI"},
        }
        cog._process_wca_live_records = AsyncMock()
        row = {"data": {"record_storage_version": 2, "record_slots": {
            "WR:444:single": [{"current": True, "result": 1518}],
        }}}
        clock = types.SimpleNamespace(monotonic=Mock())
        with (
            patch.object(LIVE_RECORDS, "time", clock),
            patch.object(LIVE_RECORDS, "load_live_record_targets", return_value=[{"key": "si"}]),
            patch.object(LIVE_RECORDS, "load_live_record_dedupe_row", return_value=row) as load,
        ):
            for now in (0, 180, 7199, 7200):
                clock.monotonic.return_value = now
                await cog._wca_live_check()
                await cog._process_cubing_china_results("test", [china])
                if now < 7200:
                    cog._process_wca_live_records.assert_not_awaited()
            self.assertEqual(load.call_count, 7)
        self.assertEqual(cog._process_wca_live_records.await_count, 2)

    async def test_integrated_rechecks_only_held_round_and_requires_fresh_final_result(self):
        cog = self.make_integrated_baseline_cog()
        cog.integrated_live_official_baselines = {"WR:444:single": 1518}
        cog._process_confirmed_integrated_live_records = AsyncMock()
        clock = types.SimpleNamespace(monotonic=Mock(return_value=0))
        key = ("DeqingSmallSpecial2026", "444-r1")
        record = make_single("444", 1313)
        record["_integrated_round_key"] = key

        async def refresh(*requested):
            self.assertEqual(requested, key)
            await cog._process_integrated_live_achievements(key, [record])

        cog._fetch_integrated_live_snapshot = AsyncMock(side_effect=refresh)
        with patch.object(LIVE_RECORDS, "time", clock):
            cog.integrated_live_baselines_loaded_at = 0
            await refresh(*key)
            state = cog.integrated_live_confirmations
            self.assertEqual(LIVE_RECORDS.next_confirmation_delay(state, 0), 180)
            now = 180
            while now < 7200:
                clock.monotonic.return_value = now
                if now >= 3600:
                    cog.integrated_live_baselines_loaded_at = 3600
                await cog._confirm_integrated_live_after(0)
                delay = LIVE_RECORDS.next_confirmation_delay(cog.integrated_live_confirmations, now)
                self.assertEqual(delay, min(600, 7200 - now))
                now += delay
            clock.monotonic.return_value = 7200
            await cog._process_integrated_live_achievements(("Other", "444-r1"), [])
            cog._discard_removed_round_confirmations()
            cog._process_confirmed_integrated_live_records.assert_not_awaited()
            cog._fetch_integrated_live_snapshot.side_effect = TimeoutError()
            await cog._confirm_integrated_live_after(0)
            cog._process_confirmed_integrated_live_records.assert_not_awaited()
            self.assertEqual(LIVE_RECORDS.next_confirmation_delay(cog.integrated_live_confirmations, 7200), 600)
            cog._fetch_integrated_live_snapshot.side_effect = refresh
            clock.monotonic.return_value = 7800
            await cog._confirm_integrated_live_after(0)
            cog._process_confirmed_integrated_live_records.assert_awaited_once()
            self.assertIsNone(LIVE_RECORDS.next_confirmation_delay(cog.integrated_live_confirmations, 7800))

    async def test_integrated_confirmation_requires_fresh_same_round_snapshot(self):
        cog = object.__new__(LIVE_RECORDS.liveRecordsCog)
        cog.record_source_states = {"wca_integrated": True}
        cog.integrated_live_pause_reason = None
        cog.integrated_live_state_lock = asyncio.Lock()
        cog.integrated_live_achievements = {}
        cog.integrated_live_confirmations = {}
        cog.integrated_live_official_baselines = {"WR:333:average": 400}
        cog.integrated_live_baselines_loaded_at = 0
        cog.integrated_live_baseline_epoch = 1
        cog.integrated_live_slot_baselines = {}
        cog.integrated_live_tracked_countries = set()
        cog._schedule_integrated_live_confirmation = Mock()
        cog._process_confirmed_integrated_live_records = AsyncMock()
        record = make_record("2023GENG02")
        record.pop("tag")
        record["attemptResult"] = 371
        record["_integrated_round_key"] = ("DeqingSmallSpecial2026", "333-r1")

        with patch.object(
            LIVE_RECORDS.time,
            "monotonic",
            side_effect=[0, 180, 181, 182],
        ):
            await cog._process_integrated_live_achievements(
                ("DeqingSmallSpecial2026", "333-r1"),
                [record],
            )
            await cog._process_integrated_live_achievements(
                ("OtherCompetition2026", "333-r1"),
                [],
            )
            cog._process_confirmed_integrated_live_records.assert_not_awaited()
            await cog._process_integrated_live_achievements(
                ("DeqingSmallSpecial2026", "333-r1"),
                [record],
            )
            await cog._process_integrated_live_achievements(
                ("OtherCompetition2026", "333-r1"), []
            )

        cog._process_confirmed_integrated_live_records.assert_awaited_once()

    def make_integrated_baseline_cog(self):
        cog = object.__new__(LIVE_RECORDS.liveRecordsCog)
        cog.record_source_states = {"wca_integrated": True, "wca_official": False}
        cog.integrated_live_pause_reason = None
        cog.integrated_live_state_lock = asyncio.Lock()
        cog.integrated_live_baseline_lock = asyncio.Lock()
        cog.integrated_live_tracked_countries = set()
        cog.integrated_live_official_baselines = {}
        cog.integrated_live_slot_baselines = {}
        cog.integrated_live_baselines_loaded_at = None
        cog.integrated_live_baseline_epoch = 0
        cog.integrated_live_baseline_failed = False
        cog.integrated_live_confirmations = {}
        cog.integrated_live_confirmation_task = None
        cog.integrated_live_confirmation_deadline = None
        cog.integrated_live_last_full_reconciles = {}
        cog.integrated_live_achievements = {}
        cog.integrated_live_published = set()
        cog.integrated_live_slots_checked_at = None
        cog._schedule_integrated_live_confirmation = Mock()
        return cog

    async def test_published_results_retire_false_live_limits_without_editing_history(self):
        cog = self.make_integrated_baseline_cog()
        cog.integrated_live_baselines_loaded_at = 100
        cog.integrated_live_official_baselines = {
            "WR:333bf:single": 1156, "WR:777:single": 8747,
            "WR:444:single": 1518, "NR:SI:555:average": 4829,
        }
        cases = {
            "WR:333bf:single": ("DandongYaluRiverOpen2026", 237),
            "WR:777:single": ("SenderoTijuana2026", 6976),
            "WR:444:single": ("WaterlooAutumn2026", 1313),
            "NR:SI:555:average": ("ZagrebCubingSeriesIII2026", 4604),
        }
        slots = {
            key: [{"competition_id": cid, "result": value, "current": True}]
            for key, (cid, value) in cases.items()
        }
        row = {"data": {"record_slots": slots, "record_storage_version": 2}}
        before = copy.deepcopy(row)
        published = "2024-01-01T10:00:00Z"
        calendar = [
            {"id": "WaterlooAutumn2026", "results_posted_at": published},
            {"id": "ZagrebCubingSeriesIII2026", "results_posted_at": None},
        ]
        cog._integrated_live_get_json = AsyncMock(side_effect=[
            (200, {"id": "DandongYaluRiverOpen2026", "results_posted_at": published}, None),
            asyncio.TimeoutError(),
            (200, {"id": "SenderoTijuana2026", "results_posted_at": published}, None),
        ])
        with patch.object(LIVE_RECORDS, "load_live_record_dedupe_row", return_value=row) as load:
            await cog._refresh_integrated_live_slots(calendar)
            self.assertEqual(cog.integrated_live_slot_baselines, {
                "WR:777:single": 6976, "NR:SI:555:average": 4604,
            })
            await cog._refresh_integrated_live_slots(calendar)
            load.assert_called_once()
            cog.integrated_live_baselines_loaded_at = 3700
            await cog._refresh_integrated_live_slots(calendar)
        self.assertEqual(cog._integrated_live_get_json.await_count, 3)
        self.assertEqual(cog.integrated_live_slot_baselines, {"NR:SI:555:average": 4604})
        self.assertEqual(row, before)

    async def test_discovery_keeps_fresh_or_unverified_live_limits_and_retires_stale_rounds(self):
        cog = self.make_integrated_baseline_cog()
        cog.integrated_live_baselines_loaded_at = 100
        cog.integrated_live_official_baselines = {"WR:444:single": 1518}
        cog._ensure_integrated_live_baselines = AsyncMock(return_value=True)
        cog._sync_integrated_live_workers = AsyncMock()
        now = datetime.now(timezone.utc)
        dates = {
            "Published": (now - timedelta(hours=2)).isoformat(),
            "Fresh": (now - timedelta(minutes=5)).isoformat(),
            "Invalid": "unknown",
        }
        competitions = [
            {"id": cid, "name": cid, "scoretaking_software": "internal",
             "start_date": now.date().isoformat(), "end_date": now.date().isoformat(),
             "results_posted_at": timestamp}
            for cid, timestamp in dates.items()
        ]
        cog._fetch_integrated_live_competitions = AsyncMock(return_value=competitions)
        entries = [
            {"current": True, "competition_id": cid, "result": 1313}
            for cid in dates
        ]
        row = {"data": {"record_storage_version": 2, "record_slots": {"WR:444:single": entries}}}
        with (
            patch.object(LIVE_RECORDS, "load_live_record_dedupe_row", return_value=row),
            patch.object(LIVE_RECORDS, "load_live_record_targets", return_value=[{"key": "si"}]),
        ):
            await cog._integrated_live_discovery(refresh_states=False)
        self.assertEqual(cog.integrated_live_published, {"Published"})
        self.assertEqual(cog.integrated_live_slot_baselines, {"WR:444:single": 1313})
        cog._sync_integrated_live_workers.assert_awaited_once_with(competitions[1:])

    async def test_serbian_sql_change_during_confirmation_does_not_block_slovenia(self):
        cog = self.make_integrated_baseline_cog()
        cog.records_check_lock = asyncio.Lock()
        cog._process_wca_live_records = AsyncMock()
        cog.integrated_live_baselines_loaded_at = 0
        cog.integrated_live_official_baselines = {"NR:SI:333:average": 400}
        record = make_record("2026TEST01", tag="NR")
        record["result"]["person"]["country"]["iso2"] = "SI"
        cog.integrated_live_achievements = {("Example2026", "333-r1"): [record]}
        si = {"key": "si", "countries": ["SI"]}
        rs = {"key": "rs", "countries": ["RS"]}
        with (
            patch.object(LIVE_RECORDS, "time", types.SimpleNamespace(monotonic=lambda: 180)),
            patch.object(LIVE_RECORDS, "load_live_record_dedupe_row", return_value={"data": {}}),
            patch.object(LIVE_RECORDS, "load_live_record_targets", side_effect=[[si], [si, rs]]) as load,
        ):
            for tracked in ({"SI", "RS"}, {"SI"}):
                cog.integrated_live_tracked_countries = tracked
                await cog._process_confirmed_integrated_live_records([[record]], 0)
                load.assert_called_with("wca_integrated")
                cog._process_wca_live_records.assert_awaited_once()
                self.assertEqual(cog._process_wca_live_records.await_args.args[1], [si])
                cog._process_wca_live_records.reset_mock()

    async def test_integrated_baseline_failure_invalidates_queued_delivery(self):
        cog = self.make_integrated_baseline_cog()
        cog.records_check_lock = asyncio.Lock()
        with patch.object(LIVE_RECORDS, "time", types.SimpleNamespace(monotonic=Mock(return_value=100))):
            cog._fetch_integrated_live_official_baselines = Mock(return_value={"WR:333:average": 400})
            self.assertTrue(await cog._ensure_integrated_live_baselines([]))
            epoch_before_failure = cog.integrated_live_baseline_epoch
            cog.integrated_live_confirmations["old"] = 100
            cog.integrated_live_confirmation_task = Mock()
            confirmation_task = cog.integrated_live_confirmation_task

            cog._fetch_integrated_live_official_baselines.side_effect = ValueError("partial feed")
            self.assertFalse(await cog._ensure_integrated_live_baselines([], force=True))
            self.assertFalse(cog._integrated_live_baselines_ready())
            self.assertFalse(cog.integrated_live_confirmations)
            confirmation_task.cancel.assert_called_once()

            cog._fetch_integrated_live_official_baselines.side_effect = None
            cog.integrated_live_last_full_reconciles["Old2026"] = 95
            self.assertTrue(await cog._ensure_integrated_live_baselines([]))
            self.assertFalse(cog.integrated_live_last_full_reconciles)
            with patch.object(LIVE_RECORDS, "load_live_record_targets") as load_targets:
                await cog._process_confirmed_integrated_live_records([], epoch_before_failure)
            load_targets.assert_not_called()

    async def test_incomplete_refresh_cannot_replace_existing_baselines(self):
        cog = self.make_integrated_baseline_cog()
        cog.integrated_live_baselines_loaded_at = 0
        cog.integrated_live_official_baselines = {
            "WR:333:average": 390,
            "ER:333:average": 430,
        }
        cog._fetch_integrated_live_official_baselines = Mock(
            return_value={"WR:333:average": 380}
        )
        self.assertFalse(await cog._ensure_integrated_live_baselines([], force=True))
        self.assertFalse(cog._integrated_live_baselines_ready())
        self.assertEqual(cog.integrated_live_official_baselines["ER:333:average"], 430)

    async def test_serbian_feed_failure_only_disables_serbian_national_classification(self):
        cog = self.make_integrated_baseline_cog()
        targets = [{"countries": ["SI", "HR", "RS"]}]
        regions = {"SI": "Slovenia", "HR": "Croatia", "RS": "Serbia"}
        cog.integrated_live_tracked_countries = set(regions)
        key = "NR:RS:333:single"
        cog.integrated_live_official_baselines = {key: 400}
        cog.integrated_live_slot_baselines = {key: 390}

        def records_for_region(region, tag):
            if region == "Serbia":
                raise ValueError("unavailable")
            records = []
            for event, kinds in LIVE_RECORDS.RECORD_TYPES_BY_EVENT.items():
                for kind in kinds:
                    record = make_record("2023TEST01", tag, kind)
                    result = record["result"]
                    result["person"]["country"]["iso2"] = "HR" if region == "Croatia" else "SI"
                    result["round"]["competitionEvent"]["event"]["id"] = event
                    records.append(record)
            return records

        with (
            patch.object(LIVE_RECORDS, "country_name_from_iso2", side_effect=regions.get),
            patch.object(LIVE_RECORDS, "fetch_official_records", side_effect=records_for_region),
            patch("builtins.print"),
        ):
            self.assertTrue(await cog._ensure_integrated_live_baselines(targets, force=True))
        baselines = cog._integrated_classification_baselines()
        self.assertNotIn(key, baselines)
        for prefix in ("WR", "ER", "NR:SI", "NR:HR"):
            self.assertIn(f"{prefix}:333:single", baselines)
        cog.integrated_live_official_baselines[key] = 400
        self.assertEqual(cog._integrated_classification_baselines()[key], 390)

    async def test_integrated_blocks_cold_start_and_expired_baselines_even_with_slots(self):
        cog = self.make_integrated_baseline_cog()
        record = make_record("2023GENG02")
        record.pop("tag")
        round_key = ("DeqingSmallSpecial2026", "333-r1")
        record["_integrated_round_key"] = round_key
        cog.integrated_live_slot_baselines = {"WR:333:average": 400}
        now = LIVE_RECORDS.INTEGRATED_LIVE_BASELINE_MAX_AGE_SECONDS
        with patch.object(LIVE_RECORDS, "time", types.SimpleNamespace(monotonic=Mock(return_value=now))):
            await cog._process_integrated_live_achievements(round_key, [record])
            self.assertFalse(cog.integrated_live_confirmations)

            cog.integrated_live_official_baselines = {"WR:333:average": 400}
            cog.integrated_live_baselines_loaded_at = 0
            await cog._process_integrated_live_achievements(round_key, [record])
            self.assertFalse(cog.integrated_live_confirmations)
        cog._schedule_integrated_live_confirmation.assert_not_called()

    async def test_integrated_requires_a_new_confirmation_window_after_recovery(self):
        cog = self.make_integrated_baseline_cog()
        cog._process_confirmed_integrated_live_records = AsyncMock()
        cog._fetch_integrated_live_official_baselines = Mock(
            return_value={"WR:333:average": 400}
        )
        round_key = ("DeqingSmallSpecial2026", "333-r1")
        record = make_record("2023GENG02")
        record.pop("tag")
        record["_integrated_round_key"] = round_key
        mocked_time = types.SimpleNamespace(monotonic=Mock(return_value=100))
        with patch.object(LIVE_RECORDS, "time", mocked_time):
            self.assertTrue(await cog._ensure_integrated_live_baselines([]))
            await cog._process_integrated_live_achievements(round_key, [record])

            mocked_time.monotonic.return_value = 240
            cog._fetch_integrated_live_official_baselines.side_effect = ValueError("unavailable")
            self.assertFalse(await cog._ensure_integrated_live_baselines([], force=True))

            mocked_time.monotonic.return_value = 300
            cog._fetch_integrated_live_official_baselines.side_effect = None
            self.assertTrue(await cog._ensure_integrated_live_baselines([]))
            await cog._process_integrated_live_achievements(round_key, [record])
            cog._process_confirmed_integrated_live_records.assert_not_awaited()

            mocked_time.monotonic.return_value = 480
            await cog._process_integrated_live_achievements(round_key, [record])
        cog._process_confirmed_integrated_live_records.assert_awaited_once()

    async def test_integrated_delivery_rechecks_epoch_after_channel_lookup(self):
        cog = self.make_integrated_baseline_cog()
        channel = types.SimpleNamespace(send=AsyncMock())

        async def fetch_channel(_channel_id):
            cog._invalidate_integrated_live_baselines()
            return channel

        cog.bot = types.SimpleNamespace(get_channel=Mock(return_value=None), fetch_channel=fetch_channel)
        cog.integrated_live_official_baselines = {"WR:333:average": 400}
        cog.integrated_live_baselines_loaded_at = 0
        record = make_record("2023GENG02")
        with (
            patch.object(LIVE_RECORDS, "build_record_group_embed"),
            patch.object(LIVE_RECORDS, "reserve_pending_records") as reserve,
            patch.object(LIVE_RECORDS, "time", types.SimpleNamespace(monotonic=Mock(return_value=100))),
        ):
            await cog._process_wca_live_records(
                [record], [{"key": "si", "include_wr": True, "channel": "1"}],
                {}, {}, {}, source="wca_integrated", integrated_baseline_epoch=0,
            )
        self.assertIsNone(cog.integrated_live_baselines_loaded_at)
        reserve.assert_not_called()
        channel.send.assert_not_awaited()

    async def test_partial_official_snapshot_does_not_send_lower_moniker(self):
        cog = object.__new__(LIVE_RECORDS.liveRecordsCog)
        cog._process_official_records = AsyncMock()
        targets = [{"key": "si", "include_wr": True, "include_er": True}]

        with (
            patch.object(LIVE_RECORDS, "load_live_record_targets", return_value=targets),
            patch.object(LIVE_RECORDS, "load_live_record_dedupe_row", return_value={"data": {}}),
            patch.object(LIVE_RECORDS, "fetch_official_records", side_effect=[
                ValueError("World returned HTML"), [make_record("2023GENG02", tag="ER")],
            ]) as fetch,
            patch("builtins.print"),
        ):
            await cog._wca_official_records_check()
        self.assertEqual(fetch.call_args_list, [call("World", "WR"), call("_Europe", "ER")])
        cog._process_official_records.assert_not_awaited()

    async def test_authorized_command_defers_publicly_before_database_work(self):
        events = []
        ctx = types.SimpleNamespace(
            guild_id=123,
            author=types.SimpleNamespace(id=697176514676129933, roles=[]),
            defer=AsyncMock(
                side_effect=lambda **_kwargs: events.append("defer")
            ),
            edit=AsyncMock(
                side_effect=lambda **_kwargs: events.append("edit")
            ),
            respond=AsyncMock(),
        )
        cog = object.__new__(LIVE_RECORDS.liveRecordsCog)
        cog.bot = types.SimpleNamespace(loop=types.SimpleNamespace(create_task=Mock()))
        cog.records_check_lock = asyncio.Lock()
        cog.record_source_states = dict(LIVE_RECORDS.RECORD_SOURCE_DEFAULTS)
        cog.wca_live_confirmations = {}
        cog.wca_live_confirmation_task = None

        def save_source(source, enabled):
            events.append("save")
            states = dict(LIVE_RECORDS.RECORD_SOURCE_DEFAULTS)
            states[source] = enabled
            return states, {}

        with (
            patch.object(LIVE_RECORDS, "RECORD_SOURCE_GUILD_IDS", [123]),
            patch.object(
                LIVE_RECORDS,
                "save_record_source_state",
                side_effect=save_source,
            ),
        ):
            await LIVE_RECORDS.liveRecordsCog.recordsource.callback(
                cog,
                ctx,
                "wca_live",
                "off",
            )

        self.assertEqual(events, ["defer", "save", "edit"])
        ctx.defer.assert_awaited_once_with(ephemeral=False)
        response = ctx.edit.await_args.kwargs["content"]
        self.assertIn("**WCA Live:** Off", response)
        self.assertNotIn("enabled", response)
        self.assertNotIn("disabled", response)

    async def test_turning_integrated_source_on_clears_auto_pause(self):
        scheduled = []

        def consume_coroutine(coroutine):
            scheduled.append(coroutine)
            coroutine.close()
            return Mock()

        ctx = types.SimpleNamespace(
            guild_id=123,
            author=types.SimpleNamespace(id=697176514676129933, roles=[]),
            defer=AsyncMock(),
            edit=AsyncMock(),
            respond=AsyncMock(),
        )
        cog = object.__new__(LIVE_RECORDS.liveRecordsCog)
        cog.bot = types.SimpleNamespace(
            loop=types.SimpleNamespace(create_task=consume_coroutine)
        )
        cog.records_check_lock = asyncio.Lock()
        cog.record_source_states = dict(LIVE_RECORDS.RECORD_SOURCE_DEFAULTS)
        cog.integrated_live_pause_reason = "old contract mismatch"
        cog.integrated_live_contract_error_times = [1]

        states = dict(LIVE_RECORDS.RECORD_SOURCE_DEFAULTS)
        states["wca_integrated"] = True
        with (
            patch.object(LIVE_RECORDS, "RECORD_SOURCE_GUILD_IDS", [123]),
            patch.object(
                LIVE_RECORDS,
                "save_record_source_state",
                return_value=(states, {}),
            ),
        ):
            await LIVE_RECORDS.liveRecordsCog.recordsource.callback(
                cog,
                ctx,
                "wca_integrated",
                "on",
            )

        self.assertIsNone(cog.integrated_live_pause_reason)
        self.assertEqual(cog.integrated_live_contract_error_times, [])
        self.assertEqual(len(scheduled), 1)
        self.assertIn(
            "**Integrated WCA Live:** On",
            ctx.edit.await_args.kwargs["content"],
        )

    async def test_disabled_source_skips_immediate_check(self):
        cog = object.__new__(LIVE_RECORDS.liveRecordsCog)
        cog.records_check_lock = asyncio.Lock()
        cog.record_source_states = dict(LIVE_RECORDS.RECORD_SOURCE_DEFAULTS)
        cog.record_source_states["wca_live"] = False
        cog._wca_live_check = AsyncMock()

        await cog._run_enabled_record_source_once("wca_live")

        cog._wca_live_check.assert_not_awaited()

    async def test_enabled_source_runs_immediate_check(self):
        cog = object.__new__(LIVE_RECORDS.liveRecordsCog)
        cog.records_check_lock = asyncio.Lock()
        cog.record_source_states = dict(LIVE_RECORDS.RECORD_SOURCE_DEFAULTS)
        cog._wca_live_check = AsyncMock()

        await cog._run_enabled_record_source_once("wca_live")

        cog._wca_live_check.assert_awaited_once_with()


if __name__ == "__main__":
    unittest.main()
