#!/usr/bin/env python3
"""
Create / overwrite the "/ac" Telegram command automation.

----------------------------------------------------------------------------
WHAT THIS DOES
----------------------------------------------------------------------------

Multi-room AC control via Alexa routines, with an optional time pin and
a reconcile verb:

Grammar:
    /ac                                   -- usage
    /ac reconcile                         -- force the periodic reconcile now
    /ac on <room> [<room> ...]            -- fire Alexa routines to turn ON
    /ac off <room> [<room> ...]           -- fire Alexa routines to turn OFF
    /ac on <room> [<room> ...] until HH:MM
    /ac off <room> [<room> ...] until HH:MM
                                          -- as above AND pin state
                                             (writes input_boolean +
                                              input_datetime override_until)

Rooms: master, guest, dining, living, office, kyle.

Examples:
    /ac on living                     -- 1 Alexa fire
    /ac on kyle living master         -- 3 Alexa fires
    /ac off dining office             -- 2 Alexa fires
    /ac on living kyle until 22:00    -- 2 Alexa fires + 2 override pins
    /ac reconcile                     -- fires event smart_ac_reconcile_now

----------------------------------------------------------------------------
HOW THE "until" BRANCH WORKS
----------------------------------------------------------------------------

For rooms passed with "until <HH:MM>":
  1. `input_boolean.ac_<room>` is set to the requested state. That state
     change triggers the toggle automation (see
     `create_ac_toggle_automations.py`) which fires the Alexa routine.
     Result: the physical AC ends up in the requested state without
     this command firing Alexa directly.
  2. `input_datetime.ac_<room>_override_until` is set to today at HH:MM
     (rolls to tomorrow if past). smart_ac.py sees the future timestamp
     and stops touching that room until it expires.

For rooms passed WITHOUT "until", we call Alexa directly (matches the
original /ac semantics -- no HA state change) so the scheduler can still
make its own decisions.

----------------------------------------------------------------------------
HOW "/ac reconcile" WORKS
----------------------------------------------------------------------------

Fires the custom event `smart_ac_reconcile_now`. The reconcile
automation (see `create_smart_ac_reconcile_automation.py`) is
triggered by that event and, if
`input_boolean.smart_ac_reconcile_enabled` is on, iterates every AC
and replays the Alexa routine matching its current
`input_boolean.ac_<room>` state.

----------------------------------------------------------------------------
PREREQUISITES
----------------------------------------------------------------------------

1. Alexa Media Player HACS integration installed.
2. Alexa routines "ac on <room>" and "ac off <room>" exist for each
   room in VALID_ROOMS.
3. For the "until" branch to actually pin state, the override
   input_datetime helpers must exist (see
   setup_ac_override_input_datetimes.py).
4. For "/ac reconcile", the reconcile automation +
   input_boolean.smart_ac_reconcile_enabled helper must exist.
5. Re-run `set_telegram_bot_commands.py` after deploy.

----------------------------------------------------------------------------
USAGE
----------------------------------------------------------------------------

    HA_URL=http://homeassistant.local:8123 \\
    HA_TOKEN=eyJhbG... \\
    python3 create_telegram_ac_command.py
"""

import json
import os
import pathlib
import sys
import urllib.error
import urllib.request


HA_URL = os.environ.get("HA_URL", "http://homeassistant.local:8123").rstrip("/")
HA_TOKEN = os.environ.get("HA_TOKEN")

AUTOMATION_ID = "telegram_ac_command"
TELEGRAM_NOTIFY_ENTITY = os.environ.get(
    "TELEGRAM_NOTIFY_ENTITY",
    "notify.living_room_homeassistantxyz11_chris_collins",
)

ALEXA_MEDIA_PLAYER = os.environ.get(
    "TELEGRAM_AC_ALEXA_TARGET", "media_player.everywhere"
)

VALID_ROOMS = ["master", "guest", "dining", "living", "office", "kyle"]
VALID_ROOMS_LITERAL = "[" + ", ".join(f"'{r}'" for r in VALID_ROOMS) + "]"
VALID_ACTIONS = ["on", "off"]


