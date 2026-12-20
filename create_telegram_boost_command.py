#!/usr/bin/env python3
"""
Create / overwrite the "/boost" Telegram command automation.

Toggles the input_boolean.smart_ac_boost_mode helper. See
setup_smart_ac_modes.py (which creates the helper) and smart_ac.py's
boost_conditions_met() (which reads it as part of the entry gate).

Grammar:
    /boost                   -- show current state
    /boost status            -- same as bare
    /boost on                -- ARM boost mode (still gated on soc/time/pv/weather)
    /boost off               -- disarm

Boost is only ARMED by the toggle; whether it's actually ACTIVE depends
on all the other conditions (SoC=100%, in sun window, today's peak PV
above threshold, weather clear, no back-off active). Check the
smart_ac_status sensor's boost_active + boost_reason attributes to see
whether it's currently firing and why not.
"""

import json
import os
import pathlib
import sys
import urllib.error
import urllib.request


HA_URL = os.environ.get("HA_URL", "http://homeassistant.local:8123").rstrip("/")
HA_TOKEN = os.environ.get("HA_TOKEN")

AUTOMATION_ID = "telegram_boost_command"
TELEGRAM_NOTIFY_ENTITY = os.environ.get(
    "TELEGRAM_NOTIFY_ENTITY",
    "notify.living_room_homeassistantxyz11_chris_collins",
)
INPUT_BOOLEAN = "input_boolean.smart_ac_boost_mode"
STATUS_SENSOR = "sensor.smart_ac_status"

ARG0 = "{{ (trigger.event.data.args[0] | lower) if trigger.event.data.args else '' }}"

REPLY_USAGE = (
    "Usage:\n"
    "  /boost on      -- ARM boost (raises max ACs during peak sun)\n"
    "  /boost off     -- disarm\n"
    "  /boost         -- show armed + active status + reason"
)

REPLY_STATUS = (
    "Boost:"
    "\n  armed  = {{ states('" + INPUT_BOOLEAN + "') }}"
    "\n  active = {{ state_attr('" + STATUS_SENSOR + "', 'boost_active') }}"
    "\n  reason = {{ state_attr('" + STATUS_SENSOR + "', 'boost_reason') }}"
    "\n  today peak PV = {{ state_attr('" + STATUS_SENSOR + "', 'today_peak_pv_w') }} W"
    "\n  weather = {{ state_attr('" + STATUS_SENSOR + "', 'weather_condition') }}"
)

REPLY_ON = (
    "Boost ARMED. It will engage when: SoC=100% AND in sun window AND "
    "today's peak PV proven strong AND weather clear. Check /boost or the "
    "smart_ac_status sensor's boost_active attribute."
)
REPLY_OFF = "Boost disarmed. Cap returns to maintain_max_acs_total."


AUTOMATION_CONFIG = {
    "alias": "Telegram /boost command",
    "description": (
        f"Telegram /boost -- toggle {INPUT_BOOLEAN}. "
        "Managed by create_telegram_boost_command.py."
    ),
    "mode": "single",
    "triggers": [
        {
            "trigger": "event",
            "event_type": "telegram_command",
            "event_data": {"command": "/boost"},
        }
    ],
    "variables": {
        "arg0": ARG0,
    },
    "actions": [
        {
            "choose": [
                {
                    "conditions": [
                        {"condition": "template",
                         "value_template": "{{ arg0 in ('', 'status') }}"}
                    ],
                    "sequence": [
                        {
                            "action": "notify.send_message",
                            "target": {"entity_id": TELEGRAM_NOTIFY_ENTITY},
                            "data": {"message": REPLY_STATUS},
                        }
                    ],
                },
                {
                    "conditions": [
                        {"condition": "template",
                         "value_template": "{{ arg0 == 'on' }}"}
                    ],
                    "sequence": [
                        {
                            "action": "input_boolean.turn_on",
                            "target": {"entity_id": INPUT_BOOLEAN},
                        },
                        {
                            "action": "notify.send_message",
                            "target": {"entity_id": TELEGRAM_NOTIFY_ENTITY},
                            "data": {"message": REPLY_ON},
                        },
                    ],
                },
                {
                    "conditions": [
                        {"condition": "template",
                         "value_template": "{{ arg0 == 'off' }}"}
                    ],
                    "sequence": [
                        {
                            "action": "input_boolean.turn_off",
                            "target": {"entity_id": INPUT_BOOLEAN},
                        },
                        {
                            "action": "notify.send_message",
                            "target": {"entity_id": TELEGRAM_NOTIFY_ENTITY},
                            "data": {"message": REPLY_OFF},
                        },
                    ],
                },
            ],
            "default": [
                {
                    "action": "notify.send_message",
                    "target": {"entity_id": TELEGRAM_NOTIFY_ENTITY},
                    "data": {"message": REPLY_USAGE},
                }
            ],
        }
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
