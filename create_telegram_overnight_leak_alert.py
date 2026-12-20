#!/usr/bin/env python3
"""
Create / overwrite the "overnight water use" leak-sniff alert.

----------------------------------------------------------------------------
WHAT THIS DOES
----------------------------------------------------------------------------

Sends a Telegram alert when the pump runs at all between OVERNIGHT_START
and OVERNIGHT_END (default 02:00-05:00 local). During those hours the
household should be asleep and no water should flow. Any pump activity
during the quiet window suggests:

  - A slow toilet flapper leaking into the bowl
  - An outdoor tap left dripping
  - A pipe leak
  - Rare but possible: someone up in the night (false positive)

Complements `create_telegram_pump_runtime_alert.py` which catches the
"20+ min continuous run" case. This one catches the opposite --
short-but-repeated cycles during off-hours -- by triggering on any
sustained pump draw within the window.

Fires once per night: `mode: single` + `max_exceeded: silent`. The
window ends at OVERNIGHT_END so it can re-arm the following night.

----------------------------------------------------------------------------
TUNING
----------------------------------------------------------------------------

  ALERT_POWER_MIN_W = 30     # match pump-runtime alert threshold
  SUSTAINED_SEC     = 30     # filter transient blips (voltage sags etc.)
  OVERNIGHT_START   = "02:00:00"
  OVERNIGHT_END     = "05:00:00"

Narrow the window if you get up early (say 04:30 end); widen it if
you'd like to catch late-night patio-tap leaks (00:00-06:00). The
window boundaries are compared using HA's local timezone.

----------------------------------------------------------------------------
USAGE
----------------------------------------------------------------------------

    HA_URL=http://homeassistant.local:8123 \\
    HA_TOKEN=eyJhbG... \\
    [TELEGRAM_NOTIFY_ENTITY=notify.<your-entity>] \\
    [PUMP_SLUG=esyminiv2_rhjl6] \\
    python3 create_telegram_overnight_leak_alert.py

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

AUTOMATION_ID = "telegram_overnight_leak_alert"

TELEGRAM_NOTIFY_ENTITY = os.environ.get(
    "TELEGRAM_NOTIFY_ENTITY",
    "notify.living_room_homeassistantxyz11_chris_collins",
)

PUMP_SLUG = os.environ.get("PUMP_SLUG", "esyminiv2_rhjl6")

PUMP_POWER = os.environ.get(
    "PUMP_POWER_ENTITY", f"sensor.{PUMP_SLUG}_po_outputpower"
)
PUMP_FLOW = os.environ.get(
    "PUMP_FLOW_ENTITY", f"sensor.{PUMP_SLUG}_vf_flowgall"
)

ALERT_POWER_MIN_W = 30
SUSTAINED_SEC = 30
OVERNIGHT_START = "02:00:00"
OVERNIGHT_END = "05:00:00"


MESSAGE_TEMPLATE = f"""\
[ALERT] Overnight water activity

Pump was drawing power during quiet hours \
({OVERNIGHT_START.split(':', 1)[0]}:00 - {OVERNIGHT_END.split(':', 1)[0]}:00 local).

Power now:  {{{{ states('{PUMP_POWER}') | float(0) | round(0) | int }}}} W
Flow now:   {{{{ states('{PUMP_FLOW}') }}}} gal/min

Common causes:
  - Toilet flapper leaking (check all toilets — food-color test)
  - Outdoor / patio tap dripping
  - Slab or pipe leak

If someone was up for water, ignore. Otherwise investigate before \
the next overnight."""


AUTOMATION_CONFIG = {
    "alias": "Telegram overnight water/leak alert",
    "description": (
        f"Alert when pump power > {ALERT_POWER_MIN_W} W for {SUSTAINED_SEC} s "
        f"during {OVERNIGHT_START}-{OVERNIGHT_END} (leak / open tap / running "
        f"toilet). Managed by create_telegram_overnight_leak_alert.py."
    ),
    "mode": "single",
    "max_exceeded": "silent",
    "triggers": [
        {
            "trigger": "numeric_state",
            "entity_id": PUMP_POWER,
            "above": ALERT_POWER_MIN_W,
            "for": {"seconds": SUSTAINED_SEC},
        }
    ],
    "conditions": [
        {
            "condition": "time",
            "after": OVERNIGHT_START,
            "before": OVERNIGHT_END,
        }
    ],
    "actions": [
        {
            "action": "notify.send_message",
            "target": {"entity_id": TELEGRAM_NOTIFY_ENTITY},
            "data": {"message": MESSAGE_TEMPLATE},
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