# Args are lowered up-front so downstream templates never worry about case.
LOWERED_TEMPLATE = (
    "{{ (trigger.event.data.args or []) | map('lower') | list }}"
)
ACTION_TEMPLATE = (
    "{% set a = args_lower %}{{ a[0] if a else '' }}"
)
# rooms = args_lower[1 : idx_of('until') or end]
ROOMS_TEMPLATE = (
    "{% set a = args_lower %}"
    "{% set until_i = a.index('until') if 'until' in a else -1 %}"
    "{{ a[1:until_i] if until_i >= 0 else a[1:] }}"
)
# spec = the arg immediately after 'until', or '' if no until
SPEC_TEMPLATE = (
    "{% set a = args_lower %}"
    "{% set until_i = a.index('until') if 'until' in a else -1 %}"
    "{{ a[until_i + 1] if until_i >= 0 and (a | count) > until_i + 1 else '' }}"
)
# Reuse /override's time parser. Understands HH:MM (rolls to tomorrow if past),
# +Nh / Nh, +Nm / Nm. Outputs "YYYY-MM-DD HH:MM:SS" in local time or "".
TARGET_DT_TEMPLATE = (
    "{% set s = spec | trim %}"
    "{% if s.startswith('+') %}{% set s = s[1:] %}{% endif %}"
    "{% set nowl = now() %}"
    "{% if s.endswith('h') %}"
    "  {% set n = s[:-1] | int(0) %}"
    "  {% if n > 0 %}"
    "    {{ (nowl + timedelta(hours=n)).strftime('%Y-%m-%d %H:%M:%S') }}"
    "  {% endif %}"
    "{% elif s.endswith('m') %}"
    "  {% set n = s[:-1] | int(0) %}"
    "  {% if n > 0 %}"
    "    {{ (nowl + timedelta(minutes=n)).strftime('%Y-%m-%d %H:%M:%S') }}"
    "  {% endif %}"
    "{% elif ':' in s %}"
    "  {% set parts = s.split(':') %}"
    "  {% set hh = parts[0] | int(-1) %}"
    "  {% set mm = parts[1] | int(-1) if parts | count > 1 else 0 %}"
    "  {% if 0 <= hh < 24 and 0 <= mm < 60 %}"
    "    {% set target = nowl.replace(hour=hh, minute=mm, second=0, microsecond=0) %}"
    "    {% if target <= nowl %}"
    "      {% set target = target + timedelta(days=1) %}"
    "    {% endif %}"
    "    {{ target.strftime('%Y-%m-%d %H:%M:%S') }}"
    "  {% endif %}"
    "{% endif %}"
)


REPLY_USAGE = (
    "Usage:\n"
    "  /ac reconcile                             -- force reconcile now\n"
    "  /ac on <room> [<room> ...]                -- turn ON (multi-room)\n"
    "  /ac off <room> [<room> ...]               -- turn OFF (multi-room)\n"
    "  /ac on <room> [...] until <HH:MM>         -- turn ON + pin until\n"
    "  /ac off <room> [...] until <HH:MM>        -- turn OFF + pin until\n"
    f"\nRooms: {', '.join(VALID_ROOMS)}\n"
    "Time also accepts +Nh / +Nm (relative)."
)
REPLY_BAD_ROOM = (
    "Unknown room in list. Rooms: " + ", ".join(VALID_ROOMS) + "."
)
REPLY_BAD_SPEC = (
    "Can't parse '{{ spec }}' as a time. Use HH:MM (24hr) or +Nh / +Nm."
)
REPLY_OK_ALEXA_ONLY = (
    "Sent to Alexa: {% for r in rooms %}ac {{ action }} {{ r }}"
    "{{ ', ' if not loop.last else '' }}{% endfor %}."
)
REPLY_OK_WITH_PIN = (
    "{% for r in rooms %}{{ r }}{{ ', ' if not loop.last else '' }}{% endfor %} "
    "set {{ action | upper }} and pinned until {{ target_dt | trim }}."
)
REPLY_RECONCILE = (
    "Reconcile triggered. Alexa routine matching every AC's current HA "
    "state will fire within a few seconds."
)


