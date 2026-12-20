#!/usr/bin/env python3
"""
Create / overwrite the "/target" Telegram command automation.

----------------------------------------------------------------------------
WHAT THIS DOES
----------------------------------------------------------------------------

Reads and writes the per-room comfort target sliders
(input_number.comfort_target_<room>) that the smart_ac scheduler
consults when deciding whether a room needs cooling.

Grammar:
    /target                            -- show every room's current target
    /target status                     -- same
    /target <room> <F>                 -- set that room's target
    /target all <F>                    -- set every room's target

Examples:
    /target                       ->  Show current targets for every room
    /target master 78             ->  Change master's target from 83F to 78F
    /target kyle 85               ->  Warm kyle's target to 85F
    /target all 78                ->  Reset every room to 78F

Downstream (see smart_ac.py): a room's `_room_target()` prefers
input_number.comfort_target_<room> when set, then falls back to
cfg['comfort_target_for_room'][room], then to cfg['comfort_target_f'].
The scheduler picks the target up on its next 5-min tick -- no
restart needed.

----------------------------------------------------------------------------
BOUNDS
----------------------------------------------------------------------------

The input_number helpers are configured 68F..90F (see
setup_comfort_target_helpers.py). This command validates against the
same range and refuses out-of-range values.

----------------------------------------------------------------------------
USAGE
----------------------------------------------------------------------------

    HA_URL=http://homeassistant.local:8123 \\
    HA_TOKEN=eyJhbG... \\
    [TELEGRAM_NOTIFY_ENTITY=notify.<your-entity>] \\
    python3 create_telegram_target_command.py

Idempotent: stable AUTOMATION_ID overwrites in place. Also run
`set_telegram_bot_commands.py` after to expose /target in autocomplete.
"""

import json
import os
import pathlib
import sys
import urllib.error
import urllib.request


HA_URL = os.environ.get("HA_URL", "http://homeassistant.local:8123").rstrip("/")
HA_TOKEN = os.environ.get("HA_TOKEN")

AUTOMATION_ID = "telegram_target_command"

TELEGRAM_NOTIFY_ENTITY = os.environ.get(
    "TELEGRAM_NOTIFY_ENTITY",
    "notify.living_room_homeassistantxyz11_chris_collins",
)

# Rooms with input_number.comfort_target_<room> sliders. Must match
# DEFAULTS in setup_comfort_target_helpers.py.
ROOMS = ["living", "dining", "office", "master", "kyle", "guest"]
ROOMS_LITERAL = "[" + ", ".join(f"'{r}'" for r in ROOMS) + "]"
ALL_ENTITY_IDS = [f"input_number.comfort_target_{r}" for r in ROOMS]

MIN_F = 68
MAX_F = 90


ARG1 = "{{ (trigger.event.data.args[0] | lower) if trigger.event.data.args else '' }}"
ARG2 = "{{ trigger.event.data.args[1] if (trigger.event.data.args | count) > 1 else '' }}"


REPLY_STATUS = f"""\
Comfort targets
{{% for r in {ROOMS_LITERAL} %}}  {{{{ r }}}}: {{{{ states('input_number.comfort_target_' ~ r) | float(0) | round(0) | int }}}}F
{{% endfor %}}
Change with: /target <room> <F>  or  /target all <F>
Rooms: {", ".join(ROOMS)}
Range: {MIN_F}-{MAX_F}F"""


REPLY_USAGE = (
    "Usage:\n"
    "  /target                    -- show every room\n"
    "  /target <room> <F>         -- set that room's target\n"
    "  /target all <F>            -- set every room's target\n"
    f"\nRooms: {', '.join(ROOMS)}\n"
    f"Range: {MIN_F}-{MAX_F}F"
)


REPLY_OUT_OF_RANGE = (
    f"Value out of range. Comfort targets must be between "
    f"{MIN_F}F and {MAX_F}F."
)


AUTOMATION_CONFIG = {
    "alias": "Telegram /target command",
    "description": (
        "Show / set per-room comfort targets that the smart_ac scheduler "
        "uses via input_number.comfort_target_<room>. Managed by "
        "create_telegram_target_command.py."
    ),
    "mode": "queued",
    "max": 5,
    "triggers": [
        {
            "trigger": "event",
            "event_type": "telegram_command",
            "event_data": {"command": "/target"},
        }
    ],
    "variables": {
        "arg1": ARG1,
        "arg2": ARG2,
    },
    "actions": [
        {
            "choose": [
                # /target or /target status -- show current values
                {
                    "conditions": [
                        {"condition": "template",
                         "value_template": "{{ arg1 in ('', 'status') }}"}
                    ],
                    "sequence": [
                        {
                            "action": "notify.send_message",
                            "target": {"entity_id": TELEGRAM_NOTIFY_ENTITY},
                            "data": {"message": REPLY_STATUS},
                        }
                    ],
                },
                # Bad room name for a two-arg command
                {
                    "conditions": [
                        {"condition": "template",
                         "value_template": (
                             "{{ arg1 not in " + ROOMS_LITERAL +
                             " and arg1 != 'all' }}"
                         )}
                    ],
                    "sequence": [
                        {
                            "action": "notify.send_message",
                            "target": {"entity_id": TELEGRAM_NOTIFY_ENTITY},
                            "data": {"message": REPLY_USAGE},
                        }
                    ],
                },
                # Out-of-range value
                {
                    "conditions": [
                        {"condition": "template",
                         "value_template": (
                             "{{ (arg2 | float(0)) < " + str(MIN_F) +
                             " or (arg2 | float(0)) > " + str(MAX_F) +
                             " }}"
                         )}
                    ],
                    "sequence": [
                        {
                            "action": "notify.send_message",
                            "target": {"entity_id": TELEGRAM_NOTIFY_ENTITY},
                            "data": {"message": REPLY_OUT_OF_RANGE},
                        }
                    ],
                },
                # /target all <F>
                {
                    "conditions": [
                        {"condition": "template",
                         "value_template": "{{ arg1 == 'all' }}"}
                    ],
                    "sequence": [
                        {
                            "action": "input_number.set_value",
                            "target": {"entity_id": ALL_ENTITY_IDS},
                            "data": {"value": "{{ arg2 | float }}"},
                        },
                        {
                            "action": "notify.send_message",
                            "target": {"entity_id": TELEGRAM_NOTIFY_ENTITY},
                            "data": {"message": (
                                "All rooms set to {{ arg2 }}F: "
                                f"{', '.join(ROOMS)}."
                            )},
                        },
                    ],
                },
                # /target <room> <F>
                {
                    "conditions": [
                        {"condition": "template",
                         "value_template": (
                             "{{ arg1 in " + ROOMS_LITERAL + " }}"
                         )}
                    ],
                    "sequence": [
                        {
                            "action": "input_number.set_value",
                            "target": {
                                "entity_id": "input_number.comfort_target_{{ arg1 }}"
                            },
                            "data": {"value": "{{ arg2 | float }}"},
                        },
                        {
                            "action": "notify.send_message",
                            "target": {"entity_id": TELEGRAM_NOTIFY_ENTITY},
                            "data": {"message": (
                                "{{ arg1 | capitalize }} target set to {{ arg2 }}F."
                            )},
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
