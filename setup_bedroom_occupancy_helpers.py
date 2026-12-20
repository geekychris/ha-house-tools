#!/usr/bin/env python3
"""
Create bedroom occupancy helpers: on/off toggle + time-of-day window.

----------------------------------------------------------------------------
WHAT THIS DOES
----------------------------------------------------------------------------

For each bedroom in BEDROOMS creates three HA helpers via the WebSocket
API:

  input_boolean.bedroom_<room>_occupied         (on/off toggle)
  input_datetime.bedroom_<room>_occupied_from   (time-only, "occupied from HH:MM")
  input_datetime.bedroom_<room>_occupied_until  (time-only, "occupied until HH:MM")

The smart_ac scheduler considers a bedroom occupied only when:

  (toggle is ON) AND (current local time is inside the [from, to) window)

Windows wrap midnight: if `to` < `from`, the window is active from
`from` through midnight through `to` the next morning. A window of
`00:00 -> 00:00` (from == to) is treated as "always occupied when
the toggle is on" (i.e. the window is ignored — useful if you never
want time-of-day filtering).

Downstream, smart_ac reads these via `occupancy_entity_for_room` +
`occupancy_window_entities_for_room` in smart_ac.json. Rooms without
window entries in that config are treated as always in-window (opt-in
feature; leave the window map out to preserve prior behaviour).

----------------------------------------------------------------------------
DEFAULTS (SF household)
----------------------------------------------------------------------------

  master:  occupied=on,  window 21:00 -> 07:00
  kyle:    occupied=on,  window 22:00 -> 06:30
  guest:   occupied=off, window 22:00 -> 08:00

Master starts earliest (parents wind down first). Kyle starts at
bedtime and ends slightly before parents. Guest defaults to off
because the guest room is empty most of the time; when someone
arrives, flip the toggle on and (optionally) adjust the window.

Change BEDROOMS below if your household differs. Idempotent: skips
creation if a helper already exists, and leaves its current state
alone. Only the initial state on FIRST creation reflects the
defaults; a re-run of install_all.py won't clobber "guest just
arrived, toggle is on now".

----------------------------------------------------------------------------
USAGE
----------------------------------------------------------------------------

    HA_URL=ws://homeassistant.local:8123/api/websocket \\
    HA_TOKEN=eyJhbG... \\
    python3 setup_bedroom_occupancy_helpers.py

Requires `websockets` (pip install websockets) -- input_boolean and
input_datetime are storage helpers only exposed via WS, not REST.
"""

import asyncio
import json
import os
import pathlib
import sys

import websockets


HA_URL = os.environ.get("HA_URL", "ws://homeassistant.local:8123/api/websocket")
HA_TOKEN = os.environ.get("HA_TOKEN")

# (room_slug, default_toggle_state, default_from_time, default_to_time). Times
# are HH:MM:SS strings. Same room slugs used in smart_ac.json's
# occupancy_entity_for_room + occupancy_window_entities_for_room.
BEDROOMS = [
    ("master", "on",  "21:00:00", "07:00:00"),
    ("kyle",   "on",  "22:00:00", "06:30:00"),
    ("guest",  "off", "22:00:00", "08:00:00"),
]


def _load_token() -> str:
    if HA_TOKEN:
        return HA_TOKEN
    fallback = pathlib.Path(__file__).resolve().parent / "token.txt"
    if fallback.is_file():
        return fallback.read_text().strip()
    sys.exit("HA_TOKEN env var (or token.txt sibling file) is required.")


async def _turn(ws, msg_id: int, entity_id: str, on: bool) -> None:
    await ws.send(json.dumps({
        "id": msg_id,
        "type": "call_service",
        "domain": "input_boolean",
        "service": "turn_on" if on else "turn_off",
        "service_data": {"entity_id": entity_id},
    }))
    while True:
        reply = json.loads(await ws.recv())
        if reply.get("id") == msg_id:
            return


async def _set_time(ws, msg_id: int, entity_id: str, hhmmss: str) -> None:
    await ws.send(json.dumps({
        "id": msg_id,
        "type": "call_service",
        "domain": "input_datetime",
        "service": "set_datetime",
        "service_data": {"entity_id": entity_id, "time": hhmmss},
    }))
    while True:
        reply = json.loads(await ws.recv())
        if reply.get("id") == msg_id:
            return