AUTOMATION_CONFIG = {
    "alias": "Telegram /ac command",
    "description": (
        "Telegram /ac -- multi-room Alexa routine fire, optional 'until' pin "
        "delegating to input_boolean/input_datetime, and 'reconcile' verb "
        "that fires event smart_ac_reconcile_now. Managed by "
        "create_telegram_ac_command.py."
    ),
    "mode": "queued",
    "max": 10,
    "triggers": [
        {
            "trigger": "event",
            "event_type": "telegram_command",
            "event_data": {"command": "/ac"},
        }
    ],
    "variables": {
        "args_lower": LOWERED_TEMPLATE,
        "action": ACTION_TEMPLATE,
        "rooms": ROOMS_TEMPLATE,
        "spec": SPEC_TEMPLATE,
        "target_dt": TARGET_DT_TEMPLATE,
        "valid_rooms": VALID_ROOMS,
        "valid_actions": VALID_ACTIONS,
    },
    "actions": [
        {
            "choose": [
                # /ac reconcile
                {
                    "conditions": [
                        {"condition": "template",
                         "value_template": "{{ action == 'reconcile' }}"}
                    ],
                    "sequence": [
                        {"event": "smart_ac_reconcile_now"},
                        {
                            "action": "notify.send_message",
                            "target": {"entity_id": TELEGRAM_NOTIFY_ENTITY},
                            "data": {"message": REPLY_RECONCILE},
                        },
                    ],
                },
                # bare /ac or missing action
                {
                    "conditions": [
                        {"condition": "template",
                         "value_template": "{{ not action or (rooms | count) == 0 }}"}
                    ],
                    "sequence": [
                        {
                            "action": "notify.send_message",
                            "target": {"entity_id": TELEGRAM_NOTIFY_ENTITY},
                            "data": {"message": REPLY_USAGE},
                        }
                    ],
                },
                # unknown action
                {
                    "conditions": [
                        {"condition": "template",
                         "value_template": "{{ action not in valid_actions }}"}
                    ],
                    "sequence": [
                        {
                            "action": "notify.send_message",
                            "target": {"entity_id": TELEGRAM_NOTIFY_ENTITY},
                            "data": {"message": REPLY_USAGE},
                        }
                    ],
                },
                # any room not valid
                {
                    "conditions": [
                        {"condition": "template",
                         "value_template": (
                             "{{ rooms | reject('in', valid_rooms) | list | count > 0 }}"
                         )}
                    ],
                    "sequence": [
                        {
                            "action": "notify.send_message",
                            "target": {"entity_id": TELEGRAM_NOTIFY_ENTITY},
                            "data": {"message": REPLY_BAD_ROOM},
                        }
                    ],
                },
                # spec present but unparseable
                {
                    "conditions": [
                        {"condition": "template",
                         "value_template": "{{ spec and not (target_dt | trim) }}"}
                    ],
                    "sequence": [
                        {
                            "action": "notify.send_message",
                            "target": {"entity_id": TELEGRAM_NOTIFY_ENTITY},
                            "data": {"message": REPLY_BAD_SPEC},
                        }
                    ],
                },
                # multi-room with pin (has valid target_dt)
                {
                    "conditions": [
                        {"condition": "template",
                         "value_template": "{{ (target_dt | trim) != '' }}"}
                    ],
                    "sequence": [
                        {
                            "repeat": {
                                "for_each": "{{ rooms }}",
                                "sequence": [
                                    {
                                        "action": "input_boolean.turn_{{ action }}",
                                        "target": {
                                            "entity_id": "input_boolean.ac_{{ repeat.item }}"
                                        },
                                    },
                                    {
                                        "action": "input_datetime.set_datetime",
                                        "target": {
                                            "entity_id": "input_datetime.ac_{{ repeat.item }}_override_until"
                                        },
                                        "data": {"datetime": "{{ target_dt | trim }}"},
                                    },
                                ],
                            }
                        },
                        {
                            "action": "notify.send_message",
                            "target": {"entity_id": TELEGRAM_NOTIFY_ENTITY},
                            "data": {"message": REPLY_OK_WITH_PIN},
                        },
                    ],
                },
            ],
            # multi-room Alexa fire (no pin) -- fallthrough default
            "default": [
                {
                    "repeat": {
                        "for_each": "{{ rooms }}",
                        "sequence": [
                            {
                                "action": "media_player.play_media",
                                "target": {"entity_id": ALEXA_MEDIA_PLAYER},
                                "data": {
                                    "media_content_type": "routine",
                                    "media_content_id": "ac {{ action }} {{ repeat.item }}",
                                },
                            }
                        ],
                    }
                },
                {
                    "action": "notify.send_message",
                    "target": {"entity_id": TELEGRAM_NOTIFY_ENTITY},
                    "data": {"message": REPLY_OK_ALEXA_ONLY},
                },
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
