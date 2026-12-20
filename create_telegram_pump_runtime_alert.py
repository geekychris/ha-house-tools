#!/usr/bin/env python3
"""
Create / overwrite the "pump running too long" alert.

----------------------------------------------------------------------------
WHAT THIS DOES
----------------------------------------------------------------------------

Sends a Telegram message when the DAB e.symini pump has been drawing
power (i.e. actively pumping) for longer than ALERT_SUSTAINED_MIN
minutes without a break. A pump that stays running for 20+ minutes on
a domestic supply almost always means either (a) a leak somewhere in
the house plumbing, (b) an outdoor tap left open, or (c) a running
toilet fill valve. All three are things you want to catch fast because
they burn tank water and pump energy for nothing.

Runs alongside `create_telegram_battery_alert.py` (same shape). Uses
the pump's `po_outputpower` sensor as the "is running?" signal --
robust across DAB firmware versions and doesn't depend on the string
values of `pumpstatus`. Any output above ALERT_POWER_MIN_W counts as
"running"; idle standby draw is ~0 W.

Trigger logic:
  - po_outputpower > ALERT_POWER_MIN_W sustained for ALERT_SUSTAINED_MIN
    minutes (numeric_state with `for:`)

`mode: single` + `max_exceeded: silent` means the alert fires once per
continuous-running episode. When the pump drops back below the
threshold (someone turns off the tap, or the leak is fixed) the
trigger resets and re-arms for the next episode.

----------------------------------------------------------------------------
TUNING
----------------------------------------------------------------------------

Edit the constants below and re-run the script -- it overwrites in place.

  ALERT_POWER_MIN_W    = 30    # any real pumping draws >30 W
  ALERT_SUSTAINED_MIN  = 20    # trip after 20 min of continuous run

Raise ALERT_SUSTAINED_MIN if you regularly take longer showers; lower
ALERT_POWER_MIN_W only if your pump idles noisily (unusual for DAB
e.symini -- standby is ~0 W).

----------------------------------------------------------------------------
USAGE
----------------------------------------------------------------------------

    HA_URL=http://homeassistant.local:8123 \\
    HA_TOKEN=eyJhbG... \\
    [TELEGRAM_NOTIFY_ENTITY=notify.<your-entity>] \\
    [PUMP_SLUG=esyminiv2_rhjl6] \\
    python3 create_telegram_pump_runtime_alert.py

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

AUTOMATION_ID = "telegram_pump_runtime_alert"

TELEGRAM_NOTIFY_ENTITY = os.environ.get(
    "TELEGRAM_NOTIFY_ENTITY",
    "notify.living_room_homeassistantxyz11_chris_collins",
)

# Match the default in create_telegram_pump_command.py.
PUMP_SLUG = os.environ.get("PUMP_SLUG", "esyminiv2_rhjl6")

PUMP_POWER = os.environ.get(
    "PUMP_POWER_ENTITY", f"sensor.{PUMP_SLUG}_po_outputpower"
)
PUMP_FLOW = os.environ.get(
    "PUMP_FLOW_ENTITY", f"sensor.{PUMP_SLUG}_vf_flowgall"
)
PUMP_PRESSURE = os.environ.get(
    "PUMP_PRESSURE_ENTITY", f"sensor.{PUMP_SLUG}_vp_pressurepsi"
)
PUMP_FLOW_MONTH = os.environ.get(
    "PUMP_FLOW_MONTH_ENTITY",
    f"sensor.{PUMP_SLUG}_actual_period_flow_counter_gall",
)

# Thresholds (edit and re-run to retune).
ALERT_POWER_MIN_W = 30
ALERT_SUSTAINED_MIN = 20


MESSAGE_TEMPLATE = f"""\
[ALERT] Water pump running {ALERT_SUSTAINED_MIN}+ minutes

Power     {{{{ states('{PUMP_POWER}') | float(0) | round(0) | int }}}} W \
(threshold {ALERT_POWER_MIN_W} W)
Flow      {{{{ states('{PUMP_FLOW}') }}}} gal/min
Pressure  {{{{ states('{PUMP_PRESSURE}') }}}} psi
Month-to-date: {{{{ states('{PUMP_FLOW_MONTH}') }}}} gal

Check for a running toilet, an outdoor tap left open, or a leak. \
Use /pump off to stop it or /pump for full status."""


AUTOMATION_CONFIG = {
    "alias": "Telegram pump-runtime alert",
    "description": (
        f"Alert when pump output power stays above {ALERT_POWER_MIN_W} W for "
        f"{ALERT_SUSTAINED_MIN} min (suggests leak / tap left open / running "
        f"toilet). Managed by create_telegram_pump_runtime_alert.py."
    ),
    "mode": "single",
    "max_exceeded": "silent",
    "triggers": [
        {
            "trigger": "numeric_state",
            "entity_id": PUMP_POWER,
            "above": ALERT_POWER_MIN_W,
            "for": {"minutes": ALERT_SUSTAINED_MIN},
        }
    ],
    "actions": [
        {
            "action": "notify.send_message",
            "target": {"entity_id": TELEGRAM_NOTIFY_ENTITY},
            "data": {"message": MESSAGE_TEMPLATE},
        },
        {
            # Audible heads-up via the pi-sf speaker, same pattern as the
            # battery alert. Short phrase because TTS doesn't read
            # multi-paragraph text gracefully.
            "action": "rest_command.pi_sf_say",
            "data": {
                "message": (
                    f"Alert: water pump has been running for over "
                    f"{ALERT_SUSTAINED_MIN} minutes. Check for a leak or a "
                    f"tap left open."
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
            body = resp.read().decode("utf-8")
    except urllib.error.HTTPError as e:
        sys.exit(f"HTTP {e.code}: {e.read().decode('utf-8', errors='replace')}")
    print(f"OK: {body}")


if __name__ == "__main__":
    save_automation()
