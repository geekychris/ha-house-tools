#!/usr/bin/env python3
"""
Create / overwrite the "EG4 inverter telemetry offline" alert.

----------------------------------------------------------------------------
WHAT THIS DOES
----------------------------------------------------------------------------

Sends a Telegram alert when the EG4 inverter's state-of-charge
sensor becomes `unavailable` or `unknown` for OFFLINE_MIN minutes.

Why watch this specifically: the EG4 REST integration polls the
inverter every ~30s; if the local network goes down, the integration
itself faults, or the inverter cloud API rejects the credential,
every EG4 sensor goes `unavailable` simultaneously. Losing telemetry
means:
  - The battery/solar alert cannot fire when it should
  - The smart_ac scheduler falls back to safe-mode defaults
  - You don't know the actual SoC and could be minutes from a shutdown

Fires once per outage: `mode: single` + `max_exceeded: silent`. When
the sensor recovers, the trigger disarms and re-arms for the next
outage.

We watch state_of_charge specifically because it's the single most
critical value; if IT is missing you effectively have no visibility.

----------------------------------------------------------------------------
TUNING
----------------------------------------------------------------------------

  OFFLINE_MIN  = 10   # tolerate brief network blips; alert on real outages

Below 5 min you'll get false positives from transient DHCP renewals
and cloud-API hiccups. Above 20 min defeats the point (you already
knew something was wrong when nothing worked for 20 min).

----------------------------------------------------------------------------
USAGE
----------------------------------------------------------------------------

    HA_URL=http://homeassistant.local:8123 \\
    HA_TOKEN=eyJhbG... \\
    [TELEGRAM_NOTIFY_ENTITY=notify.<your-entity>] \\
    python3 create_telegram_inverter_offline_alert.py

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

AUTOMATION_ID = "telegram_inverter_offline_alert"

TELEGRAM_NOTIFY_ENTITY = os.environ.get(
    "TELEGRAM_NOTIFY_ENTITY",
    "notify.living_room_homeassistantxyz11_chris_collins",
)

INVERTER = "sensor.sna_us_15k_53562j0683"
SOC_SENSOR = f"{INVERTER}_state_of_charge"

OFFLINE_MIN = 10


MESSAGE_TEMPLATE = f"""\
[ALERT] EG4 inverter telemetry offline

{SOC_SENSOR}
  has been unavailable for {OFFLINE_MIN}+ minutes.

Consequences:
  - Battery / solar / low-water alerts can't fire
  - smart_ac falls back to safe defaults
  - No visibility into actual SoC

Check: HA integration health, local network to inverter, inverter \
cloud API auth (EG4 monitor app credentials)."""


AUTOMATION_CONFIG = {
    "alias": "Telegram EG4 inverter offline alert",
    "description": (
        f"Alert when {SOC_SENSOR} is unavailable/unknown for {OFFLINE_MIN}+ "
        f"min. Managed by create_telegram_inverter_offline_alert.py."
    ),
    "mode": "single",
    "max_exceeded": "silent",
    "triggers": [
        # Fires when the state ENTERS unavailable/unknown and stays there.
        # HA emits distinct state values for these; watch both.
        {
            "trigger": "state",
            "entity_id": SOC_SENSOR,
            "to": "unavailable",
            "for": {"minutes": OFFLINE_MIN},
        },
        {
            "trigger": "state",
            "entity_id": SOC_SENSOR,
            "to": "unknown",
            "for": {"minutes": OFFLINE_MIN},
        },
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
                    "Alert: E G 4 inverter telemetry has been offline for "
                    f"{OFFLINE_MIN} minutes."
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
