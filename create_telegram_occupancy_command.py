#!/usr/bin/env python3
"""
Create / overwrite the "/occupancy" Telegram command automation.

----------------------------------------------------------------------------
WHAT THIS DOES
----------------------------------------------------------------------------

Manages the per-bedroom occupancy toggles + time-of-day windows that
the smart_ac scheduler consults when deciding which bedrooms to keep
cooled.

Grammar:
    /occupancy                              -- show every bedroom's toggle + window
    /occupancy status                       -- same
    /occupancy master on                    -- mark master bedroom occupied
    /occupancy guest off                    -- mark guest bedroom unoccupied
    /occupancy all on                       -- flip every bedroom's toggle on
    /occupancy all off                      -- flip every bedroom's toggle off
    /occupancy master from 21:00 to 07:00   -- set master's occupancy window
    /occupancy guest from 22:00 to 08:00    -- set guest's window
    /occupancy kyle from 22:00 to 06:30     -- set kyle's window

Anything else falls through to a usage message.

Windows wrap midnight (`22:00 -> 07:00` is overnight). Setting both
from and to equal is treated by the scheduler as "always in-window"
(effectively disabling window filtering for that room).

Downstream (see smart_ac.py): a bedroom counts as occupied when
BOTH the toggle is on AND the current time is inside the window.
Falling either check drops the room from night_min_acs and
evening_min_acs at the next 5-min tick.

----------------------------------------------------------------------------
BEDROOMS
----------------------------------------------------------------------------

Room slugs match `setup_bedroom_occupancy_helpers.py` (master, kyle,
guest at SF). If you add a bedroom, update this file AND that setup
script AND smart_ac.json's occupancy_entity_for_room /
occupancy_window_entities_for_room.

----------------------------------------------------------------------------
USAGE
----------------------------------------------------------------------------

    HA_URL=http://homeassistant.local:8123 \\
    HA_TOKEN=eyJhbG... \\
    [TELEGRAM_NOTIFY_ENTITY=notify.<your-entity>] \\
    python3 create_telegram_occupancy_command.py

Idempotent: uses a stable AUTOMATION_ID so re-runs overwrite in
place. Also run `set_telegram_bot_commands.py` after to expose
/occupancy in the bot's autocomplete.
"""

import json
import os
import pathlib
import sys
import urllib.error
import urllib.request


HA_URL = os.environ.get("HA_URL", "http://homeassistant.local:8123").rstrip("/")
HA_TOKEN = os.environ.get("HA_TOKEN")

AUTOMATION_ID = "telegram_occupancy_command"

TELEGRAM_NOTIFY_ENTITY = os.environ.get(
    "TELEGRAM_NOTIFY_ENTITY",
    "notify.living_room_homeassistantxyz11_chris_collins",
)

# Must match ROOMS in setup_bedroom_occupancy_helpers.py and the keys in
# smart_ac.json's occupancy_entity_for_room / occupancy_window_entities_for_room.
BEDROOMS = ["master", "kyle", "guest"]
ALL_TOGGLE_IDS = [f"input_boolean.bedroom_{b}_occupied" for b in BEDROOMS]
BEDROOM_LITERAL = "[" + ", ".join(f"'{b}'" for b in BEDROOMS) + "]"


ARG1 = "{{ (trigger.event.data.args[0] | lower) if trigger.event.data.args else '' }}"
ARG2 = "{{ (trigger.event.data.args[1] | lower) if (trigger.event.data.args | count) > 1 else '' }}"
ARG3 = "{{ trigger.event.data.args[2] if (trigger.event.data.args | count) > 2 else '' }}"
ARG4 = "{{ (trigger.event.data.args[3] | lower) if (trigger.event.data.args | count) > 3 else '' }}"
ARG5 = "{{ trigger.event.data.args[4] if (trigger.event.data.args | count) > 4 else '' }}"


# Show reply includes both the toggle state AND the current window per
# bedroom. `states(...)[:5]` slices "HH:MM:SS" down to "HH:MM" for
# readability. If the window entities don't exist yet, states() returns
# "unknown" and we surface that so the user knows to run the setup
# script.
REPLY_STATUS = f"""\
Bedroom occupancy
{{% for r in {BEDROOM_LITERAL} %}}\
{{% set tog = states('input_boolean.bedroom_' ~ r ~ '_occupied') %}}\
{{% set frm = states('input_datetime.bedroom_' ~ r ~ '_occupied_from') %}}\
{{% set to  = states('input_datetime.bedroom_' ~ r ~ '_occupied_until') %}}\
  {{{{ r }}}}: {{{{ tog }}}}  ({{{{ frm[:5] if frm not in ('unknown','unavailable') else '?' }}}} \
-> {{{{ to[:5] if to not in ('unknown','unavailable') else '?' }}}})
{{% endfor %}}
Toggle: /occupancy <room> on|off  |  /occupancy all on|off
Window: /occupancy <room> from HH:MM to HH:MM
Bedrooms: {", ".join(BEDROOMS)}"""


