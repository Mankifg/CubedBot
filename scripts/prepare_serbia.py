"""Prepare a one-time Serbian guild setup for manual review. No database access."""

import argparse
import json
from pathlib import Path

from scripts.migrate_record_slots import baseline_deliveries, official_row_to_record
from src.record_slots import empty_record_slots, seed_record
from src.wca_official_records import SERBIA_REQUIRED_RECORDS, fetch_official_record_rows


ROOT = Path(__file__).resolve().parents[1]


def serbian_slots(rows):
    slots = {
        key: entries for key, entries in empty_record_slots(("RS",)).items()
        if key.startswith("NR:RS:")
    }
    target = {"key": "rs", "countries": ["RS"]}
    for row in rows:
        record = official_row_to_record(row, "NR", {"Serbia": "RS"})
        if not record or row["country_id"] != "Serbia":
            raise ValueError("Invalid Serbian record")
        seed_record(
            slots, record, source="wca_official", current=True,
            deliveries=baseline_deliveries(record, [target], "wca_official"),
        )
    if not all(slots[f"NR:RS:{event}:{kind}"] for event, kind in SERBIA_REQUIRED_RECORDS):
        raise ValueError("Incomplete Serbian records")
    return slots


def setup_sql(rows, guild_id, records_channel, userfinder_channel):
    config = {
        "guild_id": str(guild_id), "records_channel": str(records_channel),
        "userfinder_channel": str(userfinder_channel),
    }
    if not all(value.isascii() and value.isdecimal() and not value.startswith("0") and int(value) < 2**64
               for value in config.values()):
        raise ValueError("Expected three Discord snowflake IDs")
    if config["guild_id"] in (config["records_channel"], config["userfinder_channel"]):
        raise ValueError("A channel ID cannot be the guild ID")
    # Keep names inside the JSON even if they contain dollar quotes.
    seed = json.dumps(serbian_slots(rows), ensure_ascii=False, separators=(",", ":"))
    seed = seed.replace("$", r"\u0024")
    return f"""-- One transaction. Abort on an existing setup or conflicting history.
do $setup$
declare
  config jsonb := $json${json.dumps(config)}$json$;
  seed jsonb := $json${seed}$json$;
  guilds jsonb;
  history jsonb;
begin
  select data into strict history from public.vars where id = 4 for update;
  select data into strict guilds from public.vars where id = 8 for update;
  if jsonb_typeof(guilds) is distinct from 'object'
     or guilds ? 'serbia'
     or config->>'guild_id' in (guilds->>'primary_guild_id', guilds->>'croatian_guild_id') then
    raise exception 'Missing or conflicting guild configuration';
  end if;
  if history->'record_storage_version' is distinct from '2'::jsonb
     or jsonb_typeof(history->'record_slots') is distinct from 'object'
     or history->'record_slots' ?| array(select jsonb_object_keys(seed))
     or history->'records_pending' ? 'rs' then
    raise exception 'Expected v2 history without Serbian slots or pending entries';
  end if;
  update public.vars set data = jsonb_set(data, '{{record_slots}}',
      (data->'record_slots') || seed) where id = 4;
  update public.vars set data = jsonb_set(data, '{{serbia}}', config) where id = 8;
end
$setup$;
"""


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("guild_id")
    parser.add_argument("records_channel")
    parser.add_argument("userfinder_channel")
    args = parser.parse_args()
    rows = fetch_official_record_rows("Serbia")
    sql = setup_sql(rows, args.guild_id, args.records_channel, args.userfinder_channel)
    directory = ROOT / "local-logs"
    if directory.resolve() != directory:
        raise ValueError("Expected a project-local output directory")
    directory.mkdir(exist_ok=True)
    path = directory / "serbia-setup.sql"
    with path.open("x", encoding="utf-8") as output:
        output.write(sql)
    print(f"Prepared {len(rows)} Serbian records for review in {path}")


if __name__ == "__main__":
    main()
