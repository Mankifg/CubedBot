import unittest
from datetime import date

from src.integrated_live_records import (
    IntegratedLiveContractError,
    active_internal_competitions,
    classify_achievements,
    current_slot_baselines,
    snapshot_to_achievements,
    validate_rounds_payload,
)


EVENT_NAMES = {"333": "3x3x3 Cube"}
COMPETITION = {
    "id": "IntegratedTest2026",
    "name": "Integrated Test 2026",
}


def make_snapshot(best=500, average=600, country_iso2="SI"):
    return {
        "id": "333-r1",
        "competitors": [{
            "id": 10,
            "name": "Test Competitor",
            "country_iso2": country_iso2,
            "wca_id": "2026TEST01",
        }],
        "results": [{
            "registration_id": 10,
            "best": best,
            "average": average,
            "single_record_tag": "WR",
            "average_record_tag": "CR",
            "event_id": "333",
            "attempts": [
                {"attempt_number": 2, "value": 520},
                {"attempt_number": 1, "value": best},
                {"attempt_number": 3, "value": 610},
                {"attempt_number": 4, "value": 670},
                {"attempt_number": 5, "value": 700},
            ],
            "result_id": 99,
            "round_wcif_id": "333-r1",
        }],
        "state_hash": "abc123",
    }


def make_achievement(value, country_iso2, person_id):
    snapshot = make_snapshot(best=value, average=0, country_iso2=country_iso2)
    snapshot["competitors"][0]["id"] = person_id
    snapshot["competitors"][0]["wca_id"] = f"2026TEST{person_id:02d}"
    snapshot["competitors"][0]["name"] = f"Competitor {person_id}"
    snapshot["results"][0]["registration_id"] = person_id
    snapshot["results"][0]["result_id"] = person_id
    snapshot["results"][0]["attempts"][0]["value"] = value
    return snapshot_to_achievements(
        snapshot,
        COMPETITION,
        EVENT_NAMES,
    )[0]


