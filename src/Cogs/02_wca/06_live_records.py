import asyncio
import json
import os
import random
import secrets
import discord
import aiohttp
from discord.ext import commands
import requests
import traceback
import time
import unicodedata

from datetime import datetime, timedelta
from discord.ext import tasks
from urllib.parse import quote, urlencode
from zoneinfo import ZoneInfo

import src.wca_function as wca_function
import src.db as db
import src.functions as functions
from src.cubing_china_records import (
    CUBING_CHINA_API_BASE,
    active_wca_competitions,
    live_result_to_records,
)
from src.guild_access import primary_guild_ids, serbian_guild
from src.integrated_live_records import (
    INTEGRATED_LIVE_API_BASE,
    IntegratedLiveContractError,
    active_internal_competitions,
    baselines_from_tagged_records,
    classify_achievements,
    current_slot_baselines,
    live_slot_entries,
    merge_baselines,
    snapshot_to_achievements,
    validate_rounds_payload,
)
from src.record_slots import (
    EUROPEAN_ISO2,
    RECORD_TYPES_BY_EVENT,
    already_delivered,
    ensure_record_slots,
    is_slot_storage,
    merge_record_slots,
    record_delivery,
    slot_key,
    utc_now_iso,
)
from src.wca_official_records import (
    REQUIRED_RECORDS,
    SERBIA_REQUIRED_RECORDS,
    fetch_official_record_rows,
    records_page_url,
)

SERBIA_REQUIRED_SLOTS = {
    slot_key("NR", event, kind, "RS") for event, kind in SERBIA_REQUIRED_RECORDS
}
WORLD_REQUIRED_SLOTS = {
    slot_key("WR", event, kind) for event, kind in REQUIRED_RECORDS
}

MEAN_EVENT_IDS = {"444bf", "555bf", "333fm", "666", "777"}
CUBING_CHINA_ENABLED = os.getenv(
    "CUBING_CHINA_RECORDS_ENABLED",
    "1",
).strip().lower() not in {"0", "false", "no", "off"}
CUBING_CHINA_SNAPSHOT_SECONDS = 60
CUBING_CHINA_CONFIRMATION_SECONDS = 180
CUBING_CHINA_GRACE_DAYS = 2
CUBING_CHINA_TIMEZONE = ZoneInfo("Asia/Shanghai")
WCA_LIVE_POLL_SECONDS = 300
WCA_LIVE_CONFIRMATION_SECONDS = 180
LIVE_RECORD_HOLD_SECONDS = 2 * 60 * 60
LIVE_RECORD_RECHECK_SECONDS = 10 * 60
# Percent improvement, (single, average/mean) for WR/ER and NR respectively.
LIVE_RECORD_THRESHOLDS = {
    event: (international, national)
    for events, international, national in (
        (("444", "555", "666", "777", "minx"), (10, 7), (15, 12)),
        (("333", "333oh", "333fm"), (12, 8), (20, 12)),
        (("clock", "sq1", "fto"), (12, 10), (25, 20)),
        (("222", "pyram", "skewb"), (18, 12), (25, 20)),
        (("333bf",), (12, 10), (35, 35)),
        (("444bf", "555bf"), (12, 20), (35, 35)),
    )
    for event in events
}
INTEGRATED_LIVE_DISCOVERY_SECONDS = 900
INTEGRATED_LIVE_SNAPSHOT_SECONDS = 300
INTEGRATED_LIVE_FULL_RECONCILE_SECONDS = 1800
INTEGRATED_LIVE_CONFIRMATION_SECONDS = 180
INTEGRATED_LIVE_BASELINE_SECONDS = 3600
INTEGRATED_LIVE_BASELINE_MAX_AGE_SECONDS = 5400
INTEGRATED_LIVE_GRACE_DAYS = 2
INTEGRATED_LIVE_DISCOVERY_PAGE_SIZE = 100
INTEGRATED_LIVE_DISCOVERY_MAX_PAGES = 20
# WCA public API controllers allow 60 requests/minute. Keep 20% headroom.
INTEGRATED_LIVE_REQUEST_MIN_INTERVAL_SECONDS = 1.25
INTEGRATED_LIVE_RATE_LIMIT_FALLBACK_SECONDS = 61
INTEGRATED_LIVE_REQUEST_ATTEMPTS = 2
INTEGRATED_LIVE_CONTRACT_ERROR_WINDOW_SECONDS = 3600
INTEGRATED_LIVE_CONTRACT_ERROR_LIMIT = 3
RECORD_SOURCE_DEFAULTS = {
    "wca_live": True,
    "cubing_china": True,
    "wca_official": True,
    "wca_integrated": False,
}
RECORD_SOURCE_LABELS = {
    "wca_live": "WCA Live",
    "cubing_china": "Cubing China",
    "wca_official": "WCA Official",
    "wca_integrated": "Integrated WCA Live",
}
RECORD_SOURCE_CONTROL_USER_IDS = {
    697176514676129933,
    732917883591589920,
}
RECORD_SOURCE_CONTROL_ROLE_IDS = set()
RECORD_SOURCE_GUILD_IDS = primary_guild_ids()
RECORD_SOURCE_CHOICES = [
    discord.OptionChoice("All", "all"),
    *(
        discord.OptionChoice(label, source)
        for source, label in RECORD_SOURCE_LABELS.items()
    ),
]
RECORD_SOURCE_STATE_CHOICES = [
    discord.OptionChoice("On", "on"),
    discord.OptionChoice("Off", "off"),
]

def cubing_china_stream_failure_state(
    backoff_failures,
    warning_failures,
    connected_seconds,
):
    if connected_seconds >= 60:
        return 0, warning_failures, False
    backoff_failures += 1
    warning_failures += 1
    should_warn = warning_failures == 1 or warning_failures % 10 == 0
    return backoff_failures, warning_failures, should_warn


def integrated_live_retry_after_seconds(headers):
    value = headers.get("Retry-After") if hasattr(headers, "get") else None
    try:
        return max(0.0, float(value))
    except (TypeError, ValueError):
        return INTEGRATED_LIVE_RATE_LIMIT_FALLBACK_SECONDS

WCA_EVENT_NAMES = {
    "222": "2x2x2 Cube",
    "333": "3x3x3 Cube",
    "444": "4x4x4 Cube",
    "555": "5x5x5 Cube",
    "666": "6x6x6 Cube",
    "777": "7x7x7 Cube",
    "333bf": "3x3x3 Blindfolded",
    "333fm": "3x3x3 Fewest Moves",
    "333mbf": "3x3x3 Multi-Blind",
    "333oh": "3x3x3 One-Handed",
    "clock": "Clock",
    "minx": "Megaminx",
    "pyram": "Pyraminx",
    "skewb": "Skewb",
    "sq1": "Square-1",
    "fto": "Face-Turning Octahedron",
    "444bf": "4x4x4 Blindfolded",
    "555bf": "5x5x5 Blindfolded",
}

def _person_country_iso2(record):
    person = record.get("result", {}).get("person", {})
    return str(person.get("country", {}).get("iso2", "")).upper()

def _record_tag(record):
    return str(record.get("tag", "")).upper()

def should_post_record(record):
    tag = _record_tag(record)
    country_iso2 = _person_country_iso2(record)
    if country_iso2 == "SI" or tag == "WR":
        return True
    if tag == "CR":
        return country_iso2 in EUROPEAN_ISO2
    return False

def target_should_post_record(record, target):
    tag = _record_tag(record)
    country_iso2 = _person_country_iso2(record)
    countries = {
        str(country).upper()
        for country in target.get("countries", [])
        if isinstance(country, str)
    }

    if tag == "NR" and country_iso2 in countries:
        return True
    if tag == "WR" and bool(target.get("include_wr")):
        return True
    if tag in {"CR", "ER"} and bool(target.get("include_er")) and country_iso2 in EUROPEAN_ISO2:
        return True
    return False

def display_tag(record):
    tag = str(record.get("tag", "")).upper()
    country_iso2 = str(record.get("result", {}).get("person", {}).get("country", {}).get("iso2", "")).upper()
    if tag == "CR" and country_iso2 in EUROPEAN_ISO2:
        return "ER"
    return tag

def display_record_type(record_type, event_id):
    if record_type == "average" and event_id in MEAN_EVENT_IDS:
        return "mean"
    return record_type

def format_record_result(event_id, record_type, value):
    if event_id == "333fm" and record_type == "average":
        return f"{value / 100:.2f}"
    return functions.convert_to_human_frm(value, event_id)

def trimmed_attempt_indices(event_id, times):
    if event_id in MEAN_EVENT_IDS or event_id == "333mbf" or len(times) != 5:
        return set()

    invalid_indices = [
        index
        for index, time in enumerate(times)
        if time in {-1, -2}
    ]
    worst_index = invalid_indices[-1] if invalid_indices else None

    valid_times = [
        (index, time)
        for index, time in enumerate(times)
        if isinstance(time, int) and time > 0
    ]
    if valid_times:
        best_value = min(time for _index, time in valid_times)
        best_index = next(
            index
            for index, time in valid_times
            if time == best_value
        )
    else:
        best_index = None

    if worst_index is None and valid_times:
        worst_value = max(time for _index, time in valid_times)
        worst_index = next(
            index
            for index, time in reversed(valid_times)
            if time == worst_value
        )

    return {
        index
        for index in {best_index, worst_index}
        if index is not None
    }

def format_record_attempts(event_id, times):
    trimmed_indices = trimmed_attempt_indices(event_id, times)
    formatted_times = []
    for index, time in enumerate(times):
        formatted_time = functions.convert_to_human_frm(time, event_id)
        if index in trimmed_indices:
            formatted_time = f"({formatted_time})"
        formatted_times.append(formatted_time)
    return ", ".join(formatted_times)

def format_record_solves(event_id, record_type, times, result_value):
    if event_id == "333mbf":
        return ""

    # Live rounds can still be in progress. Official results also pad unused
    # attempts with zeros, including rounds that ended at a cutoff.
    times = [value for value in times if value != 0]
    formatted_times = format_record_attempts(event_id, times)
    if record_type == "average":
        return formatted_times
    expected = 3 if event_id in MEAN_EVENT_IDS else 5
    if len(times) != expected:
        return formatted_times
    if event_id == "333fm" and all(isinstance(time, int) and time > 0 for time in times):
        return f"{sum(times) / len(times):.2f} | {formatted_times}"
    scoring_times = [-1 if value == -2 else value for value in times]
    # 3BLD uses best-of-five for placement but its record average is an Ao5.
    average = functions.avg_of(scoring_times, "333" if event_id == "333bf" else event_id)
    return f"{functions.convert_to_human_frm(average, event_id)} | {formatted_times}"

def event_display_name(event_id):
    return WCA_EVENT_NAMES.get(event_id, event_id)

def canonical_text(value):
    if value is None:
        return "unknown"
    text = unicodedata.normalize("NFKD", str(value))
    return "".join(
        char.lower()
        for char in text
        if char.isascii() and char.isalnum()
    ) or "unknown"

def serbian_record_tags_by_source(data):
    # A settings-only rs entry also suppresses automatic routing on older builds.
    targets = data.get("records_targets") if isinstance(data, dict) else None
    if not isinstance(targets, list):
        return {}
    entries = [t for t in targets if isinstance(t, dict) and t.get("key") == "rs"]
    if len(entries) != 1:
        return {}
    serbia = serbian_guild()
    if not serbia:
        return {}
    # Keep the original NR switches off when staging WRs on older builds.
    enabled = {}
    for tag, field in (("NR", "record_sources"), ("WR", "wr_sources")):
        settings = entries[0].get(field)
        if not isinstance(settings, dict) or (tag == "WR" and serbia.wr_channel is None):
            continue
        for source in RECORD_SOURCE_DEFAULTS:
            if settings.get(source) is True:
                enabled.setdefault(source, set()).add(tag)
    return enabled


def load_live_record_targets(source):
    row = db.load_second_table_idd(3)
    data = row.get("data")
    if not isinstance(data, dict):
        return []

    primary_enabled = normalize_record_source_states(data)[source]
    # Backward-compatible fallback for the old single-target layout.
    if isinstance(data.get("records_channel"), str):
        if not primary_enabled:
            return []
        return [{
            "key": "si",
            "channel": data["records_channel"],
            "countries": ["SI"],
            "include_wr": True,
            "include_er": True,
        }]

    targets = data.get("records_targets")
    if not isinstance(targets, list):
        return []
    targets = [
        target for target in targets
        if primary_enabled and isinstance(target, dict) and target.get("key") != "rs"
    ]
    tags = serbian_record_tags_by_source(data).get(source)
    if tags:
        # Channel and country always come from the validated guild configuration.
        serbia = serbian_guild()
        target = {
            "key": "rs", "guild_id": serbia.guild_id,
            "countries": ["RS"] if "NR" in tags else [],
            "include_wr": "WR" in tags, "include_er": False,
        }
        if "NR" in tags:
            target["channel"] = serbia.records_channel
        if "WR" in tags:
            target["wr_channel"] = serbia.wr_channel
        targets.append(target)
    return targets


def record_channel_for_tag(target, tag):
    # Both Serbian channels share one delivery key but have separate switches.
    if target.get("key") == "rs" and tag == "WR":
        return target.get("wr_channel")
    return target.get("channel")


