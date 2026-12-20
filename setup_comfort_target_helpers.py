#!/usr/bin/env python3
"""
Create input_number.comfort_target_<room> sliders for each AC.

----------------------------------------------------------------------------
WHAT THIS DOES
----------------------------------------------------------------------------

For each room in ROOMS, creates one HA `input_number` slider
`input_number.comfort_target_<room>` with the household's per-room
default (see DEFAULTS below).

The smart_ac scheduler reads these sliders via
`comfort_target_entity_for_room` in smart_ac.json. Order of precedence
inside `_room_target()`:

  1. HA input_number.comfort_target_<room>   (live, editable via UI + /target)
  2. cfg['comfort_target_for_room'][room]    (JSON fallback)
  3. cfg['comfort_target_f']                 (global default)

Meaning the slider wins over the JSON, and the JSON wins over the
global -- so you can bake in defaults via the config but adjust them
on-the-fly from HA or Telegram without editing files.

Defaults are chosen to reflect the SF household:

  living / dining / office : 78F (common areas -- occupants awake)
  master / kyle / guest    : 83F (bedrooms -- sleeping tolerates warmer)

Change DEFAULTS below if you disagree. Idempotent: skips creation if
the slider already exists AND preserves current state on re-runs.

----------------------------------------------------------------------------
USAGE
----------------------------------------------------------------------------

    HA_URL=ws://homeassistant.local:8123/api/websocket \\
    HA_TOKEN=eyJhbG... \\
    python3 setup_comfort_target_helpers.py

Requires `websockets` (pip install websockets) -- input_number is a
storage helper only exposed via WS.
"""

import asyncio
import json
import os
import pathlib
import sys

import websockets


HA_URL = os.environ.get("HA_URL", "ws://homeassistant.local:8123/api/websocket")
HA_TOKEN = os.environ.get("HA_TOKEN")

# (room, default_target_f). Rooms match ROOMS in setup_ac_input_booleans.py
# so every AC gets a slider.
DEFAULTS = [
    ("living",  78),
    ("dining",  78),
    ("office",  78),
    ("master",  83),
    ("kyle",    83),
    ("guest",   83),
]

MIN_F = 68
MAX_F = 90
STEP_F = 1


def _load_token() -> str:
    if HA_TOKEN:
        return HA_TOKEN
    fallback = pathlib.Path(__file__).resolve().parent / "token.txt"
    if fallback.is_file():
        return fallback.read_text().strip()
    sys.exit("HA_TOKEN env var (or token.txt sibling file) is required.")


async def _set_number(ws, msg_id: int, entity_id: str, value: float) -> None:
    await ws.send(json.dumps({
        "id": msg_id,
        "type": "call_service",
        "domain": "input_number",
        "service": "set_value",
        "service_data": {"entity_id": entity_id, "value": value},
    }))
    while True:
        reply = json.loads(await ws.recv())
        if reply.get("id") == msg_id:
            return


async def main() -> None:
    token = _load_token()
    async with websockets.connect(HA_URL, max_size=None) as ws:
        await ws.recv()  # auth_required
        await ws.send(json.dumps({"type": "auth", "access_token": token}))
        auth = json.loads(await ws.recv())
        if auth.get("type") != "auth_ok":
            sys.exit(f"Auth failed: {auth}")

        await ws.send(json.dumps({"id": 1, "type": "input_number/list"}))
        while True:
            reply = json.loads(await ws.recv())
            if reply.get("id") == 1:
                existing = {b["id"] for b in reply.get("result", [])}
                break

        msg_id = 2
        for room, default_f in DEFAULTS:
            in_id = f"comfort_target_{room}"
            entity_id = f"input_number.{in_id}"
            if in_id in existing:
                print(f"Skip: {entity_id} already exists (state preserved).")
                continue
            await ws.send(json.dumps({
                "id": msg_id,
                "type": "input_number/create",
                "name": f"Comfort target {room.capitalize()}",
                "min": MIN_F,
                "max": MAX_F,
                "step": STEP_F,
                "mode": "slider",
                "unit_of_measurement": "°F",
                "icon": "mdi:thermometer",
            }))
            while True:
                reply = json.loads(await ws.recv())
                if reply.get("id") == msg_id:
                    if reply.get("success"):
                        print(f"Created: {entity_id}")
                    else:
                        print(f"FAILED creating {in_id}: {reply.get('error')}")
                        break
                    break
            msg_id += 1
            await _set_number(ws, msg_id, entity_id, default_f)
            print(f"  initial value: {default_f}F")
            msg_id += 1


if __name__ == "__main__":
    asyncio.run(main())