REPLY_USAGE = (
    "Usage:\n"
    "  /occupancy                              -- show every bedroom\n"
    "  /occupancy <room> on                    -- mark occupied\n"
    "  /occupancy <room> off                   -- mark unoccupied\n"
    "  /occupancy all on|off                   -- flip every toggle\n"
    "  /occupancy <room> from HH:MM to HH:MM   -- set the occupancy window\n"
    f"\nBedrooms: {', '.join(BEDROOMS)}"
)


AUTOMATION_CONFIG = {
    "alias": "Telegram /occupancy command",
    "description": (
        "Show / set per-bedroom occupancy toggles + time-of-day windows "
        "the smart_ac scheduler filters against. Managed by "
        "create_telegram_occupancy_command.py."
    ),
    "mode": "queued",
    "max": 5,
    "triggers": [
        {
            "trigger": "event",
            "event_type": "telegram_command",
            "event_data": {"command": "/occupancy"},
        }
    ],
    "variables": {
        "arg1": ARG1,
        "arg2": ARG2,
        "arg3": ARG3,
        "arg4": ARG4,
        "arg5": ARG5,
    },
    "actions": [
        {
            "choose": [
                # /occupancy or /occupancy status -- show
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
                # /occupancy all on -- flip every toggle on
                {
                    "conditions": [
                        {"condition": "template",
                         "value_template": "{{ arg1 == 'all' and arg2 == 'on' }}"}
                    ],
                    "sequence": [
                        {
                            "action": "input_boolean.turn_on",
                            "target": {"entity_id": ALL_TOGGLE_IDS},
                        },
                        {
                            "action": "notify.send_message",
                            "target": {"entity_id": TELEGRAM_NOTIFY_ENTITY},
                            "data": {"message": (
                                f"All bedrooms marked occupied: {', '.join(BEDROOMS)}."
                            )},
                        },
                    ],
                },
                # /occupancy all off -- flip every toggle off
                {
                    "conditions": [
                        {"condition": "template",
                         "value_template": "{{ arg1 == 'all' and arg2 == 'off' }}"}
                    ],
                    "sequence": [
                        {
                            "action": "input_boolean.turn_off",
                            "target": {"entity_id": ALL_TOGGLE_IDS},
                        },
                        {
                            "action": "notify.send_message",
                            "target": {"entity_id": TELEGRAM_NOTIFY_ENTITY},
                            "data": {"message": (
                                f"All bedrooms marked unoccupied: {', '.join(BEDROOMS)}."
                            )},
                        },
                    ],
                },
                # /occupancy <room> from HH:MM to HH:MM  -- set window
                {
                    "conditions": [
                        {"condition": "template",
                         "value_template": (
                             "{{ arg1 in " + BEDROOM_LITERAL +
                             " and arg2 == 'from' and arg4 == 'to' "
                             "and arg3 and arg5 }}"
                         )}
                    ],
                    "sequence": [
                        {
                            "action": "input_datetime.set_datetime",
                            "target": {
                                "entity_id": "input_datetime.bedroom_{{ arg1 }}_occupied_from"
                            },
                            "data": {"time": "{{ arg3 }}"},
                        },
                        {
                            "action": "input_datetime.set_datetime",
                            "target": {
                                "entity_id": "input_datetime.bedroom_{{ arg1 }}_occupied_until"
                            },
                            "data": {"time": "{{ arg5 }}"},
                        },
                        {
                            "action": "notify.send_message",
                            "target": {"entity_id": TELEGRAM_NOTIFY_ENTITY},
                            "data": {"message": (
                                "Bedroom {{ arg1 }} window: {{ arg3 }} -> {{ arg5 }}"
                            )},
                        },
                    ],
                },
                # /occupancy <room> on|off -- toggle single bedroom
                {
                    "conditions": [
                        {"condition": "template",
                         "value_template": (
                             "{{ arg1 in " + BEDROOM_LITERAL +
                             " and arg2 in ('on','off') }}"
                         )}
                    ],
                    "sequence": [
                        {
                            "action": "input_boolean.turn_{{ arg2 }}",
                            "target": {
                                "entity_id": "input_boolean.bedroom_{{ arg1 }}_occupied"
                            },
                        },
                        {
                            "action": "notify.send_message",
                            "target": {"entity_id": TELEGRAM_NOTIFY_ENTITY},
                            "data": {"message": "Bedroom {{ arg1 }}: {{ arg2 }}"},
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