def record_destination_ready(target, channel, dedupe_row, source, tag):
    if target.get("key") != "rs":
        return True
    guild = getattr(channel, "guild", None)
    if not target.get("guild_id") or getattr(guild, "id", None) != target["guild_id"]:
        print("[ERROR] Refusing Serbian record delivery outside the configured guild")
        return False
    data = dedupe_row.get("data")
    slots = data["record_slots"] if is_slot_storage(data) else {}
    required = WORLD_REQUIRED_SLOTS if tag == "WR" else SERBIA_REQUIRED_SLOTS
    for key in required:
        entries = slots.get(key)
        if not isinstance(entries, list) or not any(
            isinstance(entry, dict) and isinstance(entry.get("deliveries"), dict)
            and isinstance(entry["deliveries"].get("rs"), dict)
            for entry in entries
        ):
            print(f"[ERROR] Refusing Serbian record delivery without initial history for {key}")
            return False
    # A SQL change can land during a long fetch. Recheck only for a new RS
    # delivery, before reserving it or sending anything to Discord.
    config = db.load_second_table_idd(3).get("data")
    return tag in serbian_record_tags_by_source(config).get(source, ())

def normalize_record_source_states(data):
    configured = data.get("record_sources") if isinstance(data, dict) else None
    if not isinstance(configured, dict):
        configured = {}
    return {
        source: configured.get(source, default)
        if isinstance(configured.get(source, default), bool)
        else default
        for source, default in RECORD_SOURCE_DEFAULTS.items()
    }

def save_record_source_state(source, enabled):
    if source != "all" and source not in RECORD_SOURCE_DEFAULTS:
        raise ValueError(f"unknown record source: {source}")

    row = db.load_second_table_idd(3)
    data = row.get("data")
    if not isinstance(data, dict):
        raise ValueError("record configuration has invalid data")

    states = normalize_record_source_states(data)
    if source == "all":
        states = {
            source_name: bool(enabled)
            for source_name in RECORD_SOURCE_DEFAULTS
        }
    else:
        states[source] = bool(enabled)
    data["record_sources"] = states
    db.save_second_table_idd(row)
    return states, serbian_record_tags_by_source(data)

def can_control_record_sources(member):
    if getattr(member, "id", None) in RECORD_SOURCE_CONTROL_USER_IDS:
        return True
    member_role_ids = {
        getattr(role, "id", None)
        for role in getattr(member, "roles", [])
    }
    return bool(member_role_ids & RECORD_SOURCE_CONTROL_ROLE_IDS)

def load_live_record_dedupe_row():
    return db.load_second_table_idd(4)

def _normalize_dedupe(dedupe):
    if isinstance(dedupe, list):
        return {"si": dedupe}
    if isinstance(dedupe, dict):
        return dedupe
    return {}

def _merge_dedupe_into(target_dedupe, source_dedupe):
    for target_key, source_records in source_dedupe.items():
        if not isinstance(source_records, list):
            continue
        target_records = target_dedupe.setdefault(target_key, [])
        target_record_set = {str(item) for item in target_records}
        for record_id in source_records:
            record_id = str(record_id)
            if record_id not in target_record_set:
                target_records.append(record_id)
                target_record_set.add(record_id)

def _normalize_pending(pending):
    if not isinstance(pending, dict):
        return {}

    normalized = {}
    for target_key, source_records in pending.items():
        target_key = str(target_key)
        if isinstance(source_records, dict):
            normalized[target_key] = {
                str(record_id): dict(metadata) if isinstance(metadata, dict) else {}
                for record_id, metadata in source_records.items()
            }
        elif isinstance(source_records, list):
            normalized[target_key] = {
                str(record_id): {}
                for record_id in source_records
            }
    return normalized

def _merge_pending_into(target_pending, source_pending):
    for target_key, source_records in source_pending.items():
        if not isinstance(source_records, dict):
            continue
        target_records = target_pending.setdefault(target_key, {})
        if not isinstance(target_records, dict):
            target_records = {}
            target_pending[target_key] = target_records
        for record_id, metadata in source_records.items():
            record_id = str(record_id)
            if record_id not in target_records:
                target_records[record_id] = (
                    dict(metadata) if isinstance(metadata, dict) else {}
                )

def _remove_sent_from_pending(pending_map, dedupe_map):
    for target_key, pending_records in pending_map.items():
        if not isinstance(pending_records, dict):
            continue
        sent_keys = {
            str(record_id)
            for record_id in dedupe_map.get(target_key, [])
        }
        for record_id in list(pending_records):
            if str(record_id) in sent_keys:
                del pending_records[record_id]

def _remove_pending_keys(pending_map, pending_removals):
    if not isinstance(pending_removals, dict):
        return

    for target_key, record_ids in pending_removals.items():
        pending_records = pending_map.get(str(target_key))
        if not isinstance(pending_records, dict):
            continue
        for record_id in record_ids:
            pending_records.pop(str(record_id), None)

def save_live_record_dedupe_row(row, pending_removals=None):
    latest_row = load_live_record_dedupe_row()
    if not isinstance(latest_row.get("data"), dict):
        latest_row["data"] = {}

    local_data = row.get("data") if isinstance(row.get("data"), dict) else {}
    if is_slot_storage(local_data):
        latest_slots = ensure_record_slots(latest_row["data"])
        local_slots = ensure_record_slots(local_data)
        merge_record_slots(latest_slots, local_slots)
        merge_record_slots(local_slots, latest_slots)

        latest_pending = _normalize_pending(
            latest_row["data"].get("records_pending")
        )
        local_pending = _normalize_pending(local_data.get("records_pending"))
        _merge_pending_into(latest_pending, local_pending)
        _merge_pending_into(local_pending, latest_pending)
        _remove_pending_keys(latest_pending, pending_removals)
        _remove_pending_keys(local_pending, pending_removals)

        latest_row["data"]["records_pending"] = latest_pending
        local_data["records_pending"] = local_pending
        latest_row["data"].pop("records_dedupe", None)
        local_data.pop("records_dedupe", None)
        db.save_second_table_idd(latest_row)
        return

    latest_dedupe = _normalize_dedupe(latest_row["data"].get("records_dedupe"))
    latest_pending = _normalize_pending(latest_row["data"].get("records_pending"))
    local_dedupe = _normalize_dedupe(local_data.get("records_dedupe"))
    local_pending = _normalize_pending(local_data.get("records_pending"))

    _merge_dedupe_into(latest_dedupe, local_dedupe)
    _merge_dedupe_into(local_dedupe, latest_dedupe)
    _merge_pending_into(latest_pending, local_pending)
    _merge_pending_into(local_pending, latest_pending)
    _remove_pending_keys(latest_pending, pending_removals)
    _remove_pending_keys(local_pending, pending_removals)
    _remove_sent_from_pending(latest_pending, latest_dedupe)
    _remove_sent_from_pending(local_pending, local_dedupe)

    latest_row["data"]["records_dedupe"] = latest_dedupe
    latest_row["data"]["records_pending"] = latest_pending
    row.setdefault("data", {})["records_dedupe"] = local_dedupe
    row.setdefault("data", {})["records_pending"] = local_pending
    db.save_second_table_idd(latest_row)

def ensure_dedupe_map(row, target_keys):
    if not isinstance(row.get("data"), dict):
        row["data"] = {}

    if is_slot_storage(row["data"]):
        ensure_record_slots(row["data"])
        return {key: [] for key in target_keys}

    dedupe = row["data"].get("records_dedupe")

    # Backward-compatible fallback for the old single list layout.
    if isinstance(dedupe, list):
        row["data"]["records_dedupe"] = {"si": dedupe}
        dedupe = row["data"]["records_dedupe"]

    if not isinstance(dedupe, dict):
        dedupe = {}
        row["data"]["records_dedupe"] = dedupe

    for key in target_keys:
        existing = dedupe.get(key)
        if not isinstance(existing, list):
            dedupe[key] = []

    return dedupe

def ensure_pending_map(row, target_keys):
    if not isinstance(row.get("data"), dict):
        row["data"] = {}

    pending = _normalize_pending(row["data"].get("records_pending"))
    row["data"]["records_pending"] = pending

    for key in target_keys:
        existing = pending.get(key)
        if not isinstance(existing, dict):
            pending[key] = {}

    return pending

def competition_dedupe_key(competition):
    if not isinstance(competition, dict):
        return "unknown"

    wca_id = competition.get("wcaId")
    if isinstance(wca_id, str) and wca_id.strip():
        return canonical_text(wca_id)

    return canonical_text(competition.get("name"))

def record_canonical_key(record, tag=None, person_identity=None):
    tag = tag or display_tag(record)
    round_obj = record["result"]["round"]
    competition_event = round_obj["competitionEvent"]
    event_id = competition_event["event"]["id"]
    competition = competition_event["competition"]
    person = record["result"]["person"]
    person_id = person_identity or person.get("wcaId") or person.get("name") or "unknown"
    result = record["attemptResult"]
    competition_key = competition_dedupe_key(competition)
    return f"record:{tag}:{event_id}:{record['type']}:{person_id}:{result}:{competition_key}"

def record_canonical_keys(record, tag=None):
    keys = [record_canonical_key(record, tag=tag)]
    person_name = record.get("result", {}).get("person", {}).get("name")
    if person_name:
        name_key = record_canonical_key(
            record,
            tag=tag,
            person_identity=f"name-{canonical_text(person_name)}",
        )
        if name_key not in keys:
            keys.append(name_key)
    return keys

def record_dedupe_key(record):
    try:
        return record_canonical_key(record)
    except (AttributeError, KeyError, TypeError):
        return None

def equivalent_record_dedupe_keys(record):
    tag = display_tag(record)
    if tag == "NR":
        tags = ("NR", "ER", "WR")
    elif tag == "ER":
        tags = ("ER", "WR")
    else:
        tags = (tag,)

    try:
        return [
            key
            for tag in tags
            for key in record_canonical_keys(record, tag=tag)
        ]
    except (AttributeError, KeyError, TypeError):
        return []

def _record_card_key(record):
    result = record["result"]
    round_obj = result["round"]
    competition_event = round_obj["competitionEvent"]
    person = result["person"]
    return (
        display_tag(record),
        competition_event["event"]["id"],
        person.get("wcaId") or canonical_text(person.get("name")),
        competition_dedupe_key(competition_event["competition"]),
        str(round_obj.get("id")),
    )


def record_group_key(record):
    try:
        attempts = tuple(
            attempt.get("result")
            for attempt in record["result"].get("attempts", [])
            if isinstance(attempt, dict)
        )
        return (*_record_card_key(record), attempts)
    except (AttributeError, KeyError, TypeError):
        return None

def ordered_record_group(records):
    return sorted(
        records,
        key=lambda record: 0 if record.get("type") == "average" else 1,
    )

def grouped_record_batches(records):
    grouped = {}
    order = []

    for record in records:
        key = record_group_key(record)
        if key is None:
            order.append([record])
            continue
        if key not in grouped:
            grouped[key] = []
            order.append(key)
        grouped[key].append(record)

    batches = []
    for item in order:
        if isinstance(item, list):
            batches.append(item)
            continue

        records_with_key = grouped[item]
        singles = [
            record
            for record in records_with_key
            if record.get("type") == "single"
        ]
        averages = [
            record
            for record in records_with_key
            if record.get("type") == "average"
        ]
        if len(records_with_key) == 2 and len(singles) == 1 and len(averages) == 1:
            batches.append(ordered_record_group(records_with_key))
        else:
            batches.extend([record] for record in records_with_key)

    return batches

def record_group_confirmation_fingerprint(records):
    fingerprint = []
    try:
        for record in ordered_record_group(records):
            result = record["result"]
            person = result["person"]
            round_obj = result["round"]
            attempts = tuple(
                attempt.get("result")
                for attempt in result.get("attempts", [])
                if isinstance(attempt, dict)
            )
            fingerprint.append((
                record_canonical_key(record),
                _record_tag(record),
                record.get("type"),
                record.get("attemptResult"),
                str(round_obj.get("id")),
                str(person.get("country", {}).get("iso2", "")).upper(),
                attempts,
            ))
    except (AttributeError, KeyError, TypeError):
        return None
    return tuple(fingerprint)

def _live_check_key(record):
    return _record_card_key(record), _person_country_iso2(record), record["type"]