class IntegratedLiveRecordsTests(unittest.TestCase):
    def test_active_discovery_requires_internal_and_monitoring_window(self):
        payload = [
            {
                "id": "Active2026",
                "name": "Active 2026",
                "start_date": "2026-10-17",
                "end_date": "2026-10-18",
                "scoretaking_software": "internal",
            },
            {
                "id": "Legacy2026",
                "name": "Legacy 2026",
                "start_date": "2026-10-18",
                "end_date": "2026-10-18",
                "scoretaking_software": "wca_live",
            },
            {
                "id": "Old2026",
                "name": "Old 2026",
                "start_date": "2026-10-01",
                "end_date": "2026-10-02",
                "scoretaking_software": "internal",
            },
        ]

        active = active_internal_competitions(payload, date(2026, 10, 18))

        self.assertEqual([competition["id"] for competition in active], [
            "Active2026",
        ])

    def test_round_and_snapshot_contracts_fail_closed(self):
        with self.assertRaises(IntegratedLiveContractError):
            active_internal_competitions([
                {
                    "id": "Unknown2026",
                    "name": "Unknown 2026",
                    "start_date": "2026-10-18",
                    "end_date": "2026-10-18",
                },
            ], date(2026, 10, 18))
        with self.assertRaises(IntegratedLiveContractError):
            validate_rounds_payload({"rounds": [{"id": "333-r1"}]})
        with self.assertRaises(IntegratedLiveContractError):
            snapshot_to_achievements(
                {"id": "333-r1", "competitors": [], "results": []},
                COMPETITION,
                EVENT_NAMES,
            )

    def test_snapshot_ignores_native_record_tags_and_sorts_attempts(self):
        achievements = snapshot_to_achievements(
            make_snapshot(),
            COMPETITION,
            EVENT_NAMES,
        )

        self.assertEqual(
            [(item["type"], item["attemptResult"]) for item in achievements],
            [("single", 500), ("average", 600)],
        )
        self.assertNotIn("tag", achievements[0])
        self.assertNotIn("tag", achievements[1])
        self.assertEqual(
            [attempt["result"] for attempt in achievements[0]["result"]["attempts"]],
            [500, 520, 610, 670, 700],
        )

    def test_snapshot_rejects_an_event_swapped_within_the_same_round(self):
        snapshot = make_snapshot()
        snapshot["results"][0]["event_id"] = "clock"
        with self.assertRaises(IntegratedLiveContractError):
            snapshot_to_achievements(snapshot, COMPETITION, EVENT_NAMES)

    def test_inconsistent_scorecard_drops_out_until_corrected(self):
        snapshot = make_snapshot()
        row = snapshot["results"][0]
        for change in (
            {"best": 237},
            {"attempts": row["attempts"][:3]},
            {"attempts": row["attempts"][:4] + [row["attempts"][0]]},
            {"attempts": row["attempts"][:4] + [{"attempt_number": 5, "value": 0}]},
        ):
            with self.subTest(change=change):
                snapshot["results"] = [{**row, **change}, row]
                parsed = snapshot_to_achievements(snapshot, COMPETITION, EVENT_NAMES)
                self.assertEqual([item["attemptResult"] for item in parsed], [500, 600])

    def test_valid_cutoff_single_and_mean_of_three_are_preserved(self):
        snapshot = make_snapshot(best=500, average=0)
        row = snapshot["results"][0]
        row["attempts"] = row["attempts"][1:2]
        parsed = snapshot_to_achievements(snapshot, COMPETITION, EVENT_NAMES)
        self.assertEqual([item["type"] for item in parsed], ["single"])

        snapshot["format"] = "m"
        snapshot["id"] = row["round_wcif_id"] = "777-r1"
        row.update(event_id="777", average=600)
        row["attempts"].extend([
            {"attempt_number": 2, "value": 600},
            {"attempt_number": 3, "value": 700},
        ])
        parsed = snapshot_to_achievements(snapshot, COMPETITION, {"777": "7x7x7"})
        self.assertEqual([item["type"] for item in parsed], ["single", "average"])

    def test_classifier_uses_highest_moniker_only(self):
        records = classify_achievements(
            [
                make_achievement(290, "CN", 1),
                make_achievement(320, "SI", 2),
                make_achievement(380, "HR", 3),
                make_achievement(410, "RS", 4),
            ],
            {
                "WR:333:single": 300,
                "ER:333:single": 350,
                "NR:SI:333:single": 400,
                "NR:HR:333:single": 410,
                "NR:RS:333:single": 420,
            },
            {"SI", "HR", "RS"},
        )

        self.assertEqual(
            [(record["attemptResult"], record["tag"]) for record in records],
            [(290, "WR"), (320, "CR"), (380, "NR"), (410, "NR")],
        )

    def test_faster_live_result_suppresses_slower_transient_candidate(self):
        records = classify_achievements(
            [
                make_achievement(350, "CN", 1),
                make_achievement(340, "US", 2),
            ],
            {"WR:333:single": 400},
            set(),
        )

        self.assertEqual(
            [(record["attemptResult"], record["tag"]) for record in records],
            [(340, "WR")],
        )

    def test_equal_live_records_are_both_retained(self):
        records = classify_achievements(
            [
                make_achievement(350, "CN", 1),
                make_achievement(350, "US", 2),
            ],
            {"WR:333:single": 400},
            set(),
        )

        self.assertEqual(len(records), 2)
        self.assertTrue(all(record["tag"] == "WR" for record in records))

    def test_missing_baseline_never_creates_a_candidate(self):
        self.assertEqual(
            classify_achievements(
                [make_achievement(100, "SI", 1)],
                {},
                {"SI"},
            ),
            [],
        )

    def test_current_slot_history_is_a_live_baseline(self):
        baselines = current_slot_baselines({
            "WR:333:single": [
                {"current": False, "result": 350},
                {"current": True, "result": 320},
                {"current": True, "result": 320},
            ],
        })

        self.assertEqual(baselines, {"WR:333:single": 320})

    def test_published_misentry_cannot_hide_a_later_unpublished_record(self):
        key = "WR:444:single"
        slots = {key: [
            {"current": False, "result": 1261, "competition_id": "Historical"},
            {"current": True, "result": 1313, "competition_id": "WaterlooAutumn2026"},
            {
                "current": False, "result": 1500, "competition_id": "New",
                "confirmed_at": "2026-12-14T16:00:00Z", "deliveries": {"si": {}},
            },
        ]}
        self.assertEqual(current_slot_baselines(slots), {key: 1313})
        published = {"WaterlooAutumn2026"}
        self.assertEqual(current_slot_baselines(slots, published), {key: 1500})
        self.assertEqual(current_slot_baselines(slots, published | {"New"}), {})
        self.assertTrue(slots[key][1]["current"])


if __name__ == "__main__":
    unittest.main()
