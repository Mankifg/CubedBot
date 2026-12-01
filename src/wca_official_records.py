"""Read WCA's explicit JSON records feed separately from its public pages."""

from urllib.parse import urlencode

import requests

from src.record_slots import EUROPEAN_ISO2
from src import wca_countries


RECORDS_PAGE_URL = "https://www.worldcubeassociation.org/results/records"
RECORDS_JSON_URL = f"{RECORDS_PAGE_URL}.json"
PAGE_REGIONS = {"World": "world", "Slovenia": "SI", "Croatia": "HR"}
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
        return None, ("WR",)

    if region in {"Slovenia", "Croatia"}:
        return {region}, None

    if not wca_countries.load_countries():
        raise ValueError(f"WCA country list unavailable for {region} records")

    if region == "_Europe":
        return {
            row["id"] for row in wca_countries.c_data if row["iso2"] in EUROPEAN_ISO2
        }, ("WR", "ER")

    return {
        row["id"] for row in wca_countries.c_data if row["name"] == region
    }, None


def fetch_official_record_rows(region):
    country_ids, tags = _record_scope(region)
    if country_ids is not None and not country_ids:
        raise ValueError(f"Unknown WCA records region: {region}")

    response = requests.get(
        RECORDS_JSON_URL,
        params={"region": region, "show": "mixed"},
        headers=REQUEST_HEADERS,
        timeout=20,
    )
    response.raise_for_status()
    content_type = response.headers.get("Content-Type", "").partition(";")[0]
    if content_type.strip().lower() != "application/json":
        raise ValueError(f"WCA returned non-JSON records for {region}")

    payload = response.json()
    rows = payload.get("rows") if isinstance(payload, dict) else None
    if not isinstance(rows, list) or not rows:
        raise ValueError(f"WCA returned no usable records for {region}")

    for row in rows:
        if not isinstance(row, dict) or any(
            not isinstance(row.get(key), str) or not row[key].strip()
            for key in ("event_id", "person_id", "competition_id", "country_id")
        ):
            raise ValueError(f"WCA returned a malformed record identity for {region}")

        kind = row.get("type")
        value = row.get("value")
        round_id = row.get("round_id")
        attempts = row.get("attempts")
        if (
            kind not in ("single", "average")
            or type(value) is not int or value <= 0
            or type(round_id) is not int or round_id <= 0
            or not isinstance(attempts, list)
            or any(type(attempt) is not int for attempt in attempts)
        ):
            raise ValueError(f"WCA returned a malformed record result for {region}")

        if (
            (tags is not None and row.get(f"regional_{kind}_record") not in tags)
            or (country_ids is not None and row["country_id"] not in country_ids)
        ):
            raise ValueError(f"WCA returned a record outside the requested region {region}")

    return rows