def _large_improvement(event, kind, level, baseline, value):
    national = level == "NR"
    if event == "333mbf":
        # WCA DDTTTTTMM stores 99 minus points, seconds, then missed cubes.
        gain = baseline // 10_000_000 - value // 10_000_000
        if gain:
            return gain >= (10 if national else 8)
        baseline = (baseline // 100) % 100_000
        value = (value // 100) % 100_000
        threshold = 30 if national else 20
    else:
        international_thresholds, national_thresholds = LIVE_RECORD_THRESHOLDS[event]
        single, average = national_thresholds if national else international_thresholds
        threshold = single if kind == "single" else average
    return baseline > 0 and (baseline - value) * 100 >= baseline * threshold


def reconcile_record_confirmations(records, previous, now, delay_seconds, *, fresh_round=None):
    """Keep only unchanged candidates and return groups old enough to post."""
    previous = previous if isinstance(previous, dict) else {}
    # Each result keeps its deadline across edits and pairing changes. The
    # shorter confirmation window still belongs to the exact group of results.
    watched = {
        key: check
        for state in previous.values() if isinstance(state, dict)
        for key, check in state.get("checks", {}).items()
    }
    current = {}
    confirmed = []

    for record_group in grouped_record_batches(records):
        fingerprint = record_group_confirmation_fingerprint(record_group)
        if fingerprint is None:
            continue
        state = previous.get(fingerprint)
        if not isinstance(state, dict):
            state = {
                "monotonic": now,
                "first_seen_at": utc_now_iso(),
                "check_at": now + delay_seconds,
            }
            state["checks"] = {
                key: watched.get(key, {"deadline": now + LIVE_RECORD_HOLD_SECONDS})
                for key in map(_live_check_key, record_group)
            }
        current[fingerprint] = state
        if fresh_round is not None:
            state["round_key"] = record_group[0].get("_integrated_round_key")
            if state["round_key"] != fresh_round:
                continue
        if now - state["monotonic"] >= delay_seconds:
            state.pop("check_at", None)
            confirmed_at = utc_now_iso()
            for record in record_group:
                record["_monitor"] = {
                    "first_seen_at": state["first_seen_at"],
                    "confirmed_at": confirmed_at,
                }
            confirmed.append(record_group)

    return confirmed, current

def ready_live_groups(groups, confirmations, baselines, now):
    """Drop stale tags and hold a pair together if either improvement is suspect."""
    ready = []
    for group in groups:
        state = confirmations[record_group_confirmation_fingerprint(group)]
        valid = []
        hold_until = 0
        for record in group:
            key = _live_check_key(record)
            card, country, kind = key
            level, event = card[:2]
            value = record["attemptResult"]
            if (
                level not in {"WR", "ER", "NR"} or kind not in RECORD_TYPES_BY_EVENT.get(event, ())
                or type(value) is not int or value <= 0
            ):
                continue
            check = state["checks"][key]
            baseline = baselines.get(slot_key(level, event, kind, country)) or check.get("reference")
            if baseline:
                # Missing data on a later refresh cannot clear a known bad tag or hold.
                check["reference"] = baseline
                if value > baseline:
                    continue
                if now < check["deadline"] and _large_improvement(event, kind, level, baseline, value):
                    hold_until = max(hold_until, check["deadline"])
            valid.append(record)
        if hold_until:
            # The other sources already refresh at least every five minutes.
            if "round_key" in state:
                state["hold_until"] = hold_until
                state["check_at"] = min(now + LIVE_RECORD_RECHECK_SECONDS, hold_until)
        elif valid:
            ready.append(valid)
    return ready


def next_confirmation_delay(confirmations, now):
    due = [state["check_at"] for state in confirmations.values() if "check_at" in state]
    return max(0, min(due) - now) if due else None

def already_sent_record(
    dedupe_map,
    pending_map,
    target_key,
    record,
    dedupe_row=None,
):
    record_key = record_dedupe_key(record)
    if record_key is None:
        print("[ERROR] record has no canonical dedupe key:", record)
        return True

    pending_records = pending_map.get(target_key, {})
    pending_keys = {
        str(item)
        for item in pending_records.keys()
    } if isinstance(pending_records, dict) else set()
    if any(
        str(key) in pending_keys
        for key in equivalent_record_dedupe_keys(record)
    ):
        return True

    data = dedupe_row.get("data") if isinstance(dedupe_row, dict) else None
    if is_slot_storage(data):
        return already_delivered(data["record_slots"], target_key, record)

    already_sent = dedupe_map.get(target_key, [])
    sent_keys = {str(item) for item in already_sent}
    return any(
        str(key) in sent_keys
        for key in equivalent_record_dedupe_keys(record)
    )

def mark_sent_record(dedupe_map, target_key, record):
    record_key = record_dedupe_key(record)
    if record_key is None:
        print("[ERROR] record has no canonical dedupe key:", record)
        return

    already_sent = dedupe_map.setdefault(target_key, [])
    for key in record_canonical_keys(record):
        if key not in already_sent:
            already_sent.append(key)

def mark_pending_record(pending_map, target_key, record, source):
    record_key = record_dedupe_key(record)
    if record_key is None:
        print("[ERROR] record has no canonical pending key:", record)
        return None

    pending_records = pending_map.setdefault(target_key, {})
    if not isinstance(pending_records, dict):
        pending_records = {}
        pending_map[target_key] = pending_records
    metadata = {
        "created_at": int(time.time()),
        "source": source,
    }
    for key in record_canonical_keys(record):
        if key not in pending_records:
            pending_records[key] = metadata
    return record_key

def clear_pending_record(pending_map, target_key, record):
    record_key = record_dedupe_key(record)
    if record_key is None:
        return []

    pending_records = pending_map.get(target_key)
    removed_keys = []
    if isinstance(pending_records, dict):
        for key in record_canonical_keys(record):
            if key in pending_records:
                del pending_records[key]
                removed_keys.append(key)
    return removed_keys

def reserve_pending_record(dedupe_row, pending_map, target_key, record, source):
    record_key = mark_pending_record(pending_map, target_key, record, source)
    if record_key is None:
        return False
    save_live_record_dedupe_row(dedupe_row)
    return True

def reserve_pending_records(dedupe_row, pending_map, target_key, records, source):
    for record in records:
        if record_dedupe_key(record) is None:
            print("[ERROR] record has no canonical pending key:", record)
            return False

    for record in records:
        record_key = mark_pending_record(pending_map, target_key, record, source)
        if record_key is None:
            return False
    save_live_record_dedupe_row(dedupe_row)
    return True

def mark_sent_and_clear_pending(
    dedupe_row,
    dedupe_map,
    pending_map,
    target_key,
    record,
    source=None,
    sent_at=None,
    message_id=None,
):
    data = dedupe_row.get("data") if isinstance(dedupe_row, dict) else None
    if is_slot_storage(data):
        record_delivery(
            ensure_record_slots(data),
            target_key,
            record,
            source,
            sent_at=sent_at,
            message_id=message_id,
        )
    else:
        mark_sent_record(dedupe_map, target_key, record)
    record_keys = clear_pending_record(pending_map, target_key, record)
    pending_removals = {target_key: record_keys} if record_keys else None
    save_live_record_dedupe_row(dedupe_row, pending_removals=pending_removals)

def mark_sent_records_and_clear_pending(
    dedupe_row,
    dedupe_map,
    pending_map,
    target_key,
    records,
    source=None,
    sent_at=None,
    message_id=None,
):
    pending_removal_keys = []
    data = dedupe_row.get("data") if isinstance(dedupe_row, dict) else None
    slots = ensure_record_slots(data) if is_slot_storage(data) else None
    for record in records:
        if slots is not None:
            record_delivery(
                slots,
                target_key,
                record,
                source,
                sent_at=sent_at,
                message_id=message_id,
            )
        else:
            mark_sent_record(dedupe_map, target_key, record)
        pending_removal_keys.extend(
            clear_pending_record(pending_map, target_key, record)
        )
    pending_removals = (
        {target_key: pending_removal_keys}
        if pending_removal_keys
        else None
    )
    save_live_record_dedupe_row(dedupe_row, pending_removals=pending_removals)

def clear_pending_after_failed_send(dedupe_row, pending_map, target_key, record):
    record_keys = clear_pending_record(pending_map, target_key, record)
    pending_removals = {target_key: record_keys} if record_keys else None
    save_live_record_dedupe_row(dedupe_row, pending_removals=pending_removals)

def clear_pending_records_after_failed_send(dedupe_row, pending_map, target_key, records):
    pending_removal_keys = []
    for record in records:
        pending_removal_keys.extend(
            clear_pending_record(pending_map, target_key, record)
        )
    pending_removals = (
        {target_key: pending_removal_keys}
        if pending_removal_keys
        else None
    )
    save_live_record_dedupe_row(dedupe_row, pending_removals=pending_removals)

def record_competition_url(record, source):
    try:
        result = record["result"]
        round_obj = result["round"]
        competition_event = round_obj["competitionEvent"]
        competition = competition_event["competition"]
        event_id = competition_event["event"]["id"]
    except (AttributeError, KeyError, TypeError):
        return None

    if source == "wca_live":
        competition_id = competition.get("id")
        round_id = round_obj.get("id")
        if competition_id is not None and round_id is not None:
            return (
                "https://live.worldcubeassociation.org/competitions/"
                f"{quote(str(competition_id), safe='')}/rounds/"
                f"{quote(str(round_id), safe='')}"
            )

    if source == "cubing_china":
        alias = competition.get("cubingChinaAlias")
        round_number = round_obj.get("number")
        if alias and round_number is not None:
            query = urlencode({
                "eventId": event_id,
                "roundNumber": round_number,
            })
            return (
                f"https://cubing.com/competition/{quote(str(alias), safe='')}"
                f"/live?{query}"
            )

    if source == "wca_integrated":
        competition_id = competition.get("wcaId") or competition.get("id")
        round_id = round_obj.get("id")
        if competition_id and round_id:
            return (
                "https://www.worldcubeassociation.org/competitions/"
                f"{quote(str(competition_id), safe='')}/live/rounds/"
                f"{quote(str(round_id), safe='')}"
            )

    if source == "wca_official":
        tag = display_tag(record)
        if tag == "WR":
            return records_page_url("World")
        if tag == "ER":
            return records_page_url("_Europe")
        if tag == "NR":
            country = result.get("person", {}).get("country", {})
            region = country.get("iso2") or country.get("name")
            if region:
                return records_page_url(region)

    return None

def country_iso2_from_wca_id(country_id):
    if not isinstance(country_id, str):
        return ""

    for country in getattr(wca_function, "c_data", []):
        if not isinstance(country, dict):
            continue
        if country.get("id") == country_id or country.get("name") == country_id:
            iso2 = country.get("iso2")
            if isinstance(iso2, str):
                return iso2

    for iso2, name in getattr(wca_function, "COUNTRIES_DICT", {}).items():
        if name == country_id:
            return iso2

    if country_id.upper() == "USA":
        return "US"
    return ""

def country_name_from_iso2(country_iso2):
    if not isinstance(country_iso2, str):
        return ""

    country_iso2 = country_iso2.upper()
    for country in getattr(wca_function, "c_data", []):
        if not isinstance(country, dict):
            continue
        if str(country.get("iso2", "")).upper() == country_iso2:
            name = country.get("name")
            if isinstance(name, str):
                return name

    for iso2, name in getattr(wca_function, "COUNTRIES_DICT", {}).items():
        if str(iso2).upper() == country_iso2 and isinstance(name, str):
            return name

    return ""

def official_record_regions_for_target(target):
    regions = []
    seen = set()

    def add(region_name, tag):
        key = (region_name, tag)
        if region_name and key not in seen:
            regions.append(key)
            seen.add(key)

    if bool(target.get("include_wr")):
        add("World", "WR")
    if bool(target.get("include_er")):
        add("_Europe", "ER")

    for country_iso2 in target.get("countries", []):
        country_name = country_name_from_iso2(country_iso2)
        if country_name:
            add(country_name, "NR")

    return regions


def integrated_live_target_countries(targets):
    return {
        country.strip().upper()
        for target in targets
        for country in target.get("countries", [])
        if isinstance(country, str) and country.strip()
    }

def official_record_row_to_record(row, tag):
    event_id = row.get("event_id")
    record_type = row.get("type")
    value = row.get("value")
    person_id = row.get("person_id")
    person_name = row.get("person_name")
    competition_id = row.get("competition_id")
    competition_name = row.get("competition_name")
    country_id = row.get("country_id")

    if not event_id or record_type not in {"single", "average"} or value is None:
        return None
    if not person_id or not competition_id:
        return None

    country_iso2 = country_iso2_from_wca_id(country_id)
    attempts = [
        {"result": attempt}
        for attempt in row.get("attempts", [])
        if isinstance(attempt, int)
    ]

    record = {
        "type": record_type,
        "tag": tag,
        "attemptResult": value,
        "result": {
            "attempts": attempts,
            "person": {
                "name": person_name or person_id,
                "wcaId": person_id,
                "country": {
                    "iso2": country_iso2,
                    "name": country_id or "",
                },
            },
            "round": {
                "id": row.get("round_id"),
                "competitionEvent": {
                    "event": {
                        "id": event_id,
                        "name": event_display_name(event_id),
                    },
                    "competition": {
                        "id": competition_id,
                        "wcaId": competition_id,
                        "name": competition_name or competition_id,
                    },
                },
            },
        },
    }
    record["id"] = record_canonical_key(record)
    return record

def fetch_official_records(region_name, tag):
    records = []
    for row in fetch_official_record_rows(region_name):
        record = official_record_row_to_record(row, tag)
        if record is None or not record["result"]["person"]["country"]["iso2"]:
            raise ValueError(f"WCA returned a record with unresolved identity for {region_name}")
        records.append(record)
    return records

def record_result_label(record, event_id):
    shown_type = display_record_type(record["type"], event_id)
    if event_id == "333mbf":
        return "RESULT"
    if shown_type == "mean":
        return "MEAN"
    if record["type"] == "average":
        return "AVERAGE"
    return "SINGLE"

def record_group_title(show_tag, records, event_id):
    shown_types = [
        display_record_type(record["type"], event_id)
        for record in ordered_record_group(records)
    ]
    if len(shown_types) == 2:
        return f"{show_tag} {shown_types[0]} & {shown_types[1]}"
    return f"{show_tag} {shown_types[0]}"

def build_record_group_embed(records, source=None):
    records = ordered_record_group(records)
    record = records[0]
    show_tag = display_tag(record)
    person = record["result"]["person"]
    round_obj = record["result"]["round"]
    event_id = round_obj["competitionEvent"]["event"]["id"]
    titl = record_group_title(show_tag, records, event_id)

    if show_tag == "NR":
        q = discord.Embed(title=titl, color=discord.Colour.green())
    elif show_tag == "ER":
        q = discord.Embed(title=titl, color=discord.Colour.yellow())
    else:
        q = discord.Embed(title=titl, color=discord.Colour.red())

    person_wca_id = person.get("wcaId")
    person_value = (
        f'[{person_wca_id}]'
        f'(https://www.worldcubeassociation.org/persons/{person_wca_id})'
        if person_wca_id
        else "WCA ID pending"
    )
    q.add_field(
        name=f':flag_{person["country"]["iso2"].lower()}: {person["name"]}',
        value=person_value,
    )

    q.add_field(
        name=f'{round_obj["competitionEvent"]["event"]["name"]}',
        value=f'{round_obj["competitionEvent"]["competition"]["name"]}',
        inline=False,
    )

    average_record = next(
        (record for record in records if record.get("type") == "average"),
        None,
    )
    solves_record = average_record or record
    times = [
        el["result"]
        for el in solves_record["result"]["attempts"]
    ]
    solves_value = format_record_solves(
        event_id,
        solves_record["type"],
        times,
        format_record_result(
            event_id,
            solves_record["type"],
            solves_record["attemptResult"],
        ),
    )
    event_name = round_obj["competitionEvent"]["event"]["name"]
    comp_name = round_obj["competitionEvent"]["competition"]["name"]
    competition_url = record_competition_url(record, source)
    shown_competition = (
        f"[{comp_name}]({competition_url})"
        if competition_url
        else comp_name
    )
    result_lines = f"{shown_competition}\n\n"
    result_lines += "\n".join(
        f"**{record_result_label(record, event_id)}:** "
        f"`{format_record_result(event_id, record['type'], record['attemptResult'])}`"
        for record in records
    )
    if solves_value:
        result_lines += f"\n\nSOLVES: {solves_value}"

    q.set_field_at(
        1,
        name=event_name,
        value=result_lines,
        inline=False,
    )

    if show_tag == "NR":
        q.set_thumbnail(url="https://raw.githubusercontent.com/JackMaddigan/images/main/nr.png")
    elif show_tag == "ER":
        q.set_thumbnail(url="https://raw.githubusercontent.com/JackMaddigan/images/main/cr.png")
    elif show_tag == "WR":
        q.set_thumbnail(url="https://raw.githubusercontent.com/JackMaddigan/images/main/wr.png")
    else:
        print("[ERROR] not nr,er or wr?")

    return q

def build_record_embed(record, source=None):
    return build_record_group_embed([record], source=source)

class liveRecordsCog(commands.Cog, name="live records monitor"):
    def __init__(self, bot: commands.bot):
        self.bot = bot
        self.records_check_lock = asyncio.Lock()
        self.record_source_states = dict(RECORD_SOURCE_DEFAULTS)
        self.serbian_tags_by_source = {}
        self.cubing_china_session = None
        self.cubing_china_competitions = {}
        self.cubing_china_workers = {}
        self.cubing_china_etags = {}
        self.cubing_china_snapshot_cache = {}
        self.cubing_china_snapshot_locks = {}
        self.cubing_china_confirmations = {}
        self.cubing_china_round_revisions = {}
        self.cubing_china_viewer_id = secrets.token_hex(16)
        self.integrated_live_session = None
        self.integrated_live_competitions = {}
        self.integrated_live_workers = {}
        self.integrated_live_rounds = {}
        self.integrated_live_round_change_events = {}
        self.integrated_live_etags = {}
        self.integrated_live_snapshot_cache = {}
        self.integrated_live_snapshot_locks = {}
        self.integrated_live_achievements = {}
        self.integrated_live_confirmations = {}
        self.integrated_live_confirmation_task = None
        self.integrated_live_confirmation_deadline = None
        self.integrated_live_state_lock = asyncio.Lock()
        self.integrated_live_baseline_lock = asyncio.Lock()
        self.integrated_live_request_lock = asyncio.Lock()
        self.integrated_live_next_request_at = 0.0
        self.integrated_live_reconcile_locks = {}
        self.integrated_live_last_full_reconciles = {}
        self.integrated_live_official_baselines = {}
        self.integrated_live_slot_baselines = {}
        self.integrated_live_published = set()
        self.integrated_live_slots_checked_at = None
        self.integrated_live_tracked_countries = set()
        self.integrated_live_baselines_loaded_at = None
        self.integrated_live_baseline_epoch = 0
        self.integrated_live_baseline_failed = False
        self.integrated_live_contract_error_times = []
        self.integrated_live_pause_reason = None
        self.wca_live_confirmations = {}
        self.wca_live_confirmation_task = None
        self.wca_live_check.start()
        self.wca_official_records_check.start()
        self.integrated_live_discovery.start()
        if CUBING_CHINA_ENABLED:
            self.cubing_china_discovery.start()

    def cog_unload(self):
        self.wca_live_check.cancel()
        self.wca_official_records_check.cancel()
        self.integrated_live_discovery.cancel()
        if CUBING_CHINA_ENABLED:
            self.cubing_china_discovery.cancel()
        if self.wca_live_confirmation_task is not None:
            self.wca_live_confirmation_task.cancel()
        if self.integrated_live_confirmation_task is not None:
            self.integrated_live_confirmation_task.cancel()
        self.bot.loop.create_task(self._shutdown_cubing_china())
        self.bot.loop.create_task(self._shutdown_integrated_live())

    async def _shutdown_cubing_china(self):
        workers = list(self.cubing_china_workers.values())
        self.cubing_china_workers.clear()
        for worker in workers:
            worker.cancel()
        if workers:
            await asyncio.gather(*workers, return_exceptions=True)
        if self.cubing_china_session is not None:
            await self.cubing_china_session.close()
            self.cubing_china_session = None
        self.cubing_china_snapshot_cache.clear()
        self.cubing_china_snapshot_locks.clear()
        self.cubing_china_confirmations.clear()

    async def _ensure_cubing_china_session(self):
        if self.cubing_china_session is None or self.cubing_china_session.closed:
            self.cubing_china_session = aiohttp.ClientSession(headers={
                "User-Agent": (
                    "CubedBot/1.3 record-monitor "
                    "(+https://github.com/Mankifg/CubedBot)"
                ),
                "Accept": "application/json",
            })
        return self.cubing_china_session

    async def _ensure_integrated_live_session(self):
        if self.integrated_live_session is None or self.integrated_live_session.closed:
            self.integrated_live_session = aiohttp.ClientSession(headers={
                "User-Agent": (
                    "CubedBot/1.5.1 record-monitor "
                    "(+https://github.com/Mankifg/CubedBot)"
                ),
                "Accept": "application/json",
            })
        return self.integrated_live_session

    async def _integrated_live_get_json(
        self,
        url,
        *,
        params=None,
        headers=None,
        allow_not_modified=False,
    ):
        """Read one public WCA API resource without exceeding its 60/min limit."""
        session = await self._ensure_integrated_live_session()
        async with self.integrated_live_request_lock:
            for attempt in range(INTEGRATED_LIVE_REQUEST_ATTEMPTS):
                delay = self.integrated_live_next_request_at - time.monotonic()
                if delay > 0:
                    await asyncio.sleep(delay)
                self.integrated_live_next_request_at = (
                    time.monotonic()
                    + INTEGRATED_LIVE_REQUEST_MIN_INTERVAL_SECONDS
                )

                retry_delay = None
                async with session.get(
                    url,
                    params=params,
                    headers=headers,
                    timeout=aiohttp.ClientTimeout(total=30),
                ) as response:
                    if response.status == 429 and (
                        attempt + 1 < INTEGRATED_LIVE_REQUEST_ATTEMPTS
                    ):
                        retry_delay = integrated_live_retry_after_seconds(
                            response.headers
                        )
                    elif response.status == 304 and allow_not_modified:
                        return 304, None, response.headers.get("ETag")
                    else:
                        response.raise_for_status()
                        payload = await response.json(content_type=None)
                        return (
                            response.status,
                            payload,
                            response.headers.get("ETag"),
                        )
                if retry_delay is not None:
                    await asyncio.sleep(retry_delay)

        raise RuntimeError("Integrated WCA Live request retry loop exhausted")

    async def _shutdown_integrated_live(self):
        self.integrated_live_baselines_loaded_at = None
        self.integrated_live_baseline_epoch += 1
        workers = list(self.integrated_live_workers.values())
        self.integrated_live_workers.clear()
        for worker in workers:
            worker.cancel()
        if workers:
            await asyncio.gather(*workers, return_exceptions=True)
        confirmation_task = self.integrated_live_confirmation_task
        self.integrated_live_confirmation_task = None
        self.integrated_live_confirmation_deadline = None
        if confirmation_task is not None and confirmation_task is not asyncio.current_task():
            confirmation_task.cancel()
            await asyncio.gather(confirmation_task, return_exceptions=True)
        if self.integrated_live_session is not None:
            await self.integrated_live_session.close()
            self.integrated_live_session = None
        self.integrated_live_competitions.clear()
        self.integrated_live_rounds.clear()
        self.integrated_live_round_change_events.clear()
        self.integrated_live_etags.clear()
        self.integrated_live_snapshot_cache.clear()
        self.integrated_live_snapshot_locks.clear()
        self.integrated_live_reconcile_locks.clear()
        self.integrated_live_last_full_reconciles.clear()
        self.integrated_live_achievements.clear()
        self.integrated_live_confirmations.clear()

    def _refresh_record_source_states(self):
        data = db.load_second_table_idd(3).get("data")
        self.record_source_states = normalize_record_source_states(data)
        self.serbian_tags_by_source = serbian_record_tags_by_source(data)
        return self.record_source_states

    def _record_source_enabled(self, source):
        # The two destinations share one worker, but never share permission to send.
        if source == "cubing_china" and not CUBING_CHINA_ENABLED:
            return False
        if source == "wca_integrated" and getattr(
            self,
            "integrated_live_pause_reason",
            None,
        ):
            return False
        return self.record_source_states.get(
            source, RECORD_SOURCE_DEFAULTS.get(source, False)
        ) or source in getattr(self, "serbian_tags_by_source", {})

    def _record_source_status_text(self):
        lines = []
        for source, label in RECORD_SOURCE_LABELS.items():
            configured = bool(self.record_source_states.get(
                source,
                RECORD_SOURCE_DEFAULTS.get(source, True),
            ))
            effective = configured and self._record_source_enabled(source)
            state = "On" if effective else "Off"
            if source == "cubing_china" and configured and not effective:
                state += " (environment override)"
            if source == "wca_integrated" and configured and not effective:
                state = "On (auto-paused; toggle Off/On to retry)"
            lines.append(f"**{label}:** {state}")
        return "\n".join(lines)

    async def _run_enabled_record_source_once(self, source):
        try:
            if source == "cubing_china":
                if self._record_source_enabled(source):
                    await self._cubing_china_discovery(refresh_states=False)
                return

            if source == "wca_integrated":
                if self._record_source_enabled(source):
                    await self._integrated_live_discovery(refresh_states=False)
                return

            async with self.records_check_lock:
                if not self._record_source_enabled(source):
                    return
                if source == "wca_live":
                    await self._wca_live_check()
                elif source == "wca_official":
                    await self._wca_official_records_check()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            print(f"[ERROR] immediate {source} record check failed: {exc}")
            traceback.print_exc()

    def _stop_wca_live_confirmation(self):
        task = self.wca_live_confirmation_task
        self.wca_live_confirmation_task = None
        self.wca_live_confirmations.clear()
        if task is not None:
            task.cancel()

    def _schedule_wca_live_confirmation(self):
        if not self._record_source_enabled("wca_live"):
            return
        task = self.wca_live_confirmation_task
        if task is not None and not task.done():
            return
        delay = next_confirmation_delay(
            self.wca_live_confirmations,
            time.monotonic(),
        )
        if delay is None:
            return
        self.wca_live_confirmation_task = self.bot.loop.create_task(
            self._confirm_wca_live_after(delay)
        )

    async def _confirm_wca_live_after(self, delay):
        current_task = asyncio.current_task()
        try:
            await asyncio.sleep(delay)
            if self.wca_live_confirmation_task is current_task:
                self.wca_live_confirmation_task = None
            async with self.records_check_lock:
                self._refresh_record_source_states()
                if self._record_source_enabled("wca_live"):
                    await self._wca_live_check()
                else:
                    self.wca_live_confirmations.clear()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            print(f"[ERROR] WCA Live confirmation check failed: {exc}")
            traceback.print_exc()
        finally:
            if self.wca_live_confirmation_task is current_task:
                self.wca_live_confirmation_task = None

    def _reset_integrated_live_pause(self):
        self.integrated_live_pause_reason = None
        self.integrated_live_contract_error_times = []

    def _note_integrated_live_contract_error(self, exc):
        now = time.monotonic()
        recent = [
            seen_at
            for seen_at in self.integrated_live_contract_error_times
            if now - seen_at <= INTEGRATED_LIVE_CONTRACT_ERROR_WINDOW_SECONDS
        ]
        recent.append(now)
        self.integrated_live_contract_error_times = recent
        failure_count = len(recent)
        if failure_count < INTEGRATED_LIVE_CONTRACT_ERROR_LIMIT:
            print(
                "[WARN] Integrated WCA Live API contract mismatch "
                f"{failure_count}/{INTEGRATED_LIVE_CONTRACT_ERROR_LIMIT}: {exc}"
            )
            return
        if self.integrated_live_pause_reason is not None:
            return

        self.integrated_live_pause_reason = str(exc)
        self.integrated_live_confirmations.clear()
        confirmation_task = self.integrated_live_confirmation_task
        self.integrated_live_confirmation_task = None
        self.integrated_live_confirmation_deadline = None
        if confirmation_task is not None:
            confirmation_task.cancel()
        print(
            "[ERROR] Integrated WCA Live auto-paused after repeated API "
            f"contract mismatches: {exc}"
        )
        self.bot.loop.create_task(self._shutdown_integrated_live())

    def _fetch_integrated_live_official_baselines(self, targets):
        if not wca_function.load_countries():
            raise ValueError("WCA country list unavailable")

        regions = [("World", "WR", None), ("_Europe", "ER", None)]
        for country_iso2 in sorted(integrated_live_target_countries(targets)):
            country_name = country_name_from_iso2(country_iso2)
            if not country_name:
                if country_iso2 == "RS":
                    print("[WARN] Skipping Integrated Serbian NRs: unresolved country")
                    continue
                raise ValueError(f"unresolved record country {country_iso2}")
            regions.append((country_name, "NR", country_iso2))

        baselines = {}
        for region_name, tag, country_iso2 in regions:
            try:
                regional = baselines_from_tagged_records(
                    fetch_official_records(region_name, tag)
                )
                if country_iso2 == "RS" and not SERBIA_REQUIRED_SLOTS.issubset(regional):
                    raise ValueError("incomplete Serbian records")
            except (requests.RequestException, ValueError) as exc:
                if country_iso2 != "RS":
                    raise
                print(f"[WARN] Skipping Integrated Serbian NRs: {exc}")
                continue
            if not regional:
                raise ValueError(f"missing Integrated WCA Live baselines for {region_name}")
            if country_iso2 is None or country_iso2 in {"SI", "HR"}:
                required = {
                    slot_key(tag, event, kind, country_iso2)
                    for event, kinds in RECORD_TYPES_BY_EVENT.items()
                    if event != "fto"  # Await actual WCA records for this new event.
                    for kind in kinds
                }
                if required.difference(regional):
                    raise ValueError(f"incomplete Integrated WCA Live baselines for {region_name}")
            baselines.update(regional)
        return baselines

    def _integrated_classification_baselines(self):
        official = self.integrated_live_official_baselines
        # A saved RS delivery cannot stand in for a missing official threshold.
        slots = {
            key: value for key, value in self.integrated_live_slot_baselines.items()
            if not key.startswith("NR:RS:") or key in official
        }
        return merge_baselines(official, slots)

    def _integrated_live_baselines_ready(self, now=None):
        loaded_at = self.integrated_live_baselines_loaded_at
        if loaded_at is None or not self.integrated_live_official_baselines:
            return False
        if now is None:
            now = time.monotonic()
        return now - loaded_at < INTEGRATED_LIVE_BASELINE_MAX_AGE_SECONDS

    def _invalidate_integrated_live_baselines(self):
        self.integrated_live_baselines_loaded_at = None
        self.integrated_live_baseline_epoch += 1
        self._reset_integrated_live_confirmations()

    async def _ensure_integrated_live_baselines(self, targets, force=False):
        async with self.integrated_live_baseline_lock:
            countries = integrated_live_target_countries(targets)
            if countries != self.integrated_live_tracked_countries:
                self.integrated_live_tracked_countries = countries
                self.integrated_live_official_baselines = {}
                self._invalidate_integrated_live_baselines()

            now = time.monotonic()
            loaded_at = self.integrated_live_baselines_loaded_at
            if (
                not force
                and loaded_at is not None
                and now - loaded_at < INTEGRATED_LIVE_BASELINE_SECONDS
            ):
                return True
            refresh_epoch = self.integrated_live_baseline_epoch
            try:
                baselines = await asyncio.to_thread(
                    self._fetch_integrated_live_official_baselines,
                    targets,
                )
                if (
                    not baselines
                    or any(
                        not key.startswith("NR:RS:")
                        for key in self.integrated_live_official_baselines.keys() - baselines.keys()
                    )
                ):
                    raise ValueError("official WCA records omitted known baselines")
            except Exception as exc:
                self._invalidate_integrated_live_baselines()
                if not self.integrated_live_baseline_failed:
                    print(f"[WARN] Integrated WCA Live posting suspended: baseline refresh failed: {exc}")
                self.integrated_live_baseline_failed = True
                return False

            if refresh_epoch != self.integrated_live_baseline_epoch:
                return False
            now = time.monotonic()
            resuming = not self._integrated_live_baselines_ready(now)
            if resuming:
                self._invalidate_integrated_live_baselines()
                self.integrated_live_last_full_reconciles.clear()
            elif baselines != self.integrated_live_official_baselines:
                self.integrated_live_baseline_epoch += 1
            self.integrated_live_official_baselines = baselines
            self.integrated_live_baselines_loaded_at = now
            if resuming:
                print(f"[INFO] Integrated WCA Live official baselines ready: {len(baselines)}")
            self.integrated_live_baseline_failed = False
            return True

    @tasks.loop(seconds=INTEGRATED_LIVE_DISCOVERY_SECONDS)
    async def integrated_live_discovery(self):
        try:
            await self._integrated_live_discovery()
        except asyncio.CancelledError:
            raise
        except IntegratedLiveContractError as exc:
            self._note_integrated_live_contract_error(exc)
        except Exception as exc:
            print(f"[WARN] Integrated WCA Live discovery failed: {str(exc) or type(exc).__name__}")

    async def _integrated_live_discovery(self, refresh_states=True):
        if refresh_states:
            self._refresh_record_source_states()
        if not self._record_source_enabled("wca_integrated"):
            await self._sync_integrated_live_workers([])
            return

        targets = load_live_record_targets("wca_integrated")
        if not targets:
            await self._sync_integrated_live_workers([])
            return
        await self._ensure_integrated_live_baselines(targets)
        if not self._record_source_enabled("wca_integrated"):
            return

        today = datetime.now(ZoneInfo("UTC")).date()
        payload = await self._fetch_integrated_live_competitions(today)
        active = active_internal_competitions(
            payload,
            today,
            grace_days=INTEGRATED_LIVE_GRACE_DAYS,
        )
        await self._refresh_integrated_live_slots(payload)
        # A conflicting live snapshot can survive publication during the
        # two-day grace period. It must not restore a retired limit.
        await self._sync_integrated_live_workers([
            comp for comp in active if comp["id"] not in self.integrated_live_published
        ])

    async def _refresh_integrated_live_slots(self, competitions):
        """Retire provisional limits after WCA publishes corrected results."""
        loaded_at = self.integrated_live_baselines_loaded_at
        if loaded_at is None or loaded_at == self.integrated_live_slots_checked_at:
            return
        row = await asyncio.to_thread(load_live_record_dedupe_row)
        data = row.get("data")
        if not is_slot_storage(data):
            return
        slots = data["record_slots"]
        official = self.integrated_live_official_baselines
        # The discovery response already covers most live deliveries. Look up
        # older competitions only if a saved result still beats the official one.
        known = {
            comp["id"]: comp for comp in competitions
            if isinstance(comp.get("id"), str)
        }
        check_ids = {
            comp_id for key, value, comp_id in live_slot_entries(slots)
            if comp_id and value < official.get(key, 0)
        } - self.integrated_live_published
        published = set()
        # Allow one full refresh interval for WCA's record pages to catch up.
        cutoff = datetime.now(ZoneInfo("UTC")) - timedelta(
            seconds=INTEGRATED_LIVE_BASELINE_SECONDS
        )
        for comp_id in sorted(check_ids):
            metadata = known.get(comp_id)
            try:
                if metadata is None:
                    _, metadata, _ = await self._integrated_live_get_json(
                        f"{INTEGRATED_LIVE_API_BASE}/v0/competitions/{quote(comp_id, safe='')}"
                    )
                if not isinstance(metadata, dict) or metadata.get("id") != comp_id:
                    raise ValueError("unexpected competition identity")
                posted_at = metadata.get("results_posted_at")
                if isinstance(posted_at, str) and datetime.fromisoformat(posted_at) <= cutoff:
                    published.add(comp_id)
            except (aiohttp.ClientError, asyncio.TimeoutError, ValueError, TypeError) as exc:
                print(
                    f"[WARN] Integrated WCA Live publication check failed for "
                    f"{comp_id}: {str(exc) or type(exc).__name__}"
                )

        if self.integrated_live_baselines_loaded_at != loaded_at:
            return
        self.integrated_live_published.update(published)
        self.integrated_live_slots_checked_at = loaded_at
        self.integrated_live_slot_baselines = current_slot_baselines(
            slots, self.integrated_live_published
        )

    async def _fetch_integrated_live_competitions(self, today):
        competitions = []
        url = f"{INTEGRATED_LIVE_API_BASE}/v0/competitions"
        for page in range(1, INTEGRATED_LIVE_DISCOVERY_MAX_PAGES + 1):
            params = {
                "start": (today - timedelta(days=7)).isoformat(),
                "end": (today + timedelta(days=1)).isoformat(),
                "page": page,
                "per_page": INTEGRATED_LIVE_DISCOVERY_PAGE_SIZE,
            }
            for attempt in range(2):
                try:
                    _, payload, _ = await self._integrated_live_get_json(url, params=params)
                    break
                except asyncio.TimeoutError as exc:
                    if attempt:
                        raise TimeoutError(f"competition list page {page} timed out twice") from exc
                    # Release the shared request queue for live round updates.
                    await asyncio.sleep(5)
            if not isinstance(payload, list):
                raise IntegratedLiveContractError(
                    "competition discovery page must be a list"
                )
            competitions.extend(payload)
            if len(payload) < INTEGRATED_LIVE_DISCOVERY_PAGE_SIZE:
                return competitions

        raise IntegratedLiveContractError(
            "competition discovery exceeded the pagination safety limit"
        )

    async def _sync_integrated_live_workers(self, competitions):
        if not self._record_source_enabled("wca_integrated"):
            competitions = []
        active_by_id = {
            str(competition["id"]): competition
            for competition in competitions
        }
        previous_ids = set(self.integrated_live_competitions)
        active_ids = set(active_by_id)
        self.integrated_live_competitions = active_by_id

        stopped = []
        for competition_id in previous_ids - active_ids:
            worker = self.integrated_live_workers.pop(competition_id, None)
            if worker is not None:
                worker.cancel()
                stopped.append(worker)
            self._clear_integrated_live_competition(competition_id)
        if stopped:
            await asyncio.gather(*stopped, return_exceptions=True)

        for competition_id in active_ids:
            worker = self.integrated_live_workers.get(competition_id)
            if worker is None or worker.done():
                self.integrated_live_workers[competition_id] = (
                    self.bot.loop.create_task(
                        self._integrated_live_competition_worker(competition_id)
                    )
                )
        if previous_ids != active_ids:
            print(
                "[INFO] Integrated WCA Live record monitor active competitions: "
                f"{len(active_ids)}"
            )

    def _clear_integrated_live_competition(self, competition_id):
        self.integrated_live_rounds.pop(competition_id, None)
        self.integrated_live_reconcile_locks.pop(competition_id, None)
        self.integrated_live_last_full_reconciles.pop(competition_id, None)
        change_event = self.integrated_live_round_change_events.pop(
            competition_id,
            None,
        )
        if change_event is not None:
            change_event.set()
        for round_key in list(self.integrated_live_achievements):
            if round_key[0] != competition_id:
                continue
            self.integrated_live_achievements.pop(round_key, None)
            self.integrated_live_etags.pop(round_key, None)
            self.integrated_live_snapshot_cache.pop(round_key, None)
            self.integrated_live_snapshot_locks.pop(round_key, None)
        self._discard_removed_round_confirmations()

    def _discard_removed_round_confirmations(self):
        # A competition leaving discovery must not restart other record timers.
        self.integrated_live_confirmations = {
            key: state for key, state in self.integrated_live_confirmations.items()
            if state.get("round_key") in self.integrated_live_achievements
        }

    def _reset_integrated_live_confirmations(self):
        self.integrated_live_confirmations.clear()
        confirmation_task = self.integrated_live_confirmation_task
        self.integrated_live_confirmation_task = None
        self.integrated_live_confirmation_deadline = None
        if confirmation_task is not None:
            confirmation_task.cancel()

    async def _integrated_live_competition_worker(self, competition_id):
        snapshot_task = self.bot.loop.create_task(
            self._integrated_live_snapshot_loop(competition_id)
        )
        backoff_failures = 0
        warning_failures = 0
        try:
            while (
                competition_id in self.integrated_live_competitions
                and self._record_source_enabled("wca_integrated")
            ):
                connected_at = time.monotonic()
                try:
                    await self._refresh_integrated_live_rounds(competition_id)
                    round_ids = tuple(
                        self.integrated_live_rounds.get(competition_id, {})
                    )
                    if not round_ids:
                        await asyncio.sleep(30)
                        continue
                    change_event = self.integrated_live_round_change_events.setdefault(
                        competition_id,
                        asyncio.Event(),
                    )
                    change_event.clear()
                    stream_task = self.bot.loop.create_task(
                        self._consume_integrated_live_stream(
                            competition_id,
                            round_ids,
                        )
                    )
                    change_task = self.bot.loop.create_task(change_event.wait())
                    try:
                        await self._reconcile_integrated_live_competition(
                            competition_id
                        )
                        done, _pending = await asyncio.wait(
                            {stream_task, change_task},
                            return_when=asyncio.FIRST_COMPLETED,
                        )
                        if stream_task in done:
                            await stream_task
                            raise aiohttp.ClientConnectionError(
                                "websocket stream closed"
                            )
                    finally:
                        pending = [
                            task
                            for task in (stream_task, change_task)
                            if not task.done()
                        ]
                        for task in pending:
                            task.cancel()
                        if pending:
                            await asyncio.gather(
                                *pending,
                                return_exceptions=True,
                            )
                    backoff_failures = 0
                    continue
                except asyncio.CancelledError:
                    raise
                except IntegratedLiveContractError as exc:
                    self._note_integrated_live_contract_error(exc)
                    await asyncio.sleep(5)
                    continue
                except Exception as exc:
                    (
                        backoff_failures,
                        warning_failures,
                        should_warn,
                    ) = cubing_china_stream_failure_state(
                        backoff_failures,
                        warning_failures,
                        time.monotonic() - connected_at,
                    )
                    if should_warn:
                        print(
                            "[WARN] Integrated WCA Live stream reconnect "
                            f"{competition_id} after failure "
                            f"{warning_failures}: {str(exc) or type(exc).__name__}"
                        )
                    delay = min(60, 2 ** min(max(backoff_failures, 1), 5))
                    await asyncio.sleep(delay + random.random())
        finally:
            snapshot_task.cancel()
            await asyncio.gather(snapshot_task, return_exceptions=True)

    async def _integrated_live_snapshot_loop(self, competition_id):
        while competition_id in self.integrated_live_competitions:
            await asyncio.sleep(INTEGRATED_LIVE_SNAPSHOT_SECONDS)
            if not self._record_source_enabled("wca_integrated"):
                return
            try:
                await self._refresh_integrated_live_rounds(competition_id)
                await self._reconcile_integrated_live_competition(competition_id)
            except asyncio.CancelledError:
                raise
            except IntegratedLiveContractError as exc:
                self._note_integrated_live_contract_error(exc)
            except Exception as exc:
                print(
                    "[WARN] Integrated WCA Live snapshot reconciliation failed "
                    f"for {competition_id}: {str(exc) or type(exc).__name__}"
                )

    async def _refresh_integrated_live_rounds(self, competition_id):
        _status, payload, _etag = await self._integrated_live_get_json(
            f"{INTEGRATED_LIVE_API_BASE}/v1/competitions/"
            f"{quote(competition_id, safe='')}/live/rounds",
        )
        rounds = validate_rounds_payload(payload)
        new_rounds = {str(round_data["id"]): round_data for round_data in rounds}
        old_round_ids = set(self.integrated_live_rounds.get(competition_id, {}))
        removed_round_ids = old_round_ids - set(new_rounds)
        for round_id in removed_round_ids:
            round_key = (competition_id, round_id)
            self.integrated_live_achievements.pop(round_key, None)
            self.integrated_live_etags.pop(round_key, None)
            self.integrated_live_snapshot_cache.pop(round_key, None)
            self.integrated_live_snapshot_locks.pop(round_key, None)
        if removed_round_ids:
            self._discard_removed_round_confirmations()
        self.integrated_live_rounds[competition_id] = new_rounds
        if old_round_ids and old_round_ids != set(new_rounds):
            self.integrated_live_round_change_events.setdefault(
                competition_id,
                asyncio.Event(),
            ).set()
        return new_rounds

    async def _reconcile_integrated_live_competition(self, competition_id):
        reconcile_lock = self.integrated_live_reconcile_locks.setdefault(
            competition_id,
            asyncio.Lock(),
        )
        async with reconcile_lock:
            round_ids = tuple(
                self.integrated_live_rounds.get(competition_id, {})
            )
            if not round_ids:
                return

            now = time.monotonic()
            last_full = self.integrated_live_last_full_reconciles.get(
                competition_id
            )
            full_reconcile = (
                not isinstance(last_full, (int, float))
                or now - last_full >= INTEGRATED_LIVE_FULL_RECONCILE_SECONDS
            )
            if full_reconcile:
                self.integrated_live_last_full_reconciles[competition_id] = now
            else:
                round_ids = tuple(
                    round_id
                    for round_id in round_ids
                    if (competition_id, round_id)
                    not in self.integrated_live_snapshot_cache
                )

            network_errors = []
            for round_id in round_ids:
                try:
                    await self._fetch_integrated_live_snapshot(
                        competition_id,
                        round_id,
                    )
                except asyncio.CancelledError:
                    raise
                except IntegratedLiveContractError as exc:
                    self._note_integrated_live_contract_error(exc)
                except aiohttp.ClientResponseError as exc:
                    if exc.status == 429:
                        raise
                    network_errors.append(exc)
                except Exception as exc:
                    network_errors.append(exc)
            if network_errors:
                raise network_errors[0]

    async def _fetch_integrated_live_snapshot(self, competition_id, round_id):
        round_key = (competition_id, round_id)
        snapshot_lock = self.integrated_live_snapshot_locks.setdefault(
            round_key,
            asyncio.Lock(),
        )
        async with snapshot_lock:
            headers = {}
            etag = self.integrated_live_etags.get(round_key)
            # WCA's result ETag omits competitor metadata. Confirm the full
            # identity and country before posting, even for an unchanged time.
            confirming = any(
                metadata.get("round_key") == round_key
                for metadata in self.integrated_live_confirmations.values()
            )
            if etag and not confirming:
                headers["If-None-Match"] = etag
            status, payload, response_etag = (
                await self._integrated_live_get_json(
                    f"{INTEGRATED_LIVE_API_BASE}/v1/competitions/"
                    f"{quote(competition_id, safe='')}/live/rounds/"
                    f"{quote(round_id, safe='')}",
                    headers=headers,
                    allow_not_modified=bool(headers),
                )
            )
            if status == 304:
                cached = self.integrated_live_snapshot_cache.get(round_key)
                if not headers or cached is None:
                    raise IntegratedLiveContractError(
                        f"unexpected 304 for snapshot {competition_id}/{round_id}"
                    )
                achievements = cached
            else:
                competition = self.integrated_live_competitions.get(
                    competition_id
                )
                achievements = snapshot_to_achievements(
                    payload,
                    competition,
                    WCA_EVENT_NAMES,
                )
                if payload.get("id") != round_id:
                    raise IntegratedLiveContractError(
                        f"snapshot id {payload.get('id')} does not match "
                        f"requested round {round_id}"
                    )
                if response_etag:
                    self.integrated_live_etags[round_key] = response_etag
                else:
                    self.integrated_live_etags.pop(round_key, None)
                self.integrated_live_snapshot_cache[round_key] = achievements
            await self._process_integrated_live_achievements(
                round_key,
                achievements,
            )

    async def _process_integrated_live_achievements(
        self,
        round_key,
        achievements,
    ):
        if not self._record_source_enabled("wca_integrated"):
            return
        async with self.integrated_live_state_lock:
            now = time.monotonic()
            self.integrated_live_achievements[round_key] = achievements
            if not self._integrated_live_baselines_ready(now):
                self._reset_integrated_live_confirmations()
                return
            baseline_epoch = self.integrated_live_baseline_epoch
            all_achievements = [
                achievement
                for round_achievements in self.integrated_live_achievements.values()
                for achievement in round_achievements
            ]
            baselines = self._integrated_classification_baselines()
            records = classify_achievements(
                all_achievements,
                baselines,
                self.integrated_live_tracked_countries,
            )
            confirmed_groups, current = reconcile_record_confirmations(
                records,
                self.integrated_live_confirmations,
                now,
                INTEGRATED_LIVE_CONFIRMATION_SECONDS,
                fresh_round=round_key,
            )
            fresh_confirmed = ready_live_groups(confirmed_groups, current, baselines, now)
            self.integrated_live_confirmations = current

        self._schedule_integrated_live_confirmation()
        if fresh_confirmed:
            await self._process_confirmed_integrated_live_records(
                fresh_confirmed, baseline_epoch
            )

    def _schedule_integrated_live_confirmation(self):
        if (
            not self._record_source_enabled("wca_integrated")
            or not self._integrated_live_baselines_ready()
        ):
            return
        delay = next_confirmation_delay(
            self.integrated_live_confirmations,
            time.monotonic(),
        )
        if delay is None:
            return
        deadline = time.monotonic() + delay
        task = self.integrated_live_confirmation_task
        if (
            task is not None
            and not task.done()
            and isinstance(self.integrated_live_confirmation_deadline, (int, float))
            and self.integrated_live_confirmation_deadline <= deadline + 0.05
        ):
            return
        if task is not None:
            task.cancel()
        self.integrated_live_confirmation_deadline = deadline
        self.integrated_live_confirmation_task = self.bot.loop.create_task(
            self._confirm_integrated_live_after(delay)
        )

    async def _confirm_integrated_live_after(self, delay):
        current_task = asyncio.current_task()
        try:
            await asyncio.sleep(delay)
            if self.integrated_live_confirmation_task is current_task:
                self.integrated_live_confirmation_task = None
                self.integrated_live_confirmation_deadline = None
            if (
                not self._record_source_enabled("wca_integrated")
                or not self._integrated_live_baselines_ready()
            ):
                return
            now = time.monotonic()
            due_rounds = set()
            for state in self.integrated_live_confirmations.values():
                if "check_at" in state and state["check_at"] <= now:
                    due_rounds.add(state["round_key"])
                    # A failed fetch must neither confirm nor immediately spin.
                    # A successful same-round snapshot replaces this retry time.
                    retry = now + LIVE_RECORD_RECHECK_SECONDS
                    if state.get("hold_until", 0) > now:
                        retry = min(retry, state["hold_until"])
                    state["check_at"] = retry
            await asyncio.gather(
                *(
                    self._fetch_integrated_live_snapshot(*round_key)
                    for round_key in due_rounds
                )
            )
        except asyncio.CancelledError:
            raise
        except IntegratedLiveContractError as exc:
            self._note_integrated_live_contract_error(exc)
        except Exception as exc:
            print(f"[WARN] Integrated WCA Live confirmation failed: {str(exc) or type(exc).__name__}")
        finally:
            if self.integrated_live_confirmation_task is current_task:
                self.integrated_live_confirmation_task = None
                self.integrated_live_confirmation_deadline = None
        self._schedule_integrated_live_confirmation()

    def _can_send_integrated_live_records(self, baseline_epoch):
        return (
            self._record_source_enabled("wca_integrated")
            and baseline_epoch == self.integrated_live_baseline_epoch
            and self._integrated_live_baselines_ready()
        )

    async def _process_confirmed_integrated_live_records(self, confirmed_groups, baseline_epoch):
        async with self.records_check_lock:
            if not self._can_send_integrated_live_records(baseline_epoch):
                return
            # SQL can change routing between discovery and confirmation. A newly
            # enabled country waits for its own baselines, without blocking others.
            targets = [
                target for target in load_live_record_targets("wca_integrated")
                if integrated_live_target_countries([target]) <= self.integrated_live_tracked_countries
            ]
            if not targets:
                return
            dedupe_row = load_live_record_dedupe_row()
            target_keys = [
                str(target.get("key", "")).strip()
                for target in targets
                if str(target.get("key", "")).strip()
            ]
            dedupe_map = ensure_dedupe_map(dedupe_row, target_keys)
            pending_map = ensure_pending_map(dedupe_row, target_keys)
            data = dedupe_row.get("data")
            if is_slot_storage(data):
                self.integrated_live_slot_baselines = current_slot_baselines(
                    ensure_record_slots(data), self.integrated_live_published
                )

            async with self.integrated_live_state_lock:
                all_achievements = [
                    achievement
                    for round_achievements in self.integrated_live_achievements.values()
                    for achievement in round_achievements
                ]
                current_records = classify_achievements(
                    all_achievements,
                    self._integrated_classification_baselines(),
                    self.integrated_live_tracked_countries,
                )
            current_groups = {
                record_group_confirmation_fingerprint(record_group): record_group
                for record_group in grouped_record_batches(current_records)
            }
            for confirmed_group in confirmed_groups:
                fingerprint = record_group_confirmation_fingerprint(
                    confirmed_group
                )
                current_group = current_groups.get(fingerprint)
                if current_group is None:
                    continue
                monitors = {
                    record.get("type"): record.get("_monitor")
                    for record in confirmed_group
                }
                for record in current_group:
                    monitor = monitors.get(record.get("type"))
                    if isinstance(monitor, dict):
                        record["_monitor"] = monitor
                await self._process_wca_live_records(
                    current_group,
                    targets,
                    dedupe_map,
                    pending_map,
                    dedupe_row,
                    source="wca_integrated",
                    integrated_baseline_epoch=baseline_epoch,
                )
            if is_slot_storage(data):
                self.integrated_live_slot_baselines = current_slot_baselines(
                    ensure_record_slots(data), self.integrated_live_published
                )

    async def _consume_integrated_live_stream(
        self,
        competition_id,
        round_ids,
    ):
        session = await self._ensure_integrated_live_session()
        stream_to_round = {
            f"results_{competition_id}_{round_id}": round_id
            for round_id in round_ids
        }
        url = "wss://www.worldcubeassociation.org/api/v1/live/cable"
        async with session.ws_connect(
            url,
            protocols=("actioncable-v1-json",),
            heartbeat=30,
            receive_timeout=90,
        ) as websocket:
            subscribed = False
            async for message in websocket:
                if message.type == aiohttp.WSMsgType.TEXT:
                    try:
                        payload = json.loads(message.data)
                    except (TypeError, json.JSONDecodeError):
                        continue
                    if payload.get("type") == "welcome" and not subscribed:
                        for stream_name in stream_to_round:
                            identifier = json.dumps(
                                {
                                    "channel": "$pubsub",
                                    "stream_name": stream_name,
                                },
                                separators=(",", ":"),
                            )
                            await websocket.send_json({
                                "command": "subscribe",
                                "identifier": identifier,
                            })
                        subscribed = True
                        continue
                    if payload.get("type") in {"ping", "confirm_subscription"}:
                        continue
                    if payload.get("type") == "reject_subscription":
                        raise aiohttp.ClientConnectionError(
                            "subscription rejected"
                        )
                    if "message" not in payload:
                        continue
                    try:
                        identifier = json.loads(payload.get("identifier", "{}"))
                    except (TypeError, json.JSONDecodeError):
                        continue
                    round_id = stream_to_round.get(identifier.get("stream_name"))
                    if round_id is not None:
                        await self._fetch_integrated_live_snapshot(
                            competition_id,
                            round_id,
                        )
                elif message.type in {
                    aiohttp.WSMsgType.CLOSED,
                    aiohttp.WSMsgType.CLOSE,
                    aiohttp.WSMsgType.ERROR,
                }:
                    break

    @tasks.loop(hours=2)
    async def cubing_china_discovery(self):
        try:
            await self._cubing_china_discovery()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            print(f"[ERROR] Cubing China competition discovery failed: {exc}")
            traceback.print_exc()

    async def _cubing_china_discovery(self, refresh_states=True):
        if refresh_states:
            self._refresh_record_source_states()
        if not self._record_source_enabled("cubing_china"):
            await self._sync_cubing_china_workers([])
            return
        if not load_live_record_targets("cubing_china"):
            await self._sync_cubing_china_workers([])
            return

        session = await self._ensure_cubing_china_session()
        today = datetime.now(CUBING_CHINA_TIMEZONE).date()
        years = {today.year}
        if today.month == 1 and today.day <= 7:
            years.add(today.year - 1)
        competitions = []

        for year in sorted(years):
            skip = 0
            while True:
                async with session.get(
                    f"{CUBING_CHINA_API_BASE}/competitions",
                    params={"year": year, "take": 100, "skip": skip},
                    timeout=aiohttp.ClientTimeout(total=30),
                ) as response:
                    response.raise_for_status()
                    payload = await response.json(content_type=None)

                page = payload.get("data", []) if isinstance(payload, dict) else []
                if not isinstance(page, list):
                    raise ValueError("Cubing China competition list has invalid data")
                competitions.extend(page)

                total = payload.get("total", len(page))
                skip += len(page)
                if not page or skip >= total:
                    break

        active = active_wca_competitions(
            competitions,
            today,
            grace_days=CUBING_CHINA_GRACE_DAYS,
        )
        await self._sync_cubing_china_workers(active)

    async def _sync_cubing_china_workers(self, competitions):
        active_by_alias = {
            str(competition["alias"]): competition
            for competition in competitions
        }
        previous_aliases = set(self.cubing_china_competitions)
        active_aliases = set(active_by_alias)
        self.cubing_china_competitions = active_by_alias

        stopped_workers = []
        for alias in previous_aliases - active_aliases:
            worker = self.cubing_china_workers.pop(alias, None)
            if worker is not None:
                worker.cancel()
                stopped_workers.append(worker)
            self.cubing_china_etags.pop(alias, None)
            self.cubing_china_snapshot_cache.pop(alias, None)
            self.cubing_china_snapshot_locks.pop(alias, None)
            self.cubing_china_confirmations.pop(alias, None)
            self.cubing_china_round_revisions.pop(alias, None)

        if stopped_workers:
            await asyncio.gather(*stopped_workers, return_exceptions=True)

        for alias in active_aliases:
            worker = self.cubing_china_workers.get(alias)
            if worker is None or worker.done():
                self.cubing_china_workers[alias] = self.bot.loop.create_task(
                    self._cubing_china_worker(alias)
                )

        if previous_aliases != active_aliases:
            print(
                "[INFO] Cubing China record monitor active competitions: "
                f"{len(active_aliases)}"
            )

    async def _cubing_china_worker(self, alias):
        snapshot_task = self.bot.loop.create_task(
            self._cubing_china_snapshot_loop(alias)
        )
        backoff_failures = 0
        warning_failures = 0
        try:
            while alias in self.cubing_china_competitions:
                connected_at = time.monotonic()
                try:
                    await self._fetch_cubing_china_snapshot(alias)
                    await self._consume_cubing_china_stream(alias)
                    raise aiohttp.ClientConnectionError("event stream closed")
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    (
                        backoff_failures,
                        warning_failures,
                        should_warn,
                    ) = cubing_china_stream_failure_state(
                        backoff_failures,
                        warning_failures,
                        time.monotonic() - connected_at,
                    )
                    if should_warn:
                        print(
                            f"[WARN] Cubing China live stream reconnect {alias} "
                            f"after failure {warning_failures}: {str(exc) or type(exc).__name__}"
                        )
                    delay = min(
                        60,
                        2 ** min(max(backoff_failures, 1), 5),
                    )
                    await asyncio.sleep(delay + random.random())
        finally:
            snapshot_task.cancel()
            await asyncio.gather(snapshot_task, return_exceptions=True)

    async def _cubing_china_snapshot_loop(self, alias):
        while alias in self.cubing_china_competitions:
            await asyncio.sleep(CUBING_CHINA_SNAPSHOT_SECONDS)
            try:
                await self._fetch_cubing_china_snapshot(alias)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                print(
                    f"[WARN] Cubing China record snapshot failed for {alias}: "
                    f"{str(exc) or type(exc).__name__}"
                )

    async def _fetch_cubing_china_snapshot(self, alias):
        snapshot_locks = getattr(self, "cubing_china_snapshot_locks", None)
        if snapshot_locks is None:
            snapshot_locks = {}
            self.cubing_china_snapshot_locks = snapshot_locks
        snapshot_lock = snapshot_locks.setdefault(alias, asyncio.Lock())

        async with snapshot_lock:
            session = await self._ensure_cubing_china_session()
            headers = {}
            etag = self.cubing_china_etags.get(alias)
            if etag:
                headers["If-None-Match"] = etag

            async with session.get(
                f"{CUBING_CHINA_API_BASE}/competitions/{quote(alias, safe='')}/live/records",
                headers=headers,
                timeout=aiohttp.ClientTimeout(total=30),
            ) as response:
                if response.status == 304:
                    results = self.cubing_china_snapshot_cache.get(alias)
                    if results is not None:
                        await self._process_cubing_china_results(alias, results)
                    return
                response.raise_for_status()
                payload = await response.json(content_type=None)
                response_etag = response.headers.get("ETag")
                if response_etag:
                    self.cubing_china_etags[alias] = response_etag

            results = payload.get("data", []) if isinstance(payload, dict) else []
            if not isinstance(results, list):
                raise ValueError("Cubing China records response has invalid data")
            self.cubing_china_snapshot_cache[alias] = results
            await self._process_cubing_china_results(alias, results)

    async def _consume_cubing_china_stream(self, alias):
        session = await self._ensure_cubing_china_session()
        url = (
            f"{CUBING_CHINA_API_BASE}/competitions/"
            f"{quote(alias, safe='')}/live/stream"
        )
        timeout = aiohttp.ClientTimeout(total=None, sock_read=90)
        async with session.get(
            url,
            params={"viewerId": self.cubing_china_viewer_id},
            headers={"Accept": "text/event-stream"},
            timeout=timeout,
        ) as response:
            response.raise_for_status()
            data_lines = []
            async for raw_line in response.content:
                line = raw_line.decode("utf-8", errors="replace").rstrip("\r\n")
                if line == "":
                    if data_lines:
                        await self._handle_cubing_china_event(
                            alias,
                            "\n".join(data_lines),
                        )
                    data_lines = []
                    continue
                if line.startswith("data:"):
                    data_lines.append(line[5:].lstrip())

    async def _handle_cubing_china_event(self, alias, raw_data):
        try:
            event = json.loads(raw_data)
        except (TypeError, json.JSONDecodeError):
            return
        if not isinstance(event, dict) or event.get("type") == "heartbeat":
            return

        payload = event.get("payload")
        if not isinstance(payload, dict):
            return
        if not any(
            key in payload
            for key in ("upsertedResults", "removedResultIds", "round")
        ):
            return

        round_data = payload.get("round")
        revision_gap = False
        if isinstance(round_data, dict):
            round_id = round_data.get("id")
            revision = round_data.get("revision")
            if round_id is not None and isinstance(revision, int):
                revisions = self.cubing_china_round_revisions.setdefault(alias, {})
                previous = revisions.get(round_id)
                revision_gap = previous is not None and revision > previous + 1
                revisions[round_id] = max(revision, previous or revision)

        # Cubing China's own frontend treats SSE as invalidation. Record flags in
        # upsertedResults can be transient or stale, so only the authoritative
        # /live/records snapshot may produce candidates.
        if revision_gap:
            self.cubing_china_etags.pop(alias, None)
        await self._fetch_cubing_china_snapshot(alias)

    async def _process_cubing_china_results(self, alias, results):
        if not self._record_source_enabled("cubing_china"):
            self.cubing_china_confirmations.pop(alias, None)
            return
        competition = self.cubing_china_competitions.get(alias)
        if not isinstance(competition, dict):
            return

        records = []
        for result in results:
            if not isinstance(result, dict):
                continue
            event_id = str(result.get("eventId") or "")
            event_name = WCA_EVENT_NAMES.get(event_id)
            if event_name is None:
                continue
            records.extend(
                live_result_to_records(result, competition, event_name)
            )
        confirmations = getattr(self, "cubing_china_confirmations", None)
        if confirmations is None:
            confirmations = {}
            self.cubing_china_confirmations = confirmations
        now = time.monotonic()
        confirmed_groups, current = reconcile_record_confirmations(
            records,
            confirmations.get(alias, {}),
            now,
            CUBING_CHINA_CONFIRMATION_SECONDS,
        )
        confirmations[alias] = current
        if not confirmed_groups:
            return

        async with self.records_check_lock:
            targets = load_live_record_targets("cubing_china")
            if not targets:
                return
            dedupe_row = load_live_record_dedupe_row()
            target_keys = [
                str(target.get("key", "")).strip()
                for target in targets
                if str(target.get("key", "")).strip()
            ]
            dedupe_map = ensure_dedupe_map(dedupe_row, target_keys)
            pending_map = ensure_pending_map(dedupe_row, target_keys)
            baselines = self._tagged_live_baselines(dedupe_row, now)
            for record_group in ready_live_groups(confirmed_groups, current, baselines, now):
                await self._process_wca_live_records(
                    record_group,
                    targets,
                    dedupe_map,
                    pending_map,
                    dedupe_row,
                    source="cubing_china",
                )


    def _tagged_live_baselines(self, dedupe_row, now):
        # Reuse the delivery read even when Integrated is disabled.
        slots = dedupe_row["data"].get("record_slots")
        known = current_slot_baselines(slots, getattr(self, "integrated_live_published", ()))
        if (
            getattr(self, "integrated_live_baselines_loaded_at", None) is not None
            and self._integrated_live_baselines_ready(now)
        ):
            return merge_baselines(known, self.integrated_live_official_baselines)
        return known

    @tasks.loop(seconds=WCA_LIVE_POLL_SECONDS)
    async def wca_live_check(self):
        try:
            async with self.records_check_lock:
                self._refresh_record_source_states()
                if not self._record_source_enabled("wca_live"):
                    self._stop_wca_live_confirmation()
                    return
                await self._wca_live_check()
        except Exception as exc:
            print(f"[ERROR] unexpected wca live record loop failure: {exc}")
            traceback.print_exc()

    async def _wca_live_check(self):
        targets = load_live_record_targets("wca_live")
        if not targets:
            print("[WARN] no records targets configured")
            return

        dedupe_row = load_live_record_dedupe_row()
        target_keys = [
            str(target.get("key", "")).strip()
            for target in targets
            if str(target.get("key", "")).strip()
        ]
        dedupe_map = ensure_dedupe_map(dedupe_row, target_keys)
        pending_map = ensure_pending_map(dedupe_row, target_keys)

        try:
            records_snapshot = await asyncio.to_thread(
                self._fetch_wca_live_records
            )
        except Exception as exc:
            print(f"[ERROR] wca live record check failed: {exc}")
            return

        now = time.monotonic()
        confirmed_groups, self.wca_live_confirmations = (
            reconcile_record_confirmations(
                records_snapshot,
                self.wca_live_confirmations,
                now,
                WCA_LIVE_CONFIRMATION_SECONDS,
            )
        )

        baselines = self._tagged_live_baselines(dedupe_row, now)
        for records in ready_live_groups(confirmed_groups, self.wca_live_confirmations, baselines, now):
            try:
                await self._process_wca_live_records(
                    records,
                    targets,
                    dedupe_map,
                    pending_map,
                    dedupe_row,
                )
            except Exception as exc:
                record_ids = [
                    record.get("id")
                    for record in records
                    if isinstance(record, dict)
                ]
                print(f"[ERROR] failed to process WCA Live records {record_ids}: {exc}")
                traceback.print_exc()

        self._schedule_wca_live_confirmation()

    def _fetch_wca_live_records(self):
        response = requests.post(
            url="https://live.worldcubeassociation.org/api/graphql",
            json={
                "query": """
                query {
                    recentRecords {
                    id
                    type
                    tag
                    attemptResult
                    result {
                        attempts {
                        result
                        }
                        person {
                        name
                        wcaId
                        country {
                            iso2
                            name
                        }
                        }
                        round {
                        id
                        competitionEvent {
                            event {
                            id
                            name
                            }
                            competition {
                            id
                            name
                            wcaId
                            }
                        }
                        }
                    }
                    }
                }
                """
            },
            timeout=20,
        )
        response.raise_for_status()
        records = response.json()["data"]["recentRecords"]
        if not isinstance(records, list):
            raise ValueError("WCA Live recentRecords response has invalid data")
        return records

    async def _process_wca_live_records(
        self,
        records,
        targets,
        dedupe_map,
        pending_map,
        dedupe_row,
        source="wca_live",
        integrated_baseline_epoch=None,
    ):
        for target in targets:
            target_key = str(target.get("key", "")).strip()
            if not target_key:
                continue

            send_records = []
            for record in records:
                if not target_should_post_record(record, target):
                    continue
                if already_sent_record(
                    dedupe_map,
                    pending_map,
                    target_key,
                    record,
                    dedupe_row=dedupe_row,
                ):
                    continue
                send_records.append(record)

            if not send_records:
                continue

            send_records = ordered_record_group(send_records)
            q = build_record_group_embed(send_records, source=source)

            tag = _record_tag(send_records[0])
            channel = record_channel_for_tag(target, tag)
            try:
                channel = int(channel)
            except (TypeError, ValueError):
                print(f"[ERROR] invalid records target channel for {target_key}: {channel}")
                continue

            ch = self.bot.get_channel(channel)
            if ch is None:
                try:
                    ch = await self.bot.fetch_channel(channel)
                except Exception as exc:
                    print(f"[ERROR] records_channel not found for {target_key}: {channel} ({exc})")
                    continue

            if not record_destination_ready(target, ch, dedupe_row, source, tag):
                continue
            if source == "wca_integrated" and not self._can_send_integrated_live_records(
                integrated_baseline_epoch
            ):
                return

            try:
                reserve_pending_records(
                    dedupe_row,
                    pending_map,
                    target_key,
                    send_records,
                    source,
                )
            except Exception as exc:
                print(f"[ERROR] records pending save failed for {target_key}: {exc}")
                traceback.print_exc()
                continue

            if source == "wca_integrated" and not self._can_send_integrated_live_records(
                integrated_baseline_epoch
            ):
                try:
                    clear_pending_records_after_failed_send(
                        dedupe_row, pending_map, target_key, send_records
                    )
                except Exception as exc:
                    print(f"[ERROR] stale Integrated reservation cleanup failed for {target_key}: {exc}")
                return

            try:
                message = await ch.send(embed=q)
            except Exception as exc:
                print(f"[ERROR] records send failed for {target_key} in channel {channel}: {exc}")
                try:
                    clear_pending_records_after_failed_send(
                        dedupe_row,
                        pending_map,
                        target_key,
                        send_records,
                    )
                except Exception as cleanup_exc:
                    print(f"[ERROR] records pending cleanup failed for {target_key}: {cleanup_exc}")
                    traceback.print_exc()
                continue

            try:
                mark_sent_records_and_clear_pending(
                    dedupe_row,
                    dedupe_map,
                    pending_map,
                    target_key,
                    send_records,
                    source=source,
                    sent_at=utc_now_iso(),
                    message_id=getattr(message, "id", None),
                )
                print(
                    f"[INFO] {source} records sent target {target_key} "
                    f"to channel {channel}"
                )
            except Exception as exc:
                print(
                    f"[ERROR] records final dedupe save failed for {target_key}: {exc}. "
                    "Pending reservation remains."
                )
                traceback.print_exc()

    @tasks.loop(hours=1)
    async def wca_official_records_check(self):
        try:
            async with self.records_check_lock:
                self._refresh_record_source_states()
                if not self._record_source_enabled("wca_official"):
                    return
                await self._wca_official_records_check()
        except Exception as exc:
            print(f"[ERROR] unexpected official WCA record loop failure: {exc}")
            traceback.print_exc()

    @discord.command(
        name="recordsource",
        description="Enable or disable an automatic record source for Slovenia and Croatia.",
        guild_ids=RECORD_SOURCE_GUILD_IDS,
    )
    @discord.option(
        name="source",
        description="Record source to control.",
        choices=RECORD_SOURCE_CHOICES,
        required=True,
    )
    @discord.option(
        name="state",
        description="Whether the selected source should be on or off.",
        choices=RECORD_SOURCE_STATE_CHOICES,
        required=True,
    )
    @commands.cooldown(1, 2, commands.BucketType.member)
    async def recordsource(self, ctx, source: str, state: str):
        if getattr(ctx, "guild_id", None) not in RECORD_SOURCE_GUILD_IDS:
            await ctx.respond(
                "This command is only available in the Slovenian server.",
                ephemeral=True,
            )
            return
        if not can_control_record_sources(ctx.author):
            await ctx.respond(
                "You don't have permission to control record sources.",
                ephemeral=True,
            )
            return
        await ctx.defer(ephemeral=False)

        if source != "all" and source not in RECORD_SOURCE_DEFAULTS:
            await ctx.edit(content="Unknown record source. Nothing was changed.")
            return
        if state not in {"on", "off"}:
            await ctx.edit(content="Unknown source state. Nothing was changed.")
            return
        enabled = state == "on"
        affected_sources = (
            list(RECORD_SOURCE_DEFAULTS)
            if source == "all"
            else [source]
        )

        apply_error = None
        try:
            async with self.records_check_lock:
                self.record_source_states, self.serbian_tags_by_source = save_record_source_state(
                    source, enabled
                )
                if (
                    "wca_live" in affected_sources
                    and not self._record_source_enabled("wca_live")
                ):
                    self._stop_wca_live_confirmation()
                if (
                    "cubing_china" in affected_sources
                    and not self._record_source_enabled("cubing_china")
                ):
                    try:
                        await self._sync_cubing_china_workers([])
                    except Exception as exc:
                        apply_error = exc
                        print(f"[ERROR] Cubing China worker shutdown failed: {exc}")
                        traceback.print_exc()
                if "wca_integrated" in affected_sources:
                    if enabled:
                        self._reset_integrated_live_pause()
                    elif not self._record_source_enabled("wca_integrated"):
                        try:
                            await self._shutdown_integrated_live()
                        except Exception as exc:
                            apply_error = exc
                            print(
                                "[ERROR] Integrated WCA Live worker shutdown "
                                f"failed: {exc}"
                            )
                            traceback.print_exc()
        except Exception as exc:
            print(f"[ERROR] record source setting update failed: {exc}")
            traceback.print_exc()
            await ctx.edit(
                content="The source setting could not be saved. Nothing was changed.",
            )
            return

        if enabled:
            for affected_source in affected_sources:
                if self._record_source_enabled(affected_source):
                    self.bot.loop.create_task(
                        self._run_enabled_record_source_once(affected_source)
                    )

        print(
            f"[INFO] record source {source} set to {state.upper()} "
            f"by user {ctx.author.id}"
        )

        response = "**Slovenia & Croatia**\n" + self._record_source_status_text()
        if apply_error is not None:
            response += (
                "\n\nThe setting was saved, but existing source workers "
                "could not be stopped cleanly."
            )
        await ctx.edit(content=response)

    async def _wca_official_records_check(self):
        targets = load_live_record_targets("wca_official")
        if not targets:
            print("[WARN] no official records targets configured")
            return
        if not await asyncio.to_thread(wca_function.load_countries):
            return

        dedupe_row = load_live_record_dedupe_row()
        target_keys = [
            str(target.get("key", "")).strip()
            for target in targets
            if str(target.get("key", "")).strip()
        ]
        dedupe_map = ensure_dedupe_map(dedupe_row, target_keys)
        pending_map = ensure_pending_map(dedupe_row, target_keys)
        records_cache = {}

        for target in targets:
            target_key = str(target.get("key", "")).strip()
            if not target_key:
                continue

            regions = official_record_regions_for_target(target)
            for region_name, tag in regions:
                cache_key = (region_name, tag)
                if cache_key not in records_cache:
                    try:
                        records_cache[cache_key] = await asyncio.to_thread(
                            fetch_official_records,
                            region_name,
                            tag,
                        )
                    except Exception as exc:
                        print(f"[ERROR] official {tag} check failed for {region_name}: {exc}")
                        records_cache[cache_key] = None

            # A missing higher region can turn a WR into a lower-level post.
            world_keys = set()
            if target_key == "rs" and target.get("include_wr"):
                # The WR channel can run without the NR feed. Never reroute
                # a WR to the national channel, even if Discord rejected it.
                world = records_cache[("World", "WR")]
                if world is None:
                    continue
                world_keys = {
                    key for record in world for key in record_canonical_keys(record)
                }
            elif any(records_cache[region] is None for region in regions):
                continue

            for region in regions:
                _region_name, tag = region
                records = records_cache[region] or []
                if tag == "NR" and world_keys:
                    records = [
                        record for record in records
                        if world_keys.isdisjoint(record_canonical_keys(record, tag="WR"))
                    ]
                for record_group in grouped_record_batches(records):
                    try:
                        await self._process_official_records(
                            record_group,
                            target,
                            target_key,
                            tag,
                            dedupe_map,
                            pending_map,
                            dedupe_row,
                        )
                    except Exception as exc:
                        record_ids = [
                            record.get("id")
                            for record in record_group
                            if isinstance(record, dict)
                        ]
                        print(f"[ERROR] failed to process official {tag} records {record_ids}: {exc}")
                        traceback.print_exc()

    async def _process_official_records(
        self,
        records,
        target,
        target_key,
        tag,
        dedupe_map,
        pending_map,
        dedupe_row,
    ):
        send_records = []
        for record in records:
            if not target_should_post_record(record, target):
                continue
            if already_sent_record(
                dedupe_map,
                pending_map,
                target_key,
                record,
                dedupe_row=dedupe_row,
            ):
                continue
            send_records.append(record)

        if not send_records:
            return

        send_records = ordered_record_group(send_records)
        q = build_record_group_embed(send_records, source="wca_official")

        channel = record_channel_for_tag(target, tag)
        try:
            channel = int(channel)
        except (TypeError, ValueError):
            print(f"[ERROR] invalid official records target channel for {target_key}: {channel}")
            return

        ch = self.bot.get_channel(channel)
        if ch is None:
            try:
                ch = await self.bot.fetch_channel(channel)
            except Exception as exc:
                print(f"[ERROR] official records channel not found for {target_key}: {channel} ({exc})")
                return

        if not record_destination_ready(target, ch, dedupe_row, "wca_official", tag):
            return
        try:
            reserve_pending_records(
                dedupe_row,
                pending_map,
                target_key,
                send_records,
                f"official_{tag.lower()}",
            )
        except Exception as exc:
            print(f"[ERROR] official records pending save failed for {target_key}: {exc}")
            traceback.print_exc()
            return

        try:
            message = await ch.send(embed=q)
        except Exception as exc:
            print(f"[ERROR] official records send failed for {target_key} in channel {channel}: {exc}")
            try:
                clear_pending_records_after_failed_send(
                    dedupe_row,
                    pending_map,
                    target_key,
                    send_records,
                )
            except Exception as cleanup_exc:
                print(f"[ERROR] official records pending cleanup failed for {target_key}: {cleanup_exc}")
                traceback.print_exc()
            return

        try:
            mark_sent_records_and_clear_pending(
                dedupe_row,
                dedupe_map,
                pending_map,
                target_key,
                send_records,
                source="wca_official",
                sent_at=utc_now_iso(),
                message_id=getattr(message, "id", None),
            )
            print(f"[INFO] official {tag} sent target {target_key} to channel {channel}")
        except Exception as exc:
            print(
                f"[ERROR] official {tag} final dedupe save failed for {target_key}: {exc}. "
                "Pending reservation remains."
            )
            traceback.print_exc()

    @wca_live_check.before_loop
    @wca_official_records_check.before_loop
    @cubing_china_discovery.before_loop
    @integrated_live_discovery.before_loop
    async def before_send_message(self):
        await self.bot.wait_until_ready()


def setup(bot: commands.Bot):
    bot.add_cog(liveRecordsCog(bot))
