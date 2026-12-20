#!/usr/bin/env python3
"""
Create a "water used today" utility_meter helper on the pump flow counter.

----------------------------------------------------------------------------
WHAT THIS DOES
----------------------------------------------------------------------------

The DAB e.symini exposes a lifetime cumulative flow sensor
(`sensor.esyminiv2_rhjl6_fct_total_delivered_flow_gall`, state_class
`total_increasing`) but no per-day counter. To answer "how much water
did we use today / yesterday" in the /status Telegram command we
need HA's `utility_meter` integration to slice the lifetime counter
into daily buckets.

This creates one config-flow entry:
  - "Water used today"  -- cycle=daily, source=<pump lifetime flow>
    -> entity_id: sensor.water_used_today

The utility_meter's `last_period` attribute gives yesterday's total,
so the /status command reads both from a single entity.

`periodically_resetting=false` because the source counter is monotonic
lifetime (never resets on its own). `delta_values=false` because the
source reports totals, not incremental deltas.

Weekly / monthly aren't created here -- the pump's own
`actual_period_flow_counter_gall` already exposes month-to-date and
the /pump command reports it.

----------------------------------------------------------------------------
USAGE
----------------------------------------------------------------------------

    HA_URL=http://homeassistant.local:8123 \\
    HA_TOKEN=eyJhbG... \\
    [PUMP_FLOW_TOTAL_ENTITY=sensor.esyminiv2_rhjl6_fct_total_delivered_flow_gall] \\
    python3 setup_pump_utility_meters.py

Idempotent: checks existing utility_meter helpers by title and skips
creation if the same title already exists. Safe to re-run.

Note: on first creation the meter starts accumulating from now, so
`last_period` (= yesterday) will be blank/unknown until the next
daily rollover at midnight local time.
"""

import json
import os
import pathlib
import sys
import urllib.error
import urllib.request


HA_URL = os.environ.get("HA_URL", "http://homeassistant.local:8123").rstrip("/")
HA_TOKEN = os.environ.get("HA_TOKEN")

SOURCE_SENSOR = os.environ.get(
    "PUMP_FLOW_TOTAL_ENTITY",
    "sensor.esyminiv2_rhjl6_fct_total_delivered_flow_gall",
)

METERS = [
    {"name": "Water used today", "cycle": "daily"},
]


def _load_token() -> str:
    if HA_TOKEN:
        return HA_TOKEN
    fallback = pathlib.Path(__file__).resolve().parent / "token.txt"
    if fallback.is_file():
        return fallback.read_text().strip()
    sys.exit("HA_TOKEN env var (or token.txt sibling file) is required.")


def _req(method: str, path: str, body: dict | None = None) -> dict:
    token = _load_token()
    req = urllib.request.Request(
        f"{HA_URL}{path}",
        data=json.dumps(body).encode("utf-8") if body is not None else None,
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
        method=method,
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            raw = resp.read().decode("utf-8")
            return json.loads(raw) if raw else {}
    except urllib.error.HTTPError as e:
        sys.exit(f"HTTP {e.code} on {method} {path}: {e.read().decode('utf-8', errors='replace')}")


def existing_titles() -> set[str]:
    entries = _req("GET", "/api/config/config_entries/entry?domain=utility_meter")
    return {e.get("title", "") for e in entries}


def create_meter(name: str, cycle: str) -> None:
    existing = existing_titles()
    if name in existing:
        print(f"Skip: '{name}' already exists.")
        return
    print(f"Create: '{name}' (cycle={cycle}, source={SOURCE_SENSOR}) ...")
    flow = _req(
        "POST",
        "/api/config/config_entries/flow",
        {"handler": "utility_meter", "show_advanced_options": False},
    )
    flow_id = flow["flow_id"]
    flow = _req(
        "POST",
        f"/api/config/config_entries/flow/{flow_id}",
        {
            "name": name,
            "source": SOURCE_SENSOR,
            "cycle": cycle,
            "offset": 0,
            "tariffs": [],
            "net_consumption": False,
            "delta_values": False,
            # Source is a monotonic lifetime counter, never resets on its own.
            "periodically_resetting": False,
            "always_available": True,
        },
    )
    if flow.get("type") != "create_entry":
        sys.exit(f"Flow ended unexpectedly for '{name}': {flow}")
    print(f"  Created entry_id={flow['result']['entry_id']}")


if __name__ == "__main__":
    for m in METERS:
        create_meter(m["name"], m["cycle"])
    print()
    print("Done. The new entity should appear as sensor.water_used_today")
    print("within a few seconds; check /api/states or Developer Tools > States.")
