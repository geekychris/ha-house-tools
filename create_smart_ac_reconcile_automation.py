#!/usr/bin/env python3
"""
Create / overwrite the periodic Alexa reconcile automation.

----------------------------------------------------------------------------
WHAT THIS DOES
----------------------------------------------------------------------------

Fires every RECONCILE_INTERVAL_MIN minutes (default 30). For each AC
in ROOMS, re-sends the Alexa routine that matches the current
`input_boolean.ac_<room>` state:

  input_boolean.ac_master = on   ->  Alexa "ac on master"
  input_boolean.ac_master = off  ->  Alexa "ac off master"

The point: HA -> Alexa -> SmartLife is a one-way, best-effort bridge
that occasionally drops commands (network blip, cloud API hiccup,
SmartLife device offline for a second). When that happens the physical
AC state diverges from HA's assumption and stays diverged silently.

Alexa routines are idempotent from Alexa's side -- replaying the same
"ac off master" routine when the AC is already off is a no-op. So this
periodic replay costs almost nothing when the bridge is healthy and
catches drift when it isn't.

Also triggers on the custom `smart_ac_reconcile_now` event, so
`/ac reconcile` (or any HA script that fires that event) can force a
run immediately.

----------------------------------------------------------------------------
ENABLE / DISABLE
----------------------------------------------------------------------------

`input_boolean.smart_ac_reconcile_enabled` gates every run. Flip it
off in the HA dashboard or Telegram to silence the reconcile temporarily
(e.g. during a party where you're deliberately mismatching HA state
and physical state). Default is ON (created by
setup_smart_ac_input_boolean.py).

----------------------------------------------------------------------------
TUNING
----------------------------------------------------------------------------

  RECONCILE_INTERVAL_MIN = 30

Every 30 min hits the Alexa "everywhere" media_player 6 times (one per
room). 12 firings per hour is imperceptible in normal use and gives a
30-min ceiling on drift persistence. Bump higher if the Alexa chatter
annoys you; lower if you want tighter reconciliation.

----------------------------------------------------------------------------
USAGE
----------------------------------------------------------------------------

    HA_URL=http://homeassistant.local:8123 \\
    HA_TOKEN=eyJhbG... \\
    python3 create_smart_ac_reconcile_automation.py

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

AUTOMATION_ID = "smart_ac_reconcile_automation"

ALEXA_MEDIA_PLAYER = os.environ.get(
    "TELEGRAM_AC_ALEXA_TARGET", "media_player.everywhere"
)

# Must match VALID_ROOMS in create_telegram_ac_command.py.
ROOMS = ["master", "guest", "dining", "living", "office", "kyle"]

RECONCILE_INTERVAL_MIN = 30

ENABLED_ENTITY = "input_boolean.smart_ac_reconcile_enabled"


AUTOMATION_CONFIG = {
    "alias": "Smart AC reconcile (Alexa replay)",
    "description": (
        f"Every {RECONCILE_INTERVAL_MIN} min replay the Alexa routine matching "
        f"each input_boolean.ac_<room> state, so SmartLife bridge drift can't "
        f"silently leave a physical AC in the wrong state. Also fires on "
        f"event 'smart_ac_reconcile_now' for /ac reconcile. Gated by "
        f"{ENABLED_ENTITY}. Managed by create_smart_ac_reconcile_automation.py."
    ),
    "mode": "single",
    "max_exceeded": "silent",
    "triggers": [
        {
            "trigger": "time_pattern",
            "minutes": f"/{RECONCILE_INTERVAL_MIN}",
        },
        {
            "trigger": "event",
            "event_type": "smart_ac_reconcile_now",
        },
    ],
    "conditions": [
        {
            "condition": "state",
            "entity_id": ENABLED_ENTITY,
            "state": "on",
        }
    ],
    "actions": [
        {
            "repeat": {
                "for_each": ROOMS,
                "sequence": [
                    {
                        "variables": {
                            "room": "{{ repeat.item }}",
                            "want": (
                                "{{ 'on' if is_state("
                                "'input_boolean.ac_' ~ repeat.item, 'on') "
                                "else 'off' }}"
                            ),
                        },
                    },
                    {
                        "action": "media_player.play_media",
                        "target": {"entity_id": ALEXA_MEDIA_PLAYER},
                        "data": {
                            "media_content_type": "routine",
                            "media_content_id": "ac {{ want }} {{ room }}",
                        },
                    },
                ],
            }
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
