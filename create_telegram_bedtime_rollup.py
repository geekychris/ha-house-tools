#!/usr/bin/env python3
"""
Create / overwrite the "bedtime rollup" scheduled Telegram summary.

----------------------------------------------------------------------------
WHAT THIS DOES
----------------------------------------------------------------------------

At ROLLUP_HOUR (default 21:00 local) sends an unconditional Telegram
message summarizing today's stats. Runs every day, so you get quiet
ambient awareness without having to type /status every evening.

Reply format:

    Today's rollup

    Solar yield   57.9 kWh
    Load          31.2 kWh
    Battery now   96%
    Water used    142 gal
    Tank depth    4.15 ft (~1453 gal)

Different from /status: shorter, focused on daily totals, and PUSHED
to Telegram automatically rather than pulled by command.

A tomorrow-forecast section was intentionally omitted -- see
docs/WEATHER.md for the rationale (openmeteo.py is not deployed in
this install; the weather subsystem is documented as opt-in).

----------------------------------------------------------------------------
TUNING
----------------------------------------------------------------------------

  ROLLUP_HOUR   = "21:00:00"   # local time

To disable temporarily, toggle the automation from HA's Automations
UI (`automation.telegram_bedtime_rollup`) or delete the automation.

----------------------------------------------------------------------------
USAGE
----------------------------------------------------------------------------

    HA_URL=http://homeassistant.local:8123 \\
    HA_TOKEN=eyJhbG... \\
    [TELEGRAM_NOTIFY_ENTITY=notify.<your-entity>] \\
    python3 create_telegram_bedtime_rollup.py

Idempotent: re-runs overwrite at the stable AUTOMATION_ID.
"""

import json
import os
import pathlib
import sys
import urllib.error
import urllib.request


HA_URL = os.environ.get("HA_URL", "http://homeassistant.local:8123").rstrip("/")
HA_TOKEN = os.environ.get("HA_TOKEN")

AUTOMATION_ID = "telegram_bedtime_rollup"

TELEGRAM_NOTIFY_ENTITY = os.environ.get(
    "TELEGRAM_NOTIFY_ENTITY",
    "notify.living_room_homeassistantxyz11_chris_collins",
)

INVERTER = "sensor.sna_us_15k_53562j0683"
S_SOC = f"{INVERTER}_state_of_charge"
S_YIELD_TODAY = f"{INVERTER}_yield"
S_LOAD_TODAY = f"{INVERTER}_load_energy"

WATER_DEPTH = "sensor.water_depth_sensor_distance"
WATER_GAL_PER_FOOT = 350
WATER_USED_TODAY = "sensor.north_wall_easy_mini_water_used_today"

ROLLUP_HOUR = "21:00:00"


REPLY_TEMPLATE = f"""\
Today's rollup

Solar yield   {{{{ states('{S_YIELD_TODAY}') | float(0) | round(1) }}}} kWh
Load          {{{{ states('{S_LOAD_TODAY}') | float(0) | round(1) }}}} kWh
Battery now   {{{{ states('{S_SOC}') | float(0) | round(0) | int }}}}%
Water used    {{{{ states('{WATER_USED_TODAY}') | float(0) | round(0) | int }}}} gal
Tank depth    {{{{ states('{WATER_DEPTH}') | float(0) | round(2) }}}} ft \
(~{{{{ (states('{WATER_DEPTH}') | float(0) * {WATER_GAL_PER_FOOT}) | round(0) | int }}}} gal)"""


AUTOMATION_CONFIG = {
    "alias": "Telegram bedtime rollup",
    "description": (
        f"Daily push at {ROLLUP_HOUR} local: today's solar / load / SoC / "
        f"water totals. Managed by create_telegram_bedtime_rollup.py."
    ),
    "mode": "single",
    "triggers": [
        {"trigger": "time", "at": ROLLUP_HOUR}
    ],
    "actions": [
        {
            "action": "notify.send_message",
            "target": {"entity_id": TELEGRAM_NOTIFY_ENTITY},
            "data": {"message": REPLY_TEMPLATE},
        },
    ],
}


def _load_token() -> str:
    if HA_TOKEN:
        return HA_TOKEN
    fallback = pathlib.Path(__file__).resolve().parent / "token.txt"
    if fallback.is_file():
        return fallback.read_text().strip()
    sys.exit("HA_TOKEN env var (or token.txt sibling file) is required.")


def save_automation() -> None:
    token = _load_token()
    url = f"{HA_URL}/api/config/automation/config/{AUTOMATION_ID}"
    print(f"Saving automation '{AUTOMATION_ID}' to {url} ...")
    req = urllib.request.Request(
        url,
        data=json.dumps(AUTOMATION_CONFIG).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            print(f"OK: {resp.read().decode('utf-8')}")
    except urllib.error.HTTPError as e:
        sys.exit(f"HTTP {e.code}: {e.read().decode('utf-8', errors='replace')}")


if __name__ == "__main__":
    save_automation()