async def _create_bool(ws, msg_id: int, ib_id: str, name: str) -> bool:
    """Return True if newly created, False if it already existed."""
    await ws.send(json.dumps({
        "id": msg_id,
        "type": "input_boolean/create",
        "name": name,
        "icon": "mdi:bed",
    }))
    while True:
        reply = json.loads(await ws.recv())
        if reply.get("id") == msg_id:
            if reply.get("success"):
                print(f"Created: input_boolean.{reply['result']['id']}")
                return True
            print(f"FAILED creating input_boolean.{ib_id}: {reply.get('error')}")
            return False


async def _create_datetime(ws, msg_id: int, dt_id: str, name: str) -> bool:
    await ws.send(json.dumps({
        "id": msg_id,
        "type": "input_datetime/create",
        "name": name,
        "has_date": False,
        "has_time": True,
        "icon": "mdi:clock-time-four-outline",
    }))
    while True:
        reply = json.loads(await ws.recv())
        if reply.get("id") == msg_id:
            if reply.get("success"):
                print(f"Created: input_datetime.{reply['result']['id']}")
                return True
            print(f"FAILED creating input_datetime.{dt_id}: {reply.get('error')}")
            return False


async def main() -> None:
    token = _load_token()
    async with websockets.connect(HA_URL, max_size=None) as ws:
        await ws.recv()  # auth_required
        await ws.send(json.dumps({"type": "auth", "access_token": token}))
        auth_reply = json.loads(await ws.recv())
        if auth_reply.get("type") != "auth_ok":
            sys.exit(f"Auth failed: {auth_reply}")

        # Inventory: existing input_boolean and input_datetime IDs
        await ws.send(json.dumps({"id": 1, "type": "input_boolean/list"}))
        while True:
            reply = json.loads(await ws.recv())
            if reply.get("id") == 1:
                existing_bools = {b["id"] for b in reply.get("result", [])}
                break
        await ws.send(json.dumps({"id": 2, "type": "input_datetime/list"}))
        while True:
            reply = json.loads(await ws.recv())
            if reply.get("id") == 2:
                existing_dts = {b["id"] for b in reply.get("result", [])}
                break

        msg_id = 3
        for room, default_state, default_from, default_to in BEDROOMS:
            # Toggle
            ib_id = f"bedroom_{room}_occupied"
            entity_id = f"input_boolean.{ib_id}"
            if ib_id in existing_bools:
                print(f"Skip: {entity_id} already exists (state preserved).")
            else:
                created = await _create_bool(
                    ws, msg_id, ib_id, f"Bedroom {room.capitalize()} occupied"
                )
                msg_id += 1
                if created:
                    await _turn(ws, msg_id, entity_id, default_state == "on")
                    print(f"  initial state: {default_state}")
                    msg_id += 1

            # Window: from
            from_id = f"bedroom_{room}_occupied_from"
            from_eid = f"input_datetime.{from_id}"
            if from_id in existing_dts:
                print(f"Skip: {from_eid} already exists (state preserved).")
            else:
                created = await _create_datetime(
                    ws, msg_id, from_id,
                    f"Bedroom {room.capitalize()} occupied from",
                )
                msg_id += 1
                if created:
                    await _set_time(ws, msg_id, from_eid, default_from)
                    print(f"  initial from: {default_from}")
                    msg_id += 1

            # Window: end -- entity_id gets slugged from the display name so
            # "Bedroom X occupied until" becomes `bedroom_x_occupied_until`.
            # The public config JSON's "to" KEY is preserved (from/to pair) --
            # only the VALUE (the entity_id) uses `_until` to match HA's slug.
            until_id = f"bedroom_{room}_occupied_until"
            until_eid = f"input_datetime.{until_id}"
            if until_id in existing_dts:
                print(f"Skip: {until_eid} already exists (state preserved).")
            else:
                created = await _create_datetime(
                    ws, msg_id, until_id,
                    f"Bedroom {room.capitalize()} occupied until",
                )
                msg_id += 1
                if created:
                    await _set_time(ws, msg_id, until_eid, default_to)
                    print(f"  initial until: {default_to}")
                    msg_id += 1


if __name__ == "__main__":
    asyncio.run(main())
