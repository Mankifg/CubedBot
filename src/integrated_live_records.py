from datetime import date, timedelta

from src.record_slots import EUROPEAN_ISO2, slot_key


INTEGRATED_LIVE_API_BASE = "https://www.worldcubeassociation.org/api"


class IntegratedLiveContractError(ValueError):
    """The public Integrated Live Results response no longer matches our contract."""


def _required_text(value, field):
    if not isinstance(value, str) or not value.strip():
        raise IntegratedLiveContractError(f"{field} must be a non-empty string")
    return value.strip()


def active_internal_competitions(payload, today, grace_days=2):
    """Validate discovery data and return active Integrated Live Results comps."""
    if not isinstance(payload, list):
        raise IntegratedLiveContractError("competition discovery must be a list")

    active = []
    seen = set()
    for competition in payload:
        if not isinstance(competition, dict):
            raise IntegratedLiveContractError("competition entry must be an object")
        scoretaking_software = competition.get("scoretaking_software")
        if not isinstance(scoretaking_software, str) or not scoretaking_software:
            raise IntegratedLiveContractError(
                "competition.scoretaking_software must be a non-empty string"
            )
        if scoretaking_software != "internal":
            continue

        competition_id = _required_text(competition.get("id"), "competition.id")
        _required_text(competition.get("name"), "competition.name")
        try:
            start_date = date.fromisoformat(
                _required_text(competition.get("start_date"), "competition.start_date")
            )
            end_date = date.fromisoformat(
                _required_text(competition.get("end_date"), "competition.end_date")
            )
        except ValueError as exc:
            raise IntegratedLiveContractError(
                f"competition {competition_id} has invalid dates"
            ) from exc

        if (
            competition_id not in seen
            and start_date <= today <= end_date + timedelta(days=grace_days)
        ):
            active.append(competition)
            seen.add(competition_id)
    return active


def validate_rounds_payload(payload):
    if not isinstance(payload, dict) or not isinstance(payload.get("rounds"), list):
        raise IntegratedLiveContractError("round list must contain a rounds array")

    rounds = []
    seen = set()
    for round_data in payload["rounds"]:
        if not isinstance(round_data, dict):
            raise IntegratedLiveContractError("round entry must be an object")
        round_id = _required_text(round_data.get("id"), "round.id")
        _required_text(round_data.get("state"), f"round {round_id}.state")
        if round_id not in seen:
            rounds.append(round_data)
            seen.add(round_id)
    return rounds


def snapshot_to_achievements(snapshot, competition, event_names):
    """Normalize one authoritative round snapshot without trusting record tags."""
    if not isinstance(snapshot, dict):
        raise IntegratedLiveContractError("round snapshot must be an object")
    if not isinstance(competition, dict):
        raise IntegratedLiveContractError("competition metadata must be an object")

    competition_id = _required_text(competition.get("id"), "competition.id")
    competition_name = _required_text(competition.get("name"), "competition.name")
    round_id = _required_text(snapshot.get("id"), "snapshot.id")
    _required_text(snapshot.get("state_hash"), f"snapshot {round_id}.state_hash")

    competitors = snapshot.get("competitors")
    results = snapshot.get("results")
    if not isinstance(competitors, list) or not isinstance(results, list):
        raise IntegratedLiveContractError(
            f"snapshot {round_id} must contain competitors and results arrays"
        )

    competitors_by_id = {}
    for competitor in competitors:
        if not isinstance(competitor, dict):
            raise IntegratedLiveContractError("competitor entry must be an object")
        registration_id = competitor.get("id")
        if not isinstance(registration_id, int):
            raise IntegratedLiveContractError("competitor.id must be an integer")
        person_name = _required_text(competitor.get("name"), "competitor.name")
        country_iso2 = _required_text(
            competitor.get("country_iso2"),
            f"competitor {registration_id}.country_iso2",
        ).upper()
        wca_id = competitor.get("wca_id")
        if wca_id is not None and not isinstance(wca_id, str):
            raise IntegratedLiveContractError("competitor.wca_id must be text or null")
        competitors_by_id[registration_id] = {
            "name": person_name,
            "wcaId": (wca_id or "").strip(),
            "country": {
                "iso2": country_iso2,
                "name": country_iso2,
            },
        }

    achievements = []
    for result in results:
        if not isinstance(result, dict):
            raise IntegratedLiveContractError("result entry must be an object")
        registration_id = result.get("registration_id")
        if not isinstance(registration_id, int):
            raise IntegratedLiveContractError("result.registration_id must be an integer")
        person = competitors_by_id.get(registration_id)
        if person is None:
            raise IntegratedLiveContractError(
                f"result references unknown competitor {registration_id}"
            )

        event_id = _required_text(result.get("event_id"), "result.event_id")
        result_round_id = _required_text(
            result.get("round_wcif_id"),
            "result.round_wcif_id",
        )
        if result_round_id != round_id:
            raise IntegratedLiveContractError(
                f"result round {result_round_id} does not match snapshot {round_id}"
            )

        best = result.get("best")
        average = result.get("average")
        if not isinstance(best, int) or not isinstance(average, int):
            raise IntegratedLiveContractError("result best and average must be integers")

        attempts = result.get("attempts")
        if not isinstance(attempts, list):
            raise IntegratedLiveContractError("result.attempts must be an array")
        normalized_attempts = []
        for attempt in attempts:
            if (
                not isinstance(attempt, dict)
                or not isinstance(attempt.get("attempt_number"), int)
                or not isinstance(attempt.get("value"), int)
            ):
                raise IntegratedLiveContractError(
                    "attempt must contain integer attempt_number and value"
                )
            normalized_attempts.append((attempt["attempt_number"], attempt["value"]))
        normalized_attempts.sort(key=lambda item: item[0])

        event_name = event_names.get(event_id)
        if event_name is None:
            continue
        base_result = {
            "attempts": [
                {"result": value}
                for _attempt_number, value in normalized_attempts
            ],
            "person": person,
            "round": {
                "id": round_id,
                "competitionEvent": {
                    "event": {
                        "id": event_id,
                        "name": event_name,
                    },
                    "competition": {
                        "id": competition_id,
                        "wcaId": competition_id,
                        "name": competition_name,
                    },
                },
            },
        }
        result_id = result.get("result_id")
        if not isinstance(result_id, int):
            result_id = registration_id
        for record_type, value in (("single", best), ("average", average)):
            if value <= 0:
                continue
            achievements.append({
                "id": (
                    f"wca-integrated:{competition_id}:{round_id}:"
                    f"{result_id}:{record_type}:{value}"
                ),
                "type": record_type,
                "attemptResult": value,
                "result": base_result,
                "_integrated_round_key": (competition_id, round_id),
            })

    return achievements


