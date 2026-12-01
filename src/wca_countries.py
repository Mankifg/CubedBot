"""Shared, lazy country catalogue for WCA consumers."""

from threading import Lock
from time import monotonic

import requests


COUNTRIES_API = "https://www.worldcubeassociation.org/api/v0/countries"
c_data = []
COUNTRIES_DICT = {}
_countries_lock = Lock()
_countries_retry_at = 0.0


def load_countries():
    """Populate the shared country list on demand; call off the event loop."""
    global _countries_retry_at
    with _countries_lock:
        if c_data or monotonic() < _countries_retry_at:
            return bool(c_data)
        try:
            response = requests.get(COUNTRIES_API, timeout=8)
            response.raise_for_status()
            rows = response.json()
            if not isinstance(rows, list) or not rows or any(
                not isinstance(row, dict)
                or any(
                    not isinstance(row.get(key), str) or not row[key].strip()
                    for key in ("id", "iso2", "name")
                )
                for row in rows
            ):
                raise ValueError("unexpected WCA countries response")
        except (requests.RequestException, ValueError) as exc:
            _countries_retry_at = monotonic() + 60
            print(f"[WARN] WCA country list unavailable: {exc}")
            return False

        COUNTRIES_DICT.update({row["iso2"]: row["name"] for row in rows})
        c_data.extend(rows)
        return True
