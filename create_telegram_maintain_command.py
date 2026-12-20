#!/usr/bin/env python3
"""
Create / overwrite the "/maintain" Telegram command automation.

Toggles the input_boolean.smart_ac_maintain_mode helper. See
setup_smart_ac_modes.py (which creates the helper) and smart_ac.py's
effective_params() (which reads it and switches to the SoC-gated
solar-first behaviour when it's on).

Grammar:
    /maintain                -- show current state
    /maintain status         -- same as bare
    /maintain on             -- enable maintain mode
    /maintain off            -- disable maintain mode

Maintain mode only takes effect when house_occupied=off (you're away).
When house_occupied=on, occupied-mode wins and maintain has no effect.
"""

import json
import os
import pathlib
import sys
import urllib.error
import urllib.request


HA_URL = os.environ.get("HA_URL", "http://homeassistant.local:8123").rstrip("/")
HA_TOKEN = os.environ.get("HA_TOKEN")

AUTOMATION_ID = "telegram_maintain_command"
TELEGRAM_NOTIFY_ENTITY = os.environ.get(
    "TELEGRAM_NOTIFY_ENTITY",
    "notify.living_room_homeassistantxyz11_chris_collins",
)
INPUT_BOOLEAN = "input_boolean.smart_ac_maintain_mode"

ARG0 = "{{ (trigger.event.data.args[0] | lower) if trigger.event.data.args else '' }}"

REPLY_USAGE = (
    "Usage:\n"
    "  /maintain on         -- enable maintain mode (cool when solar allows,\n"
    "                          SoC-gated evening/night baselines)\n"
    "  /maintain off        -- disable\n"
    "  /maintain            -- show current state\n"
    "Only active when house_occupied=off."
)

REPLY_STATUS = (
    "Maintain mode: {{ states('" + INPUT_BOOLEAN + "') }}"
    "\nOccupied: {{ states('input_boolean.house_occupied') }}"
    "\n(maintain only fires when occupied is 'off')"
)

REPLY_ON = "Maintain mode ON. Cool when solar allows; SoC-gated evening/night baselines."
REPLY_OFF = "Maintain mode OFF. Falling back to whichever unoccupied/occupied rules apply."


AUTOMATION_CONFIG = {
    "alias": "Telegram /maintain command",
    "description": (
        f"Telegram /maintain -- toggle {INPUT_BOOLEAN}. "
        "Managed by create_telegram_maintain_command.py."
    ),
    "mode": "single",
    "triggers": [
        {
            "trigger": "event",
            "event_type": "telegram_command",
            "event_data": {"command": "/maintain"},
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
