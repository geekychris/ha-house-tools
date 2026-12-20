#!/usr/bin/env python3
"""
Create / overwrite the "water tank low" alert.

----------------------------------------------------------------------------
WHAT THIS DOES
----------------------------------------------------------------------------

Sends a Telegram + TTS alert when the water tank drops below
WATER_LOW_FT feet (default 1.5 ft ≈ 525 gal at 350 gal/ft) for
SUSTAINED_MIN minutes. Off-grid houses without an early warning can
find the tank empty at the worst possible moment; this catches it
while there's still time to schedule a truck delivery or ration.

Fires once per below-threshold event: `mode: single` +
`max_exceeded: silent`. When the tank refills back above threshold
the trigger resets and re-arms for the next drawdown.

----------------------------------------------------------------------------
TUNING
----------------------------------------------------------------------------

  WATER_LOW_FT     = 1.5   # depth at which to warn (525 gal remaining)
  SUSTAINED_MIN    = 5     # filters sensor jitter / sloshing

At 1.5 ft the tank holds ~525 gal (WATER_GAL_PER_FOOT = 350). Typical
household consumption is 150-250 gal/day, so 1.5 ft gives 2-3 days
of buffer before empty. Raise WATER_LOW_FT if your delivery ETA is
longer than that; lower it if you want fewer warnings during summer
drawdowns.

Consider running this alongside setup_water_statistics_sensors.py --
the 24h / 3d / 7d max helpers give you a sense of drawdown rate to
sanity-check the threshold.

----------------------------------------------------------------------------
USAGE
----------------------------------------------------------------------------

    HA_URL=http://homeassistant.local:8123 \\
    HA_TOKEN=eyJhbG... \\
    [TELEGRAM_NOTIFY_ENTITY=notify.<your-entity>] \\
    python3 create_telegram_water_tank_low_alert.py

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

AUTOMATION_ID = "telegram_water_tank_low_alert"

TELEGRAM_NOTIFY_ENTITY = os.environ.get(
    "TELEGRAM_NOTIFY_ENTITY",
    "notify.living_room_homeassistantxyz11_chris_collins",
)

WATER_DEPTH = "sensor.water_depth_sensor_distance"
WATER_GAL_PER_FOOT = 350

WATER_LOW_FT = 1.5
SUSTAINED_MIN = 5


MESSAGE_TEMPLATE = f"""\
[ALERT] Water tank low

Depth      {{{{ states('{WATER_DEPTH}') | float(0) | round(2) }}}} ft \
(threshold {WATER_LOW_FT} ft)
Estimated  ~{{{{ (states('{WATER_DEPTH}') | float(0) * {WATER_GAL_PER_FOOT}) | round(0) | int }}}} gal remaining

At ~150-250 gal/day typical use this gives 2-3 days of buffer. Order \
a delivery or ration usage."""


AUTOMATION_CONFIG = {
    "alias": "Telegram water tank low alert",
    "description": (
        f"Alert when tank depth drops below {WATER_LOW_FT} ft for "
        f"{SUSTAINED_MIN} min. Managed by "
        f"create_telegram_water_tank_low_alert.py."
    ),
    "mode": "single",
    "max_exceeded": "silent",
    "triggers": [
        {
            "trigger": "numeric_state",
            "entity_id": WATER_DEPTH,
            "below": WATER_LOW_FT,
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
                    f"Alert: water tank is low, at "
                    f"{{{{ states('{WATER_DEPTH}') | float(0) | round(2) }}}} feet. "
                    f"Order a delivery."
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
