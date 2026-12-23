"""Read current WCA records from the website API, with the Rails JSON feed as fallback."""

from urllib.parse import urlencode

import requests

from src.record_slots import EUROPEAN_ISO2, RECORD_TYPES_BY_EVENT
from src import wca_countries


RECORDS_PAGE_URL = "https://www.worldcubeassociation.org/results/records"
RECORDS_JSON_URL = f"{RECORDS_PAGE_URL}.json"
RECORDS_API_URL = "https://www.worldcubeassociation.org/api/v0/results/records"
PAGE_REGIONS = {"World": "world", "Slovenia": "SI", "Croatia": "HR", "Serbia": "RS"}
# FTO starts in 2027. Serbia also has three as-yet unset blindfolded records.
REQUIRED_RECORDS = {
    (event, kind)
    for event, kinds in RECORD_TYPES_BY_EVENT.items()
    if event != "fto"
    for kind in kinds
}
SERBIA_REQUIRED_RECORDS = REQUIRED_RECORDS - {
    ("444bf", "average"), ("555bf", "single"), ("555bf", "average"),
}
_fallback_regions = set()
REQUEST_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/146.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json",
    "Accept-Language": "en-US,en;q=0.9",
    "Sec-Fetch-Site": "same-origin",
    "Sec-Fetch-Mode": "cors",
    "Sec-Fetch-Dest": "empty",
}


def records_page_url(region):
    query = urlencode({"region": PAGE_REGIONS.get(region, region), "show": "mixed"})
    return f"{RECORDS_PAGE_URL}?{query}"


def _record_scope(region):
    if region == "World":
        return PAGE_REGIONS[region], None, ("WR",)

    if region in {"Slovenia", "Croatia", "Serbia"}:
        return PAGE_REGIONS[region], {region}, None

    if not wca_countries.load_countries():
        raise ValueError(f"WCA country list unavailable for {region} records")

    if region == "_Europe":
        return region, {
            row["id"] for row in wca_countries.c_data if row["iso2"] in EUROPEAN_ISO2
        }, ("WR", "ER")

    for row in wca_countries.c_data:
        if row["name"] == region:
            return row["iso2"], {row["id"]}, None
    raise ValueError(f"Unknown WCA records region: {region}")


def _fetch_json(url, region):
    response = requests.get(
        url,
        params={"region": region, "show": "mixed"},
        headers=REQUEST_HEADERS,
        timeout=10 if url == RECORDS_API_URL else 20,
    )
    response.raise_for_status()
    content_type = response.headers.get("Content-Type", "").partition(";")[0]
    if content_type.strip().lower() != "application/json":
        raise ValueError(f"WCA returned non-JSON records for {region}")

    payload = response.json()
    if not isinstance(payload, dict):
        raise ValueError(f"WCA returned a malformed records response for {region}")
    return payload


def _api_rows(region):
    groups = _fetch_json(RECORDS_API_URL, region).get("records")
    if not isinstance(groups, dict):
        raise ValueError(f"WCA returned malformed record groups for {region}")

    rows = []
    for event, group in groups.items():
        if event not in RECORD_TYPES_BY_EVENT:  # The API also returns retired events.
            continue
        if not isinstance(group, list) or not group:
            raise ValueError(f"WCA returned an invalid record group for {event}")
        for row in group:
            if not isinstance(row, dict) or row.get("event_id") != event:
                raise ValueError(f"WCA returned a mismatched record for {event}")
            rows.append(row)
    return rows


def _validated_rows(rows, region, country_ids, tags):
    if not isinstance(rows, list) or not rows:
        raise ValueError(f"WCA returned no usable records for {region}")

    values = {}
    for row in rows:
        if not isinstance(row, dict) or any(
            not isinstance(row.get(key), str) or not row[key].strip()
            for key in ("event_id", "person_id", "competition_id", "country_id")
        ):
            raise ValueError(f"WCA returned a malformed record identity for {region}")

        kind = row.get("type")
        value = row.get("value")
        result_field = "best" if kind == "single" else "average"
        round_id = row.get("round_id")
        attempts = row.get("attempts")
        if (
            kind not in RECORD_TYPES_BY_EVENT.get(row["event_id"], ())
            or type(value) is not int or value <= 0
            or row.get(result_field, value) != value
            or type(round_id) is not int or round_id <= 0
            or not isinstance(attempts, list)
            or any(type(attempt) is not int for attempt in attempts)
        ):
            raise ValueError(f"WCA returned a malformed record result for {region}")

        tag = row.get(f"regional_{kind}_record")
        if (
            (tags is not None and tag not in tags)
            or (country_ids is not None and row["country_id"] not in country_ids)
        ):
            raise ValueError(
                f"WCA returned a record outside the requested region {region}: "
                f"{row['event_id']} {kind}, round={round_id}, "
                f"tag={tag!r:.16}, country={row['country_id']!r:.48}"
            )

        # A current snapshot can contain ties, but never a progression of old records.
        key = (row["event_id"], kind)
        if values.setdefault(key, value) != value:
            raise ValueError(f"WCA returned conflicting record values for {region}")

    required = SERBIA_REQUIRED_RECORDS if region == "Serbia" else REQUIRED_RECORDS
    if region in {*PAGE_REGIONS, "_Europe"} and not required.issubset(values):
        raise ValueError(f"WCA returned incomplete records for {region}")
    return rows


def fetch_official_record_rows(region):
    api_region, country_ids, tags = _record_scope(region)
    try:
        rows = _validated_rows(_api_rows(api_region), region, country_ids, tags)
    except (requests.RequestException, ValueError) as exc:
        # Replace the entire region. Mixing partial snapshots can downgrade a WR.
        if region not in _fallback_regions:
            print(f"[WARN] WCA records API failed for {region}, trying legacy JSON: {exc}")
            _fallback_regions.add(region)
        legacy = _fetch_json(RECORDS_JSON_URL, region)
        return _validated_rows(legacy.get("rows"), region, country_ids, tags)

    _fallback_regions.discard(region)
    return rows
