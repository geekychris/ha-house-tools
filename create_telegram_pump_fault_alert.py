#!/usr/bin/env python3
"""
Create / overwrite the "DAB pump fault" alert.

----------------------------------------------------------------------------
WHAT THIS DOES
----------------------------------------------------------------------------

Sends a Telegram alert when the DAB e.symini pump's fault counter
goes above 0. The pump has a "faultpumpsnumber" sensor exposing the
number of currently-active faults; the /pump command shows it but
only if you ask, so silent faults go unnoticed until someone tries
the shower and there's no water.

Fires once per fault event: `mode: single` + `max_exceeded: silent`.
Cleared automatically once the fault clears (either via /pump reset
or by fixing the underlying issue).

The 2-minute `for:` filters startup transients (the pump briefly
reports faults during boot as it settles).

----------------------------------------------------------------------------
TUNING
----------------------------------------------------------------------------

  SUSTAINED_MIN = 2   # ignores boot-up transients

Sub-2-min faults are almost always spurious; if you're getting them
regularly the pump firmware may need updating (contact DAB).

----------------------------------------------------------------------------
USAGE
----------------------------------------------------------------------------

    HA_URL=http://homeassistant.local:8123 \\
    HA_TOKEN=eyJhbG... \\
    [TELEGRAM_NOTIFY_ENTITY=notify.<your-entity>] \\
    [PUMP_SLUG=esyminiv2_rhjl6] \\
    python3 create_telegram_pump_fault_alert.py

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

AUTOMATION_ID = "telegram_pump_fault_alert"

TELEGRAM_NOTIFY_ENTITY = os.environ.get(
    "TELEGRAM_NOTIFY_ENTITY",
    "notify.living_room_homeassistantxyz11_chris_collins",
)

PUMP_SLUG = os.environ.get("PUMP_SLUG", "esyminiv2_rhjl6")

PUMP_FAULTS = os.environ.get(
    "PUMP_FAULTS_ENTITY", f"sensor.{PUMP_SLUG}_faultpumpsnumber"
)
PUMP_STATUS = os.environ.get(
    "PUMP_STATUS_ENTITY", f"sensor.{PUMP_SLUG}_pumpstatus"
)
PUMP_SYSTEM = os.environ.get(
    "PUMP_SYSTEM_ENTITY", f"sensor.{PUMP_SLUG}_systemstatus"
)

SUSTAINED_MIN = 2


MESSAGE_TEMPLATE = f"""\
[ALERT] Water pump reporting fault

Faults active: {{{{ states('{PUMP_FAULTS}') }}}}
Pump status:   {{{{ states('{PUMP_STATUS}') }}}}
System status: {{{{ states('{PUMP_SYSTEM}') }}}}

Use /pump to see full state. Try /pump reset to clear the fault \
once the underlying issue is fixed."""


AUTOMATION_CONFIG = {
    "alias": "Telegram pump fault alert",
    "description": (
        f"Alert when {PUMP_FAULTS} rises above 0 for {SUSTAINED_MIN} min. "
        f"Managed by create_telegram_pump_fault_alert.py."
    ),
    "mode": "single",
    "max_exceeded": "silent",
    "triggers": [
        {
            "trigger": "numeric_state",
            "entity_id": PUMP_FAULTS,
            "above": 0,
            "for": {"minutes": SUSTAINED_MIN},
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
                    "Alert: water pump is reporting a fault. Check telegram "
                    "for details."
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
