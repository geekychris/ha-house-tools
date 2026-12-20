#!/usr/bin/env python3
"""
Create / overwrite the "water leak detected" alert.

----------------------------------------------------------------------------
WHAT THIS DOES
----------------------------------------------------------------------------

Fires the moment any HA leak / moisture sensor transitions from dry
(off) to wet (on). Sends:

  - A Telegram message identifying which sensor fired and when.
  - A short TTS via rest_command.pi_sf_say so anyone in earshot of the
    living-room speaker hears it immediately.

Runs in parallel mode so simultaneous leaks in multiple spots each
generate their own alert (a burst pipe can trigger several sensors at
once). Each firing is independent -- one sensor going dry again
doesn't suppress alerts for the others.

----------------------------------------------------------------------------
SENSORS COVERED (SF install)
----------------------------------------------------------------------------

Discovered via HA's /api/states with device_class == 'moisture':

  binary_sensor.kitchen_water     -- Kitchen water
  binary_sensor.water_leak        -- Water leak (bathroom?)
  binary_sensor.water_leak_2      -- Water leak (second location)
  binary_sensor.leak_detector     -- Leak detector

If you add or remove leak sensors, edit LEAK_SENSORS below and re-run.
The friendly name in the alert message is picked up from HA at trigger
time, so renaming a sensor in HA's UI is enough -- no need to touch
this script.

----------------------------------------------------------------------------
USAGE
----------------------------------------------------------------------------

    HA_URL=http://homeassistant.local:8123 \\
    HA_TOKEN=eyJhbG... \\
    [TELEGRAM_NOTIFY_ENTITY=notify.<your-entity>] \\
    python3 create_telegram_water_leak_alert.py

Idempotent: stable AUTOMATION_ID overwrites in place.
"""

import json
import os
import pathlib
import sys
import urllib.error
import urllib.request


HA_URL = os.environ.get("HA_URL", "http://homeassistant.local:8123").rstrip("/")
HA_TOKEN = os.environ.get("HA_TOKEN")

AUTOMATION_ID = "telegram_water_leak_alert"

TELEGRAM_NOTIFY_ENTITY = os.environ.get(
    "TELEGRAM_NOTIFY_ENTITY",
    "notify.living_room_homeassistantxyz11_chris_collins",
)

LEAK_SENSORS = [
    "binary_sensor.kitchen_water",
    "binary_sensor.water_leak",
    "binary_sensor.water_leak_2",
    "binary_sensor.leak_detector",
]


MESSAGE_TEMPLATE = (
    "[LEAK] Water detected!\n\n"
    "Sensor:  {{ trigger.to_state.attributes.friendly_name or trigger.entity_id }}\n"
    "Entity:  {{ trigger.entity_id }}\n"
    "Time:    {{ now().strftime('%H:%M:%S') }}\n\n"
    "Investigate immediately -- close the shutoff if the source is "
    "an active leak. Use /pump off to stop the whole house supply."
)


AUTOMATION_CONFIG = {
    "alias": "Telegram water leak alert",
    "description": (
        "Alert when any moisture / leak sensor transitions to wet. "
        "Fires Telegram + pi-sf TTS in parallel so simultaneous leaks "
        "in multiple spots all get flagged. Managed by "
        "create_telegram_water_leak_alert.py."
    ),
    "mode": "parallel",
    "max": 10,
    "triggers": [
        {
            "trigger": "state",
            "entity_id": LEAK_SENSORS,
            "from": "off",
            "to": "on",
        }
    ],
    "actions": [
        {
            "action": "notify.send_message",
            "target": {"entity_id": TELEGRAM_NOTIFY_ENTITY},
            "data": {"message": MESSAGE_TEMPLATE},
        },
        {
            "action": "rest_command.pi_sf_say",
            "data": {
                "message": (
                    "Alert! Water leak detected at "
                    "{{ trigger.to_state.attributes.friendly_name or trigger.entity_id }}. "
                    "Check immediately."
                )
            },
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