def baselines_from_tagged_records(records):
    baselines = {}
    for record in records:
        if not isinstance(record, dict):
            continue
        try:
            tag = str(record.get("tag") or "").upper().replace("CR", "ER")
            event_id = record["result"]["round"]["competitionEvent"]["event"]["id"]
            record_type = record["type"]
            value = record["attemptResult"]
            country_iso2 = str(
                record["result"]["person"]["country"].get("iso2") or ""
            ).upper()
        except (AttributeError, KeyError, TypeError):
            continue
        if not isinstance(value, int) or value <= 0:
            continue
        if tag == "WR":
            key = slot_key("WR", event_id, record_type)
        elif tag == "ER":
            key = slot_key("ER", event_id, record_type)
        elif tag == "NR" and country_iso2:
            key = slot_key("NR", event_id, record_type, country_iso2)
        else:
            continue
        baselines[key] = min(value, baselines.get(key, value))
    return baselines


def current_slot_baselines(slots):
    baselines = {}
    if not isinstance(slots, dict):
        return baselines
    for key, entries in slots.items():
        if not isinstance(entries, list):
            continue
        values = [
            entry.get("result")
            for entry in entries
            if isinstance(entry, dict)
            and entry.get("current") is True
            and isinstance(entry.get("result"), int)
            and entry["result"] > 0
        ]
        if values:
            baselines[str(key)] = min(values)
    return baselines


def merge_baselines(*baseline_maps):
    merged = {}
    for baseline_map in baseline_maps:
        if not isinstance(baseline_map, dict):
            continue
        for key, value in baseline_map.items():
            if isinstance(value, int) and value > 0:
                merged[str(key)] = min(value, merged.get(str(key), value))
    return merged


def _eligible_slot_keys(achievement, tracked_countries):
    result = achievement["result"]
    event_id = result["round"]["competitionEvent"]["event"]["id"]
    record_type = achievement["type"]
    country_iso2 = str(result["person"]["country"].get("iso2") or "").upper()
    keys = [("WR", slot_key("WR", event_id, record_type))]
    if country_iso2 in EUROPEAN_ISO2:
        keys.append(("CR", slot_key("ER", event_id, record_type)))
    if country_iso2 in tracked_countries:
        keys.append(("NR", slot_key("NR", event_id, record_type, country_iso2)))
    return keys


def classify_achievements(achievements, baselines, tracked_countries):
    """Classify current live leaders, using no native ILR record-tag fields."""
    baselines = merge_baselines(baselines)
    tracked_countries = {
        str(country).upper()
        for country in tracked_countries
        if isinstance(country, str)
    }
    valid = []
    for achievement in achievements:
        if not isinstance(achievement, dict):
            continue
        try:
            value = achievement["attemptResult"]
            _eligible_slot_keys(achievement, tracked_countries)
        except (AttributeError, KeyError, TypeError):
            continue
        if isinstance(value, int) and value > 0:
            valid.append(achievement)

    live_bests = dict(baselines)
    for achievement in valid:
        value = achievement["attemptResult"]
        for _tag, key in _eligible_slot_keys(achievement, tracked_countries):
            if key in baselines:
                live_bests[key] = min(value, live_bests.get(key, value))

    classified = []
    for achievement in valid:
        value = achievement["attemptResult"]
        tag = None
        for candidate_tag, key in _eligible_slot_keys(
            achievement,
            tracked_countries,
        ):
            if key in baselines and value == live_bests.get(key):
                tag = candidate_tag
                break
        if tag is None:
            continue
        record = dict(achievement)
        record["tag"] = tag
        classified.append(record)
    return classified
