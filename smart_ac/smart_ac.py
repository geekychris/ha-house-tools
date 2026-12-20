#!/usr/bin/env python3
"""
Smart AC scheduler -- decides which ACs run based on solar / battery /
indoor temps / time of day. Runs as a systemd service on pi-sf,
evaluates every N minutes, talks to HA via REST.

Design recap (see README 2026-06-30):

  PRIMARY GOAL : battery reaches `soc_target_at_dark` by sunset.
  SECONDARY   : run extras from `day_priority` for comfort.

Modes (in priority order, mutually exclusive):
  NIGHT          : after sunset - evening_offset -> only night_min
  DEFICIT        : battery is discharging during the day -> only night_min
                   ("we only produce as much as we consume" -- if battery is
                    discharging, solar isn't covering load; no room for extras)
  CHARGE_BEHIND  : charging, but projected charge by dark < kwh-to-full
                   -> only night_min
  ON_TRACK       : charging fast enough -> add ONE extra (cooling-needed)
  SURPLUS        : SoC >= soc_target_at_dark -> add ALL cooling-needed extras

Per-AC cooling-needed check:
  - For rooms with a sensor (`indoor_sensor_for_room`): indoor > comfort_target.
  - Unsensored rooms: outdoor > `unsensored_assume_hot_above_outdoor_f`.

Hysteresis:
  - Don't turn an AC ON unless it's been OFF for >= min_off_minutes
  - Don't turn an AC OFF unless it's been ON for >= min_on_minutes
  - If user manually toggled an AC, hold our hand off it for
    manual_override_minutes.

Safety:
  - Master kill-switch via input_boolean (config `enabled_entity`).
    If off, scheduler logs decisions but doesn't apply them.

Status output:
  - After each evaluation we POST sensor.smart_ac_status to HA so the
    /smart_ac Telegram command (and the dashboard tile) can read the
    current mode, target set, and per-AC reasoning.
"""

from __future__ import annotations

import datetime as dt
import json
import logging
import logging.handlers
import os
import pathlib
import sys
import time
import urllib.error
import urllib.request


# Persistent decision log: one JSON object per tick, append-only with rotation.
# Override with SMART_AC_DECISIONS_LOG env var. Follow with
# `tail -F $SMART_AC_DECISIONS_LOG` (jsonl-style, jq-friendly).
DECISIONS_LOG = pathlib.Path(os.environ.get(
    "SMART_AC_DECISIONS_LOG",
    str(pathlib.Path.home() / "smart_ac" / "decisions.log"),
))
_decisions_logger = logging.getLogger("smart_ac.decisions")
_decisions_logger.propagate = False
if not _decisions_logger.handlers:
    try:
        DECISIONS_LOG.parent.mkdir(parents=True, exist_ok=True)
        _h = logging.handlers.RotatingFileHandler(
            str(DECISIONS_LOG), maxBytes=10 * 1024 * 1024, backupCount=5
        )
        _h.setFormatter(logging.Formatter("%(message)s"))
        _decisions_logger.addHandler(_h)
        _decisions_logger.setLevel(logging.INFO)
    except OSError:
        # Read-only filesystem or non-writable path (e.g. under pytest
        # from CI). Downgrade to a stderr handler so the module still
        # imports cleanly.
        _h = logging.StreamHandler()
        _h.setFormatter(logging.Formatter("%(message)s"))
        _decisions_logger.addHandler(_h)
        _decisions_logger.setLevel(logging.INFO)


# ---------------------------------------------------------------------- helpers


def load_config(path: pathlib.Path) -> dict:
    with path.open() as f:
        return json.load(f)


def ha_get(cfg: dict, path: str) -> dict | list:
    req = urllib.request.Request(
        f"{cfg['ha_url'].rstrip('/')}{path}",
        headers={"Authorization": f"Bearer {os.environ['HA_TOKEN']}"},
    )
    with urllib.request.urlopen(req, timeout=10) as resp:
        return json.loads(resp.read().decode())


def ha_call(cfg: dict, domain: str, service: str, body: dict) -> None:
    url = f"{cfg['ha_url'].rstrip('/')}/api/services/{domain}/{service}"
    req = urllib.request.Request(
        url,
        data=json.dumps(body).encode(),
        headers={
            "Authorization": f"Bearer {os.environ['HA_TOKEN']}",
            "Content-Type": "application/json",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=10) as resp:
        resp.read()


def ha_set_state(cfg: dict, entity_id: str, state: str, attrs: dict) -> None:
    url = f"{cfg['ha_url'].rstrip('/')}/api/states/{entity_id}"
    body = {"state": state, "attributes": attrs}
    req = urllib.request.Request(
        url,
        data=json.dumps(body).encode(),
        headers={
            "Authorization": f"Bearer {os.environ['HA_TOKEN']}",
            "Content-Type": "application/json",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=10) as resp:
        resp.read()


def parse_dt(s: str) -> dt.datetime:
    # HA timestamps include timezone info: "2026-06-30T20:36:53.123456+00:00"
    return dt.datetime.fromisoformat(s)


def _parse_time(s: str) -> dt.time | None:
    """HA input_datetime.state for a time-only helper is 'HH:MM:SS'.
    Returns None for empty / unavailable / malformed input so the caller
    can decide how to fail safe."""
    if not s or s in ("unknown", "unavailable"):
        return None
    try:
        return dt.time.fromisoformat(s)
    except ValueError:
        return None


def _in_time_window(now: dt.time, start: dt.time, end: dt.time) -> bool:
    """True if `now` is inside [start, end) with midnight-wrapping.

    - start < end : normal window, same day (e.g. 09:00-17:00).
    - start > end : wraps midnight (e.g. 22:00-07:00 = 22:00-23:59:59 + 00:00-07:00).
    - start == end: degenerate; treated as "always in-window" so a user
      who leaves both fields at 00:00 doesn't accidentally disable the
      bedroom permanently.
    """
    if start == end:
        return True
    if start < end:
        return start <= now < end
    return now >= start or now < end


# ---------------------------------------------------------------------- state


class Snapshot:
    """In-memory state at one evaluation tick."""

    def __init__(self, cfg: dict):
        self.cfg = cfg
        states = {s["entity_id"]: s for s in ha_get(cfg, "/api/states")}

        def f(eid: str, default: float = 0.0) -> float:
            try:
                return float(states[eid]["state"])
            except (KeyError, ValueError):
                return default

        self.now = dt.datetime.now(dt.timezone.utc)

        sun = states.get("sun.sun", {}).get("attributes", {})
        self.sunrise = parse_dt(sun["next_rising"]) if "next_rising" in sun else self.now
        self.sunset = parse_dt(sun["next_setting"]) if "next_setting" in sun else self.now
        # `next_rising` / `next_setting` from sun.sun are always in the FUTURE
        # (they roll forward the moment they pass). Downstream period math
        # expects TODAY's sun events (past or future within the current local
        # calendar day). Walk each event back by whole days until it lands
        # inside [today_start, today_end) in local time.
        #
        # Previously this used simple "if future, subtract a day" heuristics
        # which broke twice: sunset never walked back (because next_setting is
        # always future); sunrise mid-evening walked to tomorrow's morning
        # (only ~10h away, missing a naive 12h threshold), leaving
        # effective_start = tomorrow morning and forcing NIGHT/DEFICIT.
        local_now = self.now.astimezone()
        today_start = local_now.replace(hour=0, minute=0, second=0, microsecond=0)
        today_end = today_start + dt.timedelta(days=1)

        def _within_today(t: dt.datetime) -> dt.datetime:
            local = t.astimezone(local_now.tzinfo)
            while local >= today_end:
                local -= dt.timedelta(days=1)
            while local < today_start:
                local += dt.timedelta(days=1)
            return local

        self.sunrise = _within_today(self.sunrise)
        self.sunset = _within_today(self.sunset)

        self.soc = f(cfg["soc_sensor"])
        self.battery_power_w = f(cfg["battery_power_sensor"])
        self.pv_power_w = f(cfg["pv_power_sensor"])
        self.load_w = f(cfg["load_sensor"])
        self.outdoor_f = f(cfg["outdoor_sensor"])

        self.indoor_f: dict[str, float] = {}
        for room, eid in cfg["indoor_sensor_for_room"].items():
            self.indoor_f[room] = f(eid)

        enabled_state = states.get(cfg["enabled_entity"], {}).get("state", "on")
        self.enabled = enabled_state == "on"

        notify_state = states.get(cfg.get("notify_entity_toggle", ""), {}).get("state", "off")
        self.notify_telegram = notify_state == "on"

        # Occupancy source. Prefer positive-polarity `occupied_entity`
        # (ON = house is occupied); fall back to legacy `unoccupied_entity`
        # (ON = house is unoccupied) if the positive one isn't configured.
        # Both defaults degrade to "occupied" when the state is missing.
        occ_eid = cfg.get("occupied_entity")
        if occ_eid:
            occ_state = states.get(occ_eid, {}).get("state", "on")
            self.unoccupied = occ_state == "off"
        else:
            unocc_state = states.get(cfg.get("unoccupied_entity", ""), {}).get("state", "off")
            self.unoccupied = unocc_state == "on"

        # Per-bedroom occupancy overlay. When cfg has an "occupancy_entity_for_room"
        # mapping ({room: entity_id}), effective_params intersects night_min_acs
        # and evening_min_acs against occupied rooms, so bedrooms whose toggle is
        # OFF drop out of the always-cooled sets. Rooms NOT in the mapping are
        # implicitly occupied -- omitting the config key entirely disables the
        # feature and keeps prior behaviour.
        occ_map: dict = cfg.get("occupancy_entity_for_room") or {}
        self.occupancy_configured: set[str] = set(occ_map.keys())
        self.occupied_bedrooms: set[str] = {
            r for r, eid in occ_map.items()
            if states.get(eid, {}).get("state", "on") == "on"
        }

        # Per-room comfort target sliders. cfg maps room -> input_number
        # entity_id (see setup_comfort_target_helpers.py). Empty / absent =
        # no live overrides, fall back to cfg['comfort_target_for_room'] or
        # cfg['comfort_target_f']. Unavailable entity states are ignored so
        # a broken sensor doesn't accidentally reset to a wild value.
        ct_map: dict = cfg.get("comfort_target_entity_for_room") or {}
        self.live_comfort_target: dict[str, float] = {}
        for room, eid in ct_map.items():
            raw = states.get(eid, {}).get("state", "")
            if raw in ("", "unknown", "unavailable"):
                continue
            try:
                self.live_comfort_target[room] = float(raw)
            except ValueError:
                continue

        # Optional time-of-day windows per bedroom. When cfg has
        # `occupancy_window_entities_for_room` = {room: {"from": <input_datetime>,
        # "to": <input_datetime>}}, the room is only considered occupied
        # when the current LOCAL time is inside [from, to). Windows wrap
        # midnight (from > to means "active from `from` through midnight
        # through `to` the next morning"). A degenerate window where
        # from == to is treated as "always in-window" (window ignored).
        # Rooms without a window entry are always in-window.
        occ_win_map: dict = cfg.get("occupancy_window_entities_for_room") or {}
        self.occupancy_window_configured: set[str] = set(occ_win_map.keys())
        self.in_occupancy_window: set[str] = set()
        local_now_time = self.now.astimezone().time()
        for room, ents in occ_win_map.items():
            frm = _parse_time(states.get(ents.get("from", ""), {}).get("state", ""))
            to  = _parse_time(states.get(ents.get("to",   ""), {}).get("state", ""))
            if frm is None or to is None:
                # Missing / unparseable state -- fail safe by treating as
                # in-window so a broken sensor doesn't silently disable a
                # bedroom that's actually in use.
                self.in_occupancy_window.add(room)
                continue
            if _in_time_window(local_now_time, frm, to):
                self.in_occupancy_window.add(room)

        # Optional mode toggles (see setup_smart_ac_modes.py). All default
        # off; the scheduler falls back to normal behaviour if the helpers
        # don't exist.
        self.party_mode = states.get("input_boolean.smart_ac_party_mode", {}).get("state") == "on"
        self.nap_mode = states.get("input_boolean.smart_ac_nap_mode", {}).get("state") == "on"
        self.vacation_mode = states.get("input_boolean.smart_ac_vacation_mode", {}).get("state") == "on"
        # Maintain mode: "unoccupied but keep the house liveable" — solar-first
        # daytime cooling plus SoC-gated evening/night baselines that shut off
        # when the bank can't afford them. Combined with unoccupied; if the
        # house is occupied this flag is ignored.
        self.maintain_mode = states.get("input_boolean.smart_ac_maintain_mode", {}).get("state") == "on"
        # Boost mode: opt-in "burn excess sun" overlay on top of maintain.
        # Only meaningful when maintain_mode + house_occupied=off. See
        # boost_conditions_met() for the full entry gate.
        self.boost_mode = states.get("input_boolean.smart_ac_boost_mode", {}).get("state") == "on"
        # Weather forecast for gating boost. Reads whatever weather entity
        # cfg["boost_weather_entity"] points at (default weather.forecast_home
        # from the met.no integration). State is a condition string like
        # "sunny", "partlycloudy", "cloudy", "rainy", "pouring", "snowy",
        # "fog", "windy". Empty string if unconfigured / unavailable, which
        # the boost gate treats as "no verdict, block boost to be safe".
        self.weather_condition = states.get(
            cfg.get("boost_weather_entity", "weather.forecast_home"), {}
        ).get("state", "")

        # Charge boost: user says "for the next N hours, favor charging over
        # comfort." Backed by input_datetime.smart_ac_charge_boost_until;
        # any future value = active. Set via /charge_boost Telegram command
        # or the setup_smart_ac_charge_boost.py helper. When active, the
        # scheduler drops to day_min_acs only (no extras) regardless of
        # DAY sub-mode, and prepends "CHARGE_BOOST" to the mode label.
        self.charge_boost_until: dt.datetime | None = None
        cb_state = states.get(
            "input_datetime.smart_ac_charge_boost_until", {}
        ).get("state")
        if cb_state and cb_state not in ("unknown", "unavailable"):
            try:
                naive = dt.datetime.strptime(cb_state, "%Y-%m-%d %H:%M:%S")
                self.charge_boost_until = naive.astimezone()
            except Exception:
                pass
        self.charge_boost = (
            self.charge_boost_until is not None
            and self.now < self.charge_boost_until
        )

        # Weather signals for decision annotation. All optional -- if the
        # weather integration isn't installed the reason strings just skip
        # the annotation. Values come from openmeteo.py.
        def _fnum(eid: str) -> float | None:
            v = states.get(eid, {}).get("state")
            if not v or v in ("unknown", "unavailable"):
                return None
            try:
                return float(v)
            except (TypeError, ValueError):
                return None
        self.weather_cloud_now = _fnum("sensor.weather_cloud_now")
        self.weather_expected_pv_w = _fnum("sensor.weather_expected_pv_now")
        self.weather_tomorrow_pv_kwh = _fnum("sensor.weather_tomorrow_pv_kwh")

        # AC current states + when each last changed
        all_rooms = sorted(set(cfg["night_min_acs"]) | set(cfg["day_priority"]))
        self.ac_on: dict[str, bool] = {}
        self.ac_last_changed: dict[str, dt.datetime] = {}
        for r in all_rooms:
            s = states.get(f"input_boolean.ac_{r}", {})
            self.ac_on[r] = s.get("state") == "on"
            try:
                self.ac_last_changed[r] = parse_dt(s["last_changed"])
            except (KeyError, ValueError):
                self.ac_last_changed[r] = self.now - dt.timedelta(days=1)

        # User-set override_until (from input_datetime.ac_<room>_override_until).
        # These take precedence over the auto-detected manual_override_until.
        # A value in the future = user has pinned this room's state.
        # A missing/past value = no override in effect.
        self.explicit_override_until: dict[str, dt.datetime | None] = {}
        for r in all_rooms:
            eid = f"input_datetime.ac_{r}_override_until"
            state = states.get(eid, {}).get("state")
            if state and state not in ("unknown", "unavailable"):
                try:
                    # HA input_datetime state is "YYYY-MM-DD HH:MM:SS" in
                    # HA's local timezone; astimezone(None) makes it aware.
                    naive = dt.datetime.strptime(state, "%Y-%m-%d %H:%M:%S")
                    self.explicit_override_until[r] = naive.astimezone()
                except Exception:
                    self.explicit_override_until[r] = None
            else:
                self.explicit_override_until[r] = None


# ----------------------------------------------------------------- scheduler state


class SchedulerState:
    """Persists across ticks. Tracks what WE commanded vs manual user toggles."""

    # Override with SMART_AC_STATE_PATH env var; systemd unit ships a sensible default.
    PATH = pathlib.Path(os.environ.get(
        "SMART_AC_STATE_PATH",
        str(pathlib.Path.home() / "smart_ac_state.json"),
    ))

    def __init__(self):
        self.last_action_at: dict[str, str] = {}  # ISO datetime
        self.manual_override_until: dict[str, str] = {}
        # Queued follow-up observations. Each entry describes an action
        # (or set of actions) taken on a prior tick, along with the
        # pre-action Snapshot dict. Next tick that runs OBSERVATION_LAG_MIN
        # after the action captures an "after" snapshot, computes deltas,
        # writes one line to observations.jsonl, and drops the entry.
        # See main tick loop.
        self.pending_observations: list[dict] = []
        # SoC-safety shed step (index into cfg["soc_shed_schedule"] sorted
        # ascending by below_soc). None = not currently shedding. Persisted
        # so we only notify on transitions, not every tick.
        self.soc_shed_step_idx: int | None = None
        # Transient (not persisted). Populated by apply_soc_safety() when
        # crossing a shed threshold; consumed by the main tick loop, which
        # pushes it to Telegram (if notify_telegram is on) and clears.
        self.pending_notification: str | None = None
        # Transient (not persisted). Populated in decide() from
        # boost_conditions_met(); read by publish_status to include the
        # active/reason in sensor.smart_ac_status attrs.
        self.boost_last_active: bool = False
        self.boost_last_reason: str = "not evaluated"
        # Boost mode tracking (see boost_conditions_met). Peak PV seen so
        # far today -- proxy for "sun is strong today". Reset when
        # today_date changes at local midnight. boost_backoff_counter
        # increments each consecutive tick where SoC drops below the
        # backoff threshold while boost is active; when it hits the cap
        # boost disengages until conditions reset.
        self.today_peak_pv_w: float = 0.0
        self.today_date: str = ""  # local ISO date; used to detect midnight rollover
        self.boost_backoff_counter: int = 0

    @classmethod
    def load(cls) -> "SchedulerState":
        s = cls()
        if cls.PATH.is_file():
            try:
                d = json.loads(cls.PATH.read_text())
                s.last_action_at = d.get("last_action_at", {})
                s.manual_override_until = d.get("manual_override_until", {})
                s.pending_observations = d.get("pending_observations", [])
                s.soc_shed_step_idx = d.get("soc_shed_step_idx")
                s.today_peak_pv_w = float(d.get("today_peak_pv_w") or 0.0)
                s.today_date = d.get("today_date", "")
                s.boost_backoff_counter = int(d.get("boost_backoff_counter") or 0)
            except Exception:
                pass
        return s

    def save(self) -> None:
        self.PATH.write_text(json.dumps({
            "last_action_at": self.last_action_at,
            "manual_override_until": self.manual_override_until,
            "pending_observations": self.pending_observations,
            "soc_shed_step_idx": self.soc_shed_step_idx,
            "today_peak_pv_w": self.today_peak_pv_w,
            "today_date": self.today_date,
            "boost_backoff_counter": self.boost_backoff_counter,
        }, indent=2))

    def get_dt(self, dct: dict[str, str], room: str) -> dt.datetime | None:
        v = dct.get(room)
        return parse_dt(v) if v else None


# ----------------------------------------------------------------- decision logic


def _proxy_indoor(snap: Snapshot) -> tuple[str, float] | None:
    """Return (proxy_room, proxy_indoor_f) if cfg names a proxy room whose
    sensor is currently reporting. Falls back to None so callers use the
    outdoor threshold. Used by rooms that don't have their own sensor
    (dining / office / kyle / guest at SF) so the decision tracks the
    real indoor climate instead of the coarser outdoor threshold."""
    proxy = snap.cfg.get("unsensored_proxy_room")
    if not proxy:
        return None
    val = snap.indoor_f.get(proxy)
    if val is None:
        return None
    return proxy, val


def _room_target(room: str, snap: Snapshot, base_target_f: float) -> float:
    """Per-room comfort target. Precedence:

      1. Live HA input_number.comfort_target_<room> (snap.live_comfort_target)
      2. cfg['comfort_target_for_room'][room] (JSON default)
      3. base_target_f (mode-adjusted global)

    The live slider wins so users can nudge on the fly from HA or Telegram
    without editing files. Broken / unavailable sliders fall through to
    the JSON default so a sensor blip doesn't reset behaviour."""
    live = getattr(snap, "live_comfort_target", {}) or {}
    if room in live:
        return live[room]
    overrides = snap.cfg.get("comfort_target_for_room") or {}
    if room in overrides:
        return float(overrides[room])
    return base_target_f


def room_needs_cooling(
    room: str, snap: Snapshot, comfort_target_f: float, outdoor_hot_threshold_f: float
) -> bool:
    target = _room_target(room, snap, comfort_target_f)
    indoor = snap.indoor_f.get(room)
    if indoor is not None:
        return indoor > target
    proxy = _proxy_indoor(snap)
    if proxy is not None:
        # Use another room's sensor as a stand-in. Compares against the
        # per-room target (which may be higher than base for bedrooms), on
        # the assumption that if the proxy room is above THIS room's
        # target the unsensored room probably is too.
        return proxy[1] > target
    return snap.outdoor_f > outdoor_hot_threshold_f


def _temp_note(
    room: str, snap: Snapshot, comfort_target_f: float, outdoor_hot_threshold_f: float
) -> str:
    """Formatted temperature signal for the reason string. Matches the
    same logic as `room_needs_cooling` so the number the user sees is
    the number the decision was actually made against. Examples:

        " -- living 82.9F > 78F target"
        " -- master 79.6F <= 83F target"
        " -- no sensor; proxy living 82.8F > 78F target (kyle target 83F)"
        " -- no room sensor; outdoor 92.9F > 80F unsensored-hot threshold"
    """
    target = _room_target(room, snap, comfort_target_f)
    override_note = ""
    if target != comfort_target_f:
        override_note = f" ({room} target {target:.0f}F)"
    indoor = snap.indoor_f.get(room)
    if indoor is not None:
        cmp = ">" if indoor > target else "<="
        return f" -- {room} {indoor:.1f}F {cmp} {target:.0f}F target"
    proxy = _proxy_indoor(snap)
    if proxy is not None:
        pname, pval = proxy
        cmp = ">" if pval > target else "<="
        return (
            f" -- no sensor; proxy {pname} {pval:.1f}F {cmp} "
            f"{target:.0f}F target{override_note}"
        )
    cmp = ">" if snap.outdoor_f > outdoor_hot_threshold_f else "<="
    return (
        f" -- no room sensor; outdoor {snap.outdoor_f:.1f}F {cmp} "
        f"{outdoor_hot_threshold_f:.0f}F unsensored-hot threshold"
    )


def _weather_note(snap: Snapshot) -> str | None:
    """Return a short annotation about weather impact on PV, or None if
    nothing notable. Read from openmeteo.py-published sensors:
      - sensor.weather_cloud_now   (percent)
      - sensor.weather_tomorrow_pv_kwh
    Skips silently if either is absent."""
    parts: list[str] = []
    cloud = getattr(snap, "weather_cloud_now", None)
    if cloud is not None and cloud >= 60:
        parts.append(f"cloudy {int(cloud)}%")
    tmw = getattr(snap, "weather_tomorrow_pv_kwh", None)
    if tmw is not None and tmw < 30:
        parts.append(f"low-forecast tmw {int(tmw)}kWh")
    if not parts:
        return None
    return "weather: " + ", ".join(parts)


def effective_params(snap: Snapshot, cfg: dict) -> dict:
    """Returns the in-effect knobs for this tick.

    Mode precedence (first match wins):
      1. vacation_mode   -- stricter than unoccupied: tighter max, larger
         comfort target. Setup via setup_smart_ac_modes.py.
      2. unoccupied      -- the classic "away" mode. Toggle:
         input_boolean.house_unoccupied.
      3. party_mode      -- comfortable common areas + relaxed comfort.
         Toggle: input_boolean.smart_ac_party_mode.
      4. normal          -- the default.

    Nap mode is orthogonal: it's applied AFTER decide() picks a target,
    forcibly adding cfg['nap_room'] (default 'master') to the ON list."""
    if getattr(snap, "vacation_mode", False):
        priority = list(cfg["day_priority"])
        if priority:
            shift = snap.now.timetuple().tm_yday % len(priority)
            priority = priority[shift:] + priority[:shift]
        night_min = list(cfg.get("vacation_night_min_acs", []))
        return {
            "night_min": night_min,
            "evening_min": list(cfg.get("vacation_evening_min_acs", night_min)),
            "priority": priority,
            "comfort_target_f": cfg.get("vacation_comfort_target_f", 84),
            "outdoor_hot": cfg.get(
                "vacation_unsensored_assume_hot_above_outdoor_f", 92
            ),
            "max_total": cfg.get("vacation_max_acs_total", 1),
            "evening_extras": list(cfg.get("vacation_evening_extra_required", [])),
            "mode_label": "VACATION",
        }
    if snap.unoccupied and getattr(snap, "maintain_mode", False):
        # MAINTAIN mode: unoccupied but keeping the house cool without
        # torching the bank. Baselines are SoC-gated -- the evening room
        # runs only if SoC > maintain_evening_min_soc, night room only if
        # SoC > maintain_night_min_soc. Day cooling still layers on via
        # SURPLUS/ON_TRACK from day_priority, capped by maintain_max_acs_total
        # (usually one higher than plain unoccupied so hot afternoons get
        # a third room). Comfort target sits between occupied and unoccupied.
        #
        # Priority: the FIRST maintain_priority_rotate_from entries stay
        # strict (baseline picks the most-efficient rooms first -- at SF
        # living cools the largest / most central space, master second).
        # Entries at position rotate_from and beyond get day-of-year
        # rotation so the "extra capacity" slots (dining, office) alternate
        # fairly rather than always favouring the same one.
        priority = list(cfg.get("maintain_day_priority", cfg["day_priority"]))
        rotate_from = cfg.get("maintain_priority_rotate_from", 2)
        tail = priority[rotate_from:]
        if len(tail) > 1:
            shift = snap.now.timetuple().tm_yday % len(tail)
            tail = tail[shift:] + tail[:shift]
        priority = priority[:rotate_from] + tail
        evening_min_soc = cfg.get("maintain_evening_min_soc", 60)
        night_min_soc = cfg.get("maintain_night_min_soc", 85)
        evening_room = cfg.get("maintain_evening_room", "living")
        night_room = cfg.get("maintain_night_room", "living")
        # SoC-gated baselines. Below threshold the baseline is empty and the
        # bank rests. snap.soc == 0.0 (EG4 sensor unavailable) => empty too,
        # which is the safe default.
        night_min = [night_room] if snap.soc > night_min_soc else []
        evening_min = [evening_room] if snap.soc > evening_min_soc else []
        return {
            "night_min": night_min,
            "evening_min": evening_min,
            "priority": priority,
            "comfort_target_f": cfg.get("maintain_comfort_target_f", 80),
            "outdoor_hot": cfg.get(
                "maintain_unsensored_assume_hot_above_outdoor_f", 85,
            ),
            "max_total": cfg.get("maintain_max_acs_total", 3),
            "evening_extras": list(cfg.get("maintain_evening_extra_required", [])),
            "mode_label": "MAINTAIN",
        }
    if snap.unoccupied:
        priority = list(cfg["day_priority"])
        if priority:
            shift = snap.now.timetuple().tm_yday % len(priority)
            priority = priority[shift:] + priority[:shift]
        night_min = list(cfg.get("unoccupied_night_min_acs", []))
        return {
            "night_min": night_min,
            "evening_min": list(cfg.get("unoccupied_evening_min_acs", night_min)),
            "priority": priority,
            "comfort_target_f": cfg.get("unoccupied_comfort_target_f", cfg["comfort_target_f"]),
            "outdoor_hot": cfg.get(
                "unoccupied_unsensored_assume_hot_above_outdoor_f",
                cfg["unsensored_assume_hot_above_outdoor_f"],
            ),
            "max_total": cfg.get("unoccupied_max_acs_total"),
            "evening_extras": list(cfg.get("unoccupied_evening_extra_required", [])),
            "mode_label": "UNOCC",
        }
    if getattr(snap, "party_mode", False):
        # Party mode: always run common areas + a lower comfort target so
        # rooms feel actively cool. Bedrooms too, since we're not filtering
        # out night_min.
        night_min = list(cfg.get("party_night_min_acs",
                                 cfg["night_min_acs"] + ["living", "dining"]))
        return {
            "night_min": night_min,
            "evening_min": list(cfg.get("party_evening_min_acs", night_min)),
            "priority": list(cfg["day_priority"]),
            "comfort_target_f": cfg.get("party_comfort_target_f", 75),
            "outdoor_hot": cfg["unsensored_assume_hot_above_outdoor_f"],
            "max_total": None,
            "evening_extras": list(cfg.get("party_evening_extra_required", night_min)),
            "mode_label": "PARTY",
        }
    night_min = list(cfg["night_min_acs"])
    # day_min_acs: which ACs are forced ON during the DAY period. Defaults
    # to night_min_acs so existing configs keep their behaviour. Set to a
    # different list (or []) to have a separate day-time baseline -- lets
    # you say "at night keep master+kyle+guest, but during the day let
    # the scheduler decide who runs based on day_priority alone."
    day_min = list(cfg.get("day_min_acs", night_min))
    # evening_min falls back to night_min if not explicitly configured, so
    # existing setups keep their behaviour. Explicit evening_min lets you
    # run FEWER bedrooms during the "family up but sun gone" window.
    evening_min = list(cfg.get("evening_min_acs", night_min))

    # Occupancy overlay: bedrooms whose input_boolean.bedroom_<room>_occupied
    # toggle is OFF drop out of night_min and evening_min. day_min is left
    # alone -- it's for daytime always-on rooms, not bedrooms tied to
    # occupancy. Rooms not listed in occupancy_entity_for_room are treated
    # as implicitly occupied, so omitting the config key keeps prior
    # behaviour. See setup_bedroom_occupancy_helpers.py for the toggles.
    #
    # A per-bedroom time-of-day window (occupancy_window_entities_for_room)
    # further restricts to hours the room is actually in use -- so kyle's
    # room isn't cooled until his window opens (e.g. 22:00) even if his
    # toggle is on. Rooms without a window configured are considered
    # always in-window.
    occ_configured: set[str] = getattr(snap, "occupancy_configured", set()) or set()
    occupied: set[str] = getattr(snap, "occupied_bedrooms", set()) or set()
    win_configured: set[str] = getattr(snap, "occupancy_window_configured", set()) or set()
    in_window: set[str] = getattr(snap, "in_occupancy_window", set()) or set()

    def _toggle_ok(r: str) -> bool:
        return r not in occ_configured or r in occupied

    def _window_ok(r: str) -> bool:
        return r not in win_configured or r in in_window

    # Reason categorization: distinguish "toggle off" from "outside window"
    # so the /smart_ac output tells the user which one to change.
    excluded_by_toggle: list[str] = []
    excluded_by_window: list[str] = []
    for r in sorted(set(night_min) | set(evening_min)):
        if not _toggle_ok(r):
            excluded_by_toggle.append(r)
        elif not _window_ok(r):
            excluded_by_window.append(r)

    night_min = [r for r in night_min if _toggle_ok(r) and _window_ok(r)]
    evening_min = [r for r in evening_min if _toggle_ok(r) and _window_ok(r)]

    return {
        "night_min": night_min,
        "day_min": day_min,
        "evening_min": evening_min,
        "priority": list(cfg["day_priority"]),
        "comfort_target_f": cfg["comfort_target_f"],
        "outdoor_hot": cfg["unsensored_assume_hot_above_outdoor_f"],
        "max_total": None,
        "evening_extras": list(cfg.get("evening_extra_required", [])),
        "excluded_by_toggle": excluded_by_toggle,
        "excluded_by_window": excluded_by_window,
        "mode_label": "OCC",
    }


def in_evening_period(snap: Snapshot, effective_end: dt.datetime, cfg: dict) -> bool:
    """True when we're past the solar day's end but before the configured
    bedtime_hour (local). Used to keep family-area ACs running when the
    house is still occupied but the sun is gone."""
    if "bedtime_hour" not in cfg:
        return False
    local_now = snap.now.astimezone()
    bt = local_now.replace(
        hour=cfg["bedtime_hour"], minute=0, second=0, microsecond=0
    )
    # Roll forward if bedtime_hour is a "next morning" time (e.g. 1am for late
    # nights): when bedtime_hour < 12 we assume the user means tomorrow morning.
    if bt < local_now and cfg["bedtime_hour"] < 12:
        bt = bt + dt.timedelta(days=1)
    return local_now > effective_end and local_now < bt


def battery_kwh(cfg: dict) -> float:
    return cfg["battery_ah"] * cfg["battery_nominal_v"] / 1000.0


# SoC hysteresis on recovery: to LEAVE a shed step you must climb
# below_soc + this delta. Prevents rapid oscillation right on a threshold.
SOC_SHED_RECOVERY_DELTA = 3.0


def apply_soc_safety(
    target: set[str],
    snap: Snapshot,
    sched: SchedulerState,
    cfg: dict,
    reasons: dict[str, str],
) -> set[str]:
    """SoC-based safety net that incrementally sheds AC rooms as the battery
    drops through configured thresholds.

    Configured via ``cfg["soc_shed_schedule"]`` -- a list of steps like:

        [
          {"below_soc": 40, "keep_max": null,
           "note": "Battery below 40% -- monitoring."},
          {"below_soc": 30, "keep_max": 1,
           "note": "Battery at 30% -- keeping only the highest-priority AC."},
          {"below_soc": 20, "keep_max": 0,
           "note": "CRITICAL: battery at 20%. All ACs off. Intervene."},
        ]

    - ``keep_max=null`` (or missing): monitoring only, no cap change. Still
      fires a Telegram warning on threshold entry.
    - ``keep_max=N``: shed until at most N rooms remain in ``target``,
      dropping by REVERSE ``day_priority`` (lowest priority first, so
      ``living`` and ``master`` survive longest).
    - ``keep_max=0``: shed everything.

    ``target`` and ``reasons`` are the ones from ``decide()`` post-mode
    selection. This applies AFTER mode/max_total/charge_boost logic but
    BEFORE explicit user overrides -- a user's ``/override`` pin still
    wins, matching "user knows best when they've explicitly told us".

    Notifications fire exactly once per threshold transition (both descent
    and recovery), gated by hysteresis of ``SOC_SHED_RECOVERY_DELTA``.
    They're stored on ``sched.pending_notification`` for the tick loop to
    push (Telegram, subject to ``snap.notify_telegram``). The persisted
    step index in ``sched.soc_shed_step_idx`` lets the check work across
    tick loop restarts.

    Fail-safe intent: if ``snap.soc`` reads as ``0`` because the EG4
    integration went stale (the exact failure mode from 2026-07-18), the
    schedule engages its most-restrictive step and everything sheds --
    which is what we want when we can't read the battery.
    """
    schedule = cfg.get("soc_shed_schedule") or []
    if not schedule:
        return target

    # Order ascending by below_soc so index 0 is the MOST restrictive.
    ordered = sorted(schedule, key=lambda s: s.get("below_soc", 0))

    prev_idx = sched.soc_shed_step_idx

    # Pick the most-restrictive step whose threshold is currently met,
    # with hysteresis: to LEAVE a step you have to climb above its
    # `below_soc + SOC_SHED_RECOVERY_DELTA`.
    active_idx: int | None = None
    for i, step in enumerate(ordered):
        thr = step.get("below_soc", 0)
        was_here_or_deeper = prev_idx is not None and i >= prev_idx
        if was_here_or_deeper:
            if snap.soc <= thr + SOC_SHED_RECOVERY_DELTA:
                active_idx = i
                break
        else:
            if snap.soc <= thr:
                active_idx = i
                break

    sched.soc_shed_step_idx = active_idx

    # Transition notification -- fires on ANY change (deeper OR lighter).
    if active_idx != prev_idx:
        if active_idx is None:
            # Full recovery: we're above the lightest threshold.
            recovered_from = ordered[prev_idx] if prev_idx is not None else None
            recovered_thr = (
                recovered_from.get("below_soc") if recovered_from else "?"
            )
            sched.pending_notification = (
                f"[safety] SoC recovered to {snap.soc:.0f}% "
                f"(above the {recovered_thr}% shed threshold). "
                f"Smart AC safety released."
            )
        else:
            step = ordered[active_idx]
            note = step.get("note") or (
                f"SoC {snap.soc:.0f}% <= {step.get('below_soc')}% shed threshold"
            )
            sched.pending_notification = (
                f"[safety] SoC {snap.soc:.0f}%: {note}"
            )

    if active_idx is None:
        return target

    step = ordered[active_idx]
    keep_max = step.get("keep_max")
    if keep_max is None:
        # Monitoring step -- no shed, just the warning above.
        return target

    if len(target) <= keep_max:
        return target

    # Shed by REVERSE day_priority. day_priority lists rooms
    # highest-priority first; keep the earliest `keep_max` of those.
    priority_order = list(cfg.get("day_priority", []))

    def rank(r: str) -> int:
        try:
            return priority_order.index(r)
        except ValueError:
            return len(priority_order)  # unknown rooms go last

    by_priority = sorted(target, key=rank)
    kept = set(by_priority[:keep_max])
    dropped = set(target) - kept
    for r in dropped:
        reasons[r] = (
            f"shed (SoC safety: {snap.soc:.0f}% <= "
            f"{step.get('below_soc')}%, keep_max={keep_max})"
        )
    return kept


def _update_tick_counters(snap: Snapshot, sched: SchedulerState) -> None:
    """Per-tick maintenance of persisted counters used by boost.

    - today_peak_pv_w: max PV wattage observed today. Reset when the
      local calendar date rolls over. The value is meaningful only
      when it was captured with a non-full bank (PV curtails at 100%
      SoC); we accept the noise because a full-bank day would already
      have shown its peak PV earlier while charging.
    - boost_backoff_counter: reset here on the up-swing; incremented
      only inside boost_conditions_met() when the SoC-drop trigger
      fires. Zeroed when SoC recovers above the exit hysteresis.
    """
    today = snap.now.astimezone().date().isoformat()
    if sched.today_date != today:
        sched.today_date = today
        sched.today_peak_pv_w = 0.0
    if snap.pv_power_w > sched.today_peak_pv_w:
        sched.today_peak_pv_w = float(snap.pv_power_w)


def boost_conditions_met(
    snap: Snapshot, sched: SchedulerState, cfg: dict,
) -> tuple[bool, str]:
    """Evaluate the boost entry gate. Returns (allow, reason_if_blocked).

    Boost is an OPT-IN overlay on top of maintain mode that raises the
    cap so we can burn excess sun into more AC load when the bank is
    already full. All of the following must be true:

      1. snap.maintain_mode AND snap.boost_mode AND snap.unoccupied
      2. snap.soc >= boost_min_soc (default 100 -- bank is full)
      3. In the boost time window (default: sunrise+2h .. sunset-90min)
      4. sched.today_peak_pv_w >= boost_min_peak_pv_w (default 8000 --
         we've PROVEN the sun is strong today; instant PV is not a
         valid signal because it curtails at 100% SoC)
      5. Weather forecast condition is not in boost_weather_block_conditions
         (default: rainy / pouring / snowy / fog / cloudy)

    Backoff: once active, if snap.soc drops below boost_backoff_soc
    (default 95) we increment sched.boost_backoff_counter. Once it hits
    boost_backoff_ticks (default 2), boost disengages. The counter
    resets when SoC climbs back above boost_backoff_soc + hysteresis
    (SOC_SHED_RECOVERY_DELTA, i.e. 98% by default) so a single dip
    doesn't cause permanent disable.
    """
    # (1) opt-in + occupancy gate
    if not (snap.maintain_mode and snap.boost_mode and snap.unoccupied):
        return False, "not in maintain+boost+unoccupied mode"

    # Backoff hysteresis: reset counter when SoC recovers well past
    # the threshold. If we're currently in backoff-active state, stay
    # blocked until we recover.
    backoff_soc = cfg.get("boost_backoff_soc", 95)
    if snap.soc >= backoff_soc + SOC_SHED_RECOVERY_DELTA:
        sched.boost_backoff_counter = 0
    if sched.boost_backoff_counter >= cfg.get("boost_backoff_ticks", 2):
        return False, (
            f"boost backoff active (SoC hasn't recovered above "
            f"{backoff_soc + SOC_SHED_RECOVERY_DELTA}%)"
        )

    # (2) bank full enough
    min_soc = cfg.get("boost_min_soc", 100)
    if snap.soc < min_soc:
        return False, f"SoC {snap.soc:.0f}% < boost_min_soc {min_soc}%"

    # (3) time window (sun-relative so it adapts seasonally)
    win_after_sunrise = dt.timedelta(minutes=cfg.get("boost_window_min_after_sunrise", 120))
    win_before_sunset = dt.timedelta(minutes=cfg.get("boost_window_min_before_sunset", 90))
    win_start = snap.sunrise + win_after_sunrise
    win_end = snap.sunset - win_before_sunset
    if not (win_start <= snap.now <= win_end):
        return False, (
            f"outside boost window "
            f"[{win_start.astimezone().strftime('%H:%M')}, "
            f"{win_end.astimezone().strftime('%H:%M')}]"
        )

    # (4) sun strong today (PV proven via earlier peak, not curtailed instant reading)
    min_peak = cfg.get("boost_min_peak_pv_w", 8000)
    if sched.today_peak_pv_w < min_peak:
        return False, (
            f"today's peak PV {sched.today_peak_pv_w:.0f}W < "
            f"boost_min_peak_pv_w {min_peak}W"
        )

    # (5) weather forecast
    bad = set(cfg.get("boost_weather_block_conditions", [
        "rainy", "pouring", "snowy", "fog", "cloudy",
    ]))
    cond = (snap.weather_condition or "").lower()
    if cond in bad:
        return False, f"weather is {cond!r} (in block list)"
    if not cond:
        # Unavailable / unconfigured — refuse boost to be safe rather
        # than trust a stale forecast.
        return False, "weather entity unavailable — boost blocked for safety"

    # Once we're actively boosting, track SoC dips so we can bail if
    # load consistently outstrips PV. This lives here (not in a
    # separate helper) so entry+exit accounting is in one place.
    if snap.soc < backoff_soc:
        sched.boost_backoff_counter += 1
        max_ticks = cfg.get("boost_backoff_ticks", 2)
        if sched.boost_backoff_counter >= max_ticks:
            return False, (
                f"boost backoff triggered: SoC {snap.soc:.0f}% < "
                f"{backoff_soc}% for {sched.boost_backoff_counter} consecutive ticks"
            )

    return True, "boost active"


def decide(snap: Snapshot, sched: SchedulerState, cfg: dict) -> tuple[
    dict[str, bool], str, dict[str, str]
]:
    """Returns (target_on_off_per_room, mode_string, per_room_reason)."""
    _update_tick_counters(snap, sched)
    eff = effective_params(snap, cfg)
    # Boost: raise the cap when opt-in conditions are met. Only meaningful
    # for maintain mode (checked inside boost_conditions_met). Keep the
    # verdict so we can log/expose it via publish_status.
    boost_active, boost_reason = boost_conditions_met(snap, sched, cfg)
    sched.boost_last_active = boost_active
    sched.boost_last_reason = boost_reason
    if boost_active:
        eff["max_total"] = cfg.get(
            "maintain_boost_max_acs_total", 5,
        )
        eff["mode_label"] = "BOOST"
    night_min = eff["night_min"]
    evening_min = eff["evening_min"]
    priority = eff["priority"]
    comfort_target_f = eff["comfort_target_f"]
    outdoor_hot = eff["outdoor_hot"]
    max_total = eff["max_total"]
    occ_label = eff["mode_label"]
    evening_extras = eff["evening_extras"]
    # day_min may differ from night_min (see effective_params). If not set
    # in cfg it falls back to night_min so nothing changes for existing
    # configs.
    day_min = eff.get("day_min", night_min)

    # Universe = ALL rooms we might toggle (config defaults to occupied set so
    # we never lose track of an AC even in unoccupied mode).
    all_rooms = sorted(
        set(cfg["night_min_acs"]) | set(cfg["day_priority"])
        | set(night_min) | set(day_min) | set(priority)
    )

    morning = dt.timedelta(minutes=cfg["sun_offset_morning_min"])
    evening = dt.timedelta(minutes=cfg["sun_offset_evening_min"])
    effective_start = snap.sunrise + morning
    effective_end = snap.sunset - evening

    reasons: dict[str, str] = {}

    # Seed reasons for bedrooms the occupancy overlay filtered out. Set
    # before mode-specific loops so downstream `if r not in reasons` guards
    # preserve this label rather than overwriting with a mode-generic
    # "skipped (NIGHT: ...)" that hides the real cause. Two distinct buckets
    # tell the user which control to change:
    #   - toggle: flip input_boolean.bedroom_<room>_occupied
    #   - window: adjust the from/to input_datetime helpers
    for r in eff.get("excluded_by_toggle", []):
        reasons[r] = "unoccupied (bedroom occupancy toggle off)"
    for r in eff.get("excluded_by_window", []):
        reasons[r] = "outside occupancy window (bedroom_<room>_occupied_from/_to)"

    # Mode determination. EVENING is a special "night-like" mode: past the
    # solar day but before bedtime, so still occupied, so we keep
    # family-area extras going on top of night_min.
    is_evening = in_evening_period(snap, effective_end, cfg)
    if snap.now < effective_start or (snap.now > effective_end and not is_evening):
        mode = "NIGHT"
    elif is_evening:
        mode = "EVENING"
    elif snap.soc >= cfg["soc_target_at_dark"]:
        mode = "SURPLUS"
    elif snap.battery_power_w <= 0:
        mode = "DEFICIT"
    else:
        time_until_dark_h = (effective_end - snap.now).total_seconds() / 3600
        kwh_needed = (cfg["soc_target_at_dark"] - snap.soc) * battery_kwh(cfg) / 100
        kwh_projected = (snap.battery_power_w / 1000) * time_until_dark_h
        mode = "ON_TRACK" if kwh_projected >= kwh_needed else "CHARGE_BEHIND"

    # Build target set based on mode
    def needs(r):
        return room_needs_cooling(r, snap, comfort_target_f, outdoor_hot)

    if mode == "NIGHT":
        target = set(night_min)
        for r in priority:
            reasons[r] = "skipped (NIGHT: after bedtime / before sunrise)"
    elif mode == "DEFICIT":
        target = set(day_min)
        for r in priority:
            reasons[r] = "skipped (DEFICIT: battery is discharging during the day)"
    elif mode == "CHARGE_BEHIND":
        target = set(day_min)
        for r in priority:
            reasons[r] = "skipped (CHARGE_BEHIND: won't reach SoC target by sunset)"
    elif mode == "EVENING":
        # Family still up but solar gone. Target = evening_min + evening_extras.
        # evening_min is usually smaller than night_min (only master bedroom
        # required, not kyle/guest, since kids/guests are up in family areas).
        # night_min re-engages when we cross bedtime_hour into NIGHT.
        target = set(evening_min) | set(evening_extras)
        for r in evening_min:
            if r not in reasons:
                reasons[r] = "added (EVENING: in evening_min_acs)"
        for r in evening_extras:
            reasons[r] = "added (EVENING: in evening_extra_required)"
        # Bedrooms in night_min but NOT in evening_min get an explicit skip
        # reason so the report says why kyle / guest are off during evening.
        for r in night_min:
            if r not in target:
                reasons[r] = "skipped (EVENING: not in evening_min_acs; only required after bedtime)"
        for r in priority:
            if r in target:
                continue
            reasons[r] = "skipped (EVENING: past solar day, not in evening_extra_required)"
    elif mode == "ON_TRACK":
        target = set(day_min)
        for r in priority:
            if r in target:
                continue
            note = _temp_note(r, snap, comfort_target_f, outdoor_hot)
            if needs(r) and len(target) < len(day_min) + 1:
                target.add(r)
                reasons[r] = f"added (ON_TRACK: 1-extra slot, room needs cooling{note})"
            elif not needs(r):
                reasons[r] = f"skipped (ON_TRACK: room already comfortable{note})"
            else:
                reasons[r] = (
                    f"skipped (ON_TRACK: 1-extra slot already taken, "
                    f"room WOULD need cooling{note})"
                )
    else:  # SURPLUS
        target = set(day_min)
        for r in priority:
            note = _temp_note(r, snap, comfort_target_f, outdoor_hot)
            if needs(r):
                target.add(r)
                reasons[r] = f"added (SURPLUS: SoC at target, room needs cooling{note})"
            else:
                reasons[r] = f"skipped (SURPLUS: room already comfortable{note})"

    # Active occupancy window overrides mode default. A bedroom that has
    # BOTH a toggle AND a window configured, is currently toggled ON, and
    # is currently inside its window is treated as "actively in use right
    # now" -- force-add it to the target regardless of mode.
    #
    # Why this exists: without this override, a bedroom stated as "in use
    # until 08:00" would still get turned off by DEFICIT / CHARGE_BEHIND
    # in the morning (empty day_min), because the occupancy overlay is
    # otherwise only a NEGATIVE filter on night_min / evening_min. Users
    # who go to the trouble of configuring a window expect it to mean
    # "keep cooling this room while I'm in it", so force-include matches
    # their mental model.
    #
    # Applies to normal modes only -- CHARGE_BOOST is an explicit user
    # "please charge" opt-out that trumps everything (handled below).
    # If the bedroom is already in target (mode already wanted it on), we
    # keep the mode-specific reason for clarity.
    occ_configured = getattr(snap, "occupancy_configured", set()) or set()
    occupied = getattr(snap, "occupied_bedrooms", set()) or set()
    win_configured = getattr(snap, "occupancy_window_configured", set()) or set()
    in_window = getattr(snap, "in_occupancy_window", set()) or set()
    for r in sorted(occ_configured & win_configured):
        if r in occupied and r in in_window and r not in target:
            target.add(r)
            reasons[r] = "added (occupancy window active)"

    # Hard cap (unoccupied mode): drop lowest-priority extras until under cap.
    # night_min stays no matter what (configurable, usually empty in unoccupied).
    if max_total is not None and len(target) > max_total:
        keep = list(night_min)
        for r in priority:
            if r in target and len(keep) < max_total:
                keep.append(r)
                continue
            if r in target:
                target.discard(r)
                reasons[r] = f"skipped (unoccupied cap {max_total} reached)"
        target = set(keep)

    # CHARGE_BOOST: user has asked "for the next N hours, favor charging."
    # Override target back to day_min only (no extras), regardless of the
    # mode we just computed. Skip during NIGHT / EVENING -- the family
    # comfort case dominates when the sun is already gone.
    if snap.charge_boost and mode not in ("NIGHT", "EVENING"):
        old_mode = mode
        mode = f"CHARGE_BOOST({old_mode})"
        boost_until_hm = snap.charge_boost_until.astimezone().strftime("%H:%M")
        skipped_note = (
            f"skipped (CHARGE_BOOST until {boost_until_hm}: user asked to favor charging)"
        )
        target = set(day_min)
        for r in all_rooms:
            if r not in day_min:
                reasons[r] = skipped_note

    # night_min reasons (and unoccupied label hint)
    for r in night_min:
        if r not in reasons:
            reasons[r] = f"night_min ({occ_label.lower()})"
    # day_min reasons that survived (during DAY sub-modes)
    for r in day_min:
        if r not in reasons:
            reasons[r] = f"day_min ({occ_label.lower()})"
    # Rooms outside any mode list (shouldn't happen, but log)
    for r in all_rooms:
        if r not in reasons:
            reasons[r] = "skipped (not in active priority or day_min/night_min)"

    # Weather annotation. If the forecast says PV is / will be materially
    # depressed, prepend a note to every reason so the report and Telegram
    # replies mention it. Purely informational -- decisions themselves
    # already account for actual live PV via the mode computation.
    weather_note = _weather_note(snap)
    if weather_note:
        for r in list(reasons.keys()):
            reasons[r] = f"[{weather_note}] {reasons[r]}"

    # SoC safety net. Applied AFTER mode-specific target selection but BEFORE
    # the explicit-override loop below, so a user who has manually pinned a
    # room via /override still wins (the safety warns via Telegram; the user
    # can react manually). Also updates `reasons` for shed rooms and sets
    # `sched.pending_notification` on threshold transitions.
    target = apply_soc_safety(target, snap, sched, cfg, reasons)

    # Cold-start baseline of last_action_at so future ticks can distinguish
    # our writes from external ones. We no longer WRITE to
    # manual_override_until (auto-detect removed) but keep the last_action_at
    # tracking so we don't accidentally reintroduce the auto-pin behaviour.
    for r in all_rooms:
        if sched.get_dt(sched.last_action_at, r) is None:
            sched.last_action_at[r] = snap.now.isoformat()

    final: dict[str, bool] = {}
    for r in all_rooms:
        # Only explicit user overrides (via input_datetime) hold. The old
        # "auto-detect a manual toggle and pin for 30 min" heuristic was
        # removed -- it fought with the explicit override system (setting an
        # /override on a room ALSO flipped the input_boolean, and the auto
        # detection saw that flip as a raw user action, extending the pin
        # by 30 min past the requested time). Users who want a 30-min hold
        # can use /override <room> for 30m.
        explicit = snap.explicit_override_until.get(r)
        if explicit and snap.now < explicit:
            final[r] = snap.ac_on[r]
            reasons[r] = (
                f"user override until {explicit.astimezone().strftime('%H:%M')}"
            )
            continue
        final[r] = r in target

    return final, mode, reasons


# ----------------------------------------------------------------- apply


def apply_targets(
    target: dict[str, bool], snap: Snapshot, sched: SchedulerState, cfg: dict
) -> list[tuple[str, str]]:
    """Issue input_boolean.turn_on/off for rooms where target differs from current,
    subject to hysteresis. Returns list of (room, action) for log."""
    actions = []
    for room, want_on in target.items():
        currently_on = snap.ac_on[room]
        if want_on == currently_on:
            continue
        last = snap.ac_last_changed.get(room, snap.now - dt.timedelta(days=1))
        elapsed_min = (snap.now - last).total_seconds() / 60
        if want_on and elapsed_min < cfg["min_off_minutes"]:
            continue  # too soon to turn on
        if not want_on and elapsed_min < cfg["min_on_minutes"]:
            continue  # too soon to turn off
        svc = "turn_on" if want_on else "turn_off"
        ha_call(cfg, "input_boolean", svc, {"entity_id": f"input_boolean.ac_{room}"})
        sched.last_action_at[room] = snap.now.isoformat()
        actions.append((room, svc))
    return actions


# ----------------------------------------------------------------- status sensor


def log_decision(
    snap: Snapshot,
    mode: str,
    target: dict[str, bool],
    actions: list[tuple[str, str]],
    reasons: dict[str, str],
) -> None:
    """Append one JSON record to decisions.log (rotates at 10MB)."""
    rec = {
        "ts": snap.now.isoformat(),
        "mode": mode,
        "soc": round(snap.soc, 1),
        "battery_power_w": round(snap.battery_power_w),
        "pv_power_w": round(snap.pv_power_w),
        "load_w": round(snap.load_w),
        "outdoor_f": round(snap.outdoor_f, 1),
        "indoor_f": {k: round(v, 1) for k, v in snap.indoor_f.items()},
        "ac_on": dict(snap.ac_on),
        "enabled": snap.enabled,
        "unoccupied": snap.unoccupied,
        "maintain_mode": getattr(snap, "maintain_mode", False),
        "boost_mode": getattr(snap, "boost_mode", False),
        "target": {r: on for r, on in target.items()},
        "target_on": sorted([r for r, on in target.items() if on]),
        "actions": [f"{r}:{a}" for r, a in actions],
        "reasons": reasons,
    }
    _decisions_logger.info(json.dumps(rec, default=str))
    # Mirror to SQLite for long-term queries. Best effort -- a DB failure
    # doesn't affect the tick.
    conn = _stats_conn()
    if conn is not None:
        try:
            _stats.insert_decision(conn, rec)  # type: ignore
        except Exception as e:
            logging.warning("stats.insert_decision failed: %s", e)
        finally:
            try:
                conn.close()
            except Exception:
                pass


def push_logbook(cfg: dict, message: str, entity_id: str | None = None) -> None:
    """Push a human-readable entry to HA's logbook (visible in HA UI -> Logbook).
    Used for mode transitions and actions so the logbook shows meaningful events
    without being spammed every tick."""
    body: dict = {"name": "Smart AC", "message": message}
    if entity_id:
        body["entity_id"] = entity_id
    try:
        ha_call(cfg, "logbook", "log", body)
    except Exception as e:
        logging.warning("logbook push failed: %s", e)


def push_telegram(cfg: dict, message: str) -> None:
    """Send a Telegram message via notify.send_message. Caller decides
    when -- this is just the wire."""
    target = cfg.get("notify_target")
    if not target:
        return
    try:
        ha_call(cfg, "notify", "send_message", {
            "entity_id": target,
            "message": message,
        })
    except Exception as e:
        logging.warning("telegram push failed: %s", e)


OBSERVATIONS_LOG = pathlib.Path(os.environ.get(
    "SMART_AC_OBSERVATIONS_LOG",
    str(pathlib.Path.home() / "smart_ac" / "observations.jsonl"),
))
OBSERVATION_LAG_MIN = int(os.environ.get("OBSERVATION_LAG_MIN", "3"))
OBSERVATION_MAX_AGE_MIN = int(os.environ.get("OBSERVATION_MAX_AGE_MIN", "20"))


# Optional SQLite mirror. If stats.py can't be imported (e.g. running an
# old checkout where the module doesn't exist), gracefully fall back to
# JSONL-only. Every DB write is best-effort and wrapped in try/except so
# a bad DB never breaks the tick loop.
try:
    from . import stats as _stats  # type: ignore
except (ImportError, ValueError):
    try:
        import stats as _stats  # type: ignore
    except ImportError:
        _stats = None  # type: ignore


def _stats_conn():
    if _stats is None:
        return None
    try:
        conn = _stats.connect()
        _stats.init(conn)
        return conn
    except Exception as e:
        logging.warning("stats DB unavailable: %s", e)
        return None


def snap_to_dict(snap: Snapshot, mode: str | None = None) -> dict:
    """Compact serialisable snapshot for observation records."""
    return {
        "ts": snap.now.astimezone(dt.timezone.utc).isoformat(),
        "load_w": int(snap.load_w),
        "pv_power_w": int(snap.pv_power_w),
        "battery_power_w": int(snap.battery_power_w),
        "soc": round(snap.soc, 1),
        "outdoor_f": round(snap.outdoor_f, 1),
        "indoor_f": {k: round(v, 1) for k, v in snap.indoor_f.items()},
        "ac_on": dict(snap.ac_on),
        "mode": mode,
    }


def calibration_expected_delta(actions: list[tuple[str, str]], cfg: dict) -> dict:
    """Return the expected load delta (W) if the calibration values held
    perfectly. Positive delta = load should have gone UP.
    Pulled from sensor.smart_ac_calibration if available, else uses
    ac_power_estimate_w as fallback."""
    default_w = float(cfg.get("ac_power_estimate_w", 1000))
    per_room_w = {}
    try:
        calib = ha_get(cfg, "/api/states/sensor.smart_ac_calibration")
        results = ((calib or {}).get("attributes") or {}).get("results") or {}
        for room, info in results.items():
            if isinstance(info, dict) and info.get("note") == "ok":
                per_room_w[room] = int(info.get("delta_w", default_w))
    except Exception:
        pass

    per_action_expected: list[dict] = []
    total_delta = 0
    for room, svc in actions:
        w = per_room_w.get(room, int(default_w))
        source = "measured" if room in per_room_w else "default"
        signed = w if svc == "turn_on" else -w
        total_delta += signed
        per_action_expected.append({
            "room": room, "action": svc,
            "expected_delta_w": signed,
            "watts_source": source,
        })
    return {
        "total_expected_delta_w": total_delta,
        "per_action": per_action_expected,
    }


def enqueue_observation(
    sched: SchedulerState,
    snap: Snapshot,
    mode: str,
    reasons: dict[str, str],
    actions: list[tuple[str, str]],
    cfg: dict,
) -> None:
    """Record the pre-action state + action list so a later tick can
    measure the after-state and compute deltas. Called from the tick
    loop only when actions actually fired."""
    if not actions:
        return
    entry = {
        "ts_action": snap.now.astimezone(dt.timezone.utc).isoformat(),
        "actions": [
            {"room": r, "action": s, "reason": reasons.get(r, "?"), "mode": mode}
            for (r, s) in actions
        ],
        "before": snap_to_dict(snap, mode),
        "expected": calibration_expected_delta(actions, cfg),
    }
    sched.pending_observations.append(entry)


def process_observations(sched: SchedulerState, snap: Snapshot, mode: str) -> None:
    """Consume any pending observations that are old enough to measure.
    For each, compute deltas against the current snapshot, write one
    JSON line to observations.jsonl, and drop the pending entry.
    Also drops entries older than OBSERVATION_MAX_AGE_MIN as stale
    (e.g. after a long outage), rather than measuring against an
    unrelated snapshot."""
    if not sched.pending_observations:
        return
    now = snap.now
    still_pending: list[dict] = []
    OBSERVATIONS_LOG.parent.mkdir(parents=True, exist_ok=True)
    for entry in sched.pending_observations:
        try:
            ts_action = parse_dt(entry["ts_action"])
        except Exception:
            continue
        age_min = (now - ts_action).total_seconds() / 60
        if age_min < OBSERVATION_LAG_MIN:
            still_pending.append(entry)
            continue
        if age_min > OBSERVATION_MAX_AGE_MIN:
            logging.info("dropping stale observation (age %.1fm > %d): actions=%s",
                         age_min, OBSERVATION_MAX_AGE_MIN,
                         [(a["room"], a["action"]) for a in entry["actions"]])
            continue

        before = entry["before"]
        after = snap_to_dict(snap, mode)
        deltas = {
            "load_w": after["load_w"] - before["load_w"],
            "battery_power_w": after["battery_power_w"] - before["battery_power_w"],
            "pv_power_w": after["pv_power_w"] - before["pv_power_w"],
            "soc": round(after["soc"] - before["soc"], 2),
            "outdoor_f": round(after["outdoor_f"] - before["outdoor_f"], 1),
            "indoor_f": {
                r: round(after["indoor_f"].get(r, 0) - before["indoor_f"].get(r, 0), 1)
                for r in set(before["indoor_f"]) | set(after["indoor_f"])
            },
        }
        expected_delta = entry["expected"].get("total_expected_delta_w", 0)
        obs = {
            "ts_observed": now.astimezone(dt.timezone.utc).isoformat(),
            "age_min": round(age_min, 1),
            "actions": entry["actions"],
            "before": before,
            "after": after,
            "deltas": deltas,
            "expected": entry["expected"],
            "delta_vs_expected_w": deltas["load_w"] - expected_delta,
        }
        try:
            with OBSERVATIONS_LOG.open("a") as f:
                f.write(json.dumps(obs, default=str) + "\n")
            logging.info(
                "observation: %s -> load %+dW (expected %+dW, diff %+dW), soc %+.2f%%",
                ", ".join(f"{a['action']}:{a['room']}" for a in entry["actions"]),
                deltas["load_w"],
                expected_delta,
                deltas["load_w"] - expected_delta,
                deltas["soc"],
            )
        except Exception as e:
            logging.warning("failed to write observation: %s", e)
        # Mirror to SQLite. Best effort.
        conn = _stats_conn()
        if conn is not None:
            try:
                _stats.insert_observation(conn, obs)  # type: ignore
            except Exception as e:
                logging.warning("stats.insert_observation failed: %s", e)
            finally:
                try:
                    conn.close()
                except Exception:
                    pass
    sched.pending_observations = still_pending


def publish_status(
    snap: Snapshot,
    mode: str,
    target: dict[str, bool],
    actions: list[tuple[str, str]],
    reasons: dict[str, str],
    cfg: dict,
    sched: SchedulerState | None = None,
) -> None:
    # SoC safety plan block. Consumers (iOS app, SolarSage widget) render
    # this as "what will smart_ac do if the battery keeps dropping?" -- the
    # active tier plus the next thresholds that will fire.
    shed_block = _safety_plan_attrs(snap, sched, cfg)

    # Human-readable "current intent" sentence. Same info the log line
    # captures, but shaped for a UI card. Kept in publish_status so both
    # the iOS app and SolarSage read one blob rather than reinventing.
    intent = _intent_summary(snap, mode, target, cfg, shed_block)

    state_attrs = {
        "mode": mode,
        "soc": round(snap.soc, 1),
        "battery_power_w": round(snap.battery_power_w),
        "pv_power_w": round(snap.pv_power_w),
        "load_w": round(snap.load_w),
        "outdoor_f": round(snap.outdoor_f, 1),
        "indoor_f": {k: round(v, 1) for k, v in snap.indoor_f.items()},
        "enabled": snap.enabled,
        "unoccupied": snap.unoccupied,
        "maintain_mode": getattr(snap, "maintain_mode", False),
        "boost_mode": getattr(snap, "boost_mode", False),
        "boost_active": bool(sched and getattr(sched, "boost_last_active", False)),
        "boost_reason": (sched.boost_last_reason if sched and getattr(sched, "boost_last_reason", None) else "not evaluated"),
        "today_peak_pv_w": (round(sched.today_peak_pv_w) if sched and getattr(sched, "today_peak_pv_w", None) else 0),
        "weather_condition": getattr(snap, "weather_condition", ""),
        "notify_telegram": snap.notify_telegram,
        "occupied_bedrooms": sorted(getattr(snap, "occupied_bedrooms", set())),
        "occupancy_configured": sorted(getattr(snap, "occupancy_configured", set())),
        "in_occupancy_window": sorted(getattr(snap, "in_occupancy_window", set())),
        "occupancy_window_configured": sorted(getattr(snap, "occupancy_window_configured", set())),
        "comfort_target_by_room": {
            r: _room_target(r, snap, snap.cfg["comfort_target_f"])
            for r in sorted(
                set(snap.cfg.get("night_min_acs", []))
                | set(snap.cfg.get("day_priority", []))
            )
        },
        "target_on": sorted([r for r, on in target.items() if on]),
        "target_off": sorted([r for r, on in target.items() if not on]),
        "reasons": reasons,
        "actions_this_tick": [f"{r}: {a}" for r, a in actions],
        "last_decision_at": snap.now.isoformat(),
        "sunrise": snap.sunrise.isoformat(),
        "sunset": snap.sunset.isoformat(),
        "friendly_name": "Smart AC status",
        "icon": "mdi:air-conditioner",
        # -- Introspection: what's the plan? --
        "intent_summary": intent,
        **shed_block,
    }
    ha_set_state(cfg, cfg["status_sensor_entity"], mode, state_attrs)


def _safety_plan_attrs(
    snap: Snapshot,
    sched: SchedulerState | None,
    cfg: dict,
) -> dict:
    """Returns the SoC safety plan block for publish_status().

    Emits:
      - soc_shed_schedule: raw config list (ordered ascending by below_soc),
        each entry with its below_soc, keep_max, note.
      - soc_shed_active_idx: index into soc_shed_schedule that is currently
        engaged (None = above all thresholds).
      - soc_shed_active_step: the step object currently in force (None if
        no shed active).
      - soc_shed_next_action: {below_soc, keep_max, note, delta_soc} of the
        NEXT more-restrictive step that will fire if SoC continues to drop
        (None if we're already at the most-restrictive step or no schedule).
      - soc_shed_recovery_at: SoC at which the currently-active tier will
        release (below_soc + SOC_SHED_RECOVERY_DELTA). None if no shed active.
    """
    schedule = cfg.get("soc_shed_schedule") or []
    if not schedule:
        return {
            "soc_shed_schedule": [],
            "soc_shed_active_idx": None,
            "soc_shed_active_step": None,
            "soc_shed_next_action": None,
            "soc_shed_recovery_at": None,
        }
    ordered = sorted(schedule, key=lambda s: s.get("below_soc", 0))
    active_idx = sched.soc_shed_step_idx if sched is not None else None

    active_step = ordered[active_idx] if active_idx is not None else None
    # "Next" step (more restrictive than active) = the step at index active_idx-1
    # in the ordered list (lower index = lower threshold = more restrictive).
    # If active is None, the next thing to fire is the HIGHEST-threshold step
    # (ordered[-1]) since that's what triggers first as SoC drops.
    if active_idx is None:
        next_step = ordered[-1]  # highest threshold, fires first
    elif active_idx == 0:
        next_step = None  # already at most restrictive
    else:
        next_step = ordered[active_idx - 1]

    next_action = None
    if next_step is not None:
        next_thr = next_step.get("below_soc")
        next_action = {
            "below_soc": next_thr,
            "keep_max": next_step.get("keep_max"),
            "note": next_step.get("note"),
            "delta_soc": (
                round(snap.soc - next_thr, 1) if isinstance(next_thr, (int, float)) else None
            ),
        }

    recovery_at = None
    if active_step is not None:
        thr = active_step.get("below_soc")
        if isinstance(thr, (int, float)):
            recovery_at = round(thr + SOC_SHED_RECOVERY_DELTA, 1)

    return {
        "soc_shed_schedule": ordered,
        "soc_shed_active_idx": active_idx,
        "soc_shed_active_step": active_step,
        "soc_shed_next_action": next_action,
        "soc_shed_recovery_at": recovery_at,
    }


def _intent_summary(
    snap: Snapshot,
    mode: str,
    target: dict[str, bool],
    cfg: dict,
    shed_block: dict,
) -> str:
    """One-line human sentence describing what smart_ac is doing right now.

    Read by the iOS app and SolarSage plan widget as a compact top-of-card
    summary. Distinct from the per-room `reasons` dict (which explains WHY
    each individual room is / isn't in the target).
    """
    on = sorted([r for r, want in target.items() if want])
    if not snap.enabled:
        prefix = "PREVIEW (kill switch off): would"
    else:
        prefix = "Currently"

    occ = "unoccupied" if snap.unoccupied else "occupied"

    if on:
        rooms_str = ", ".join(on)
        head = f"{prefix} run {rooms_str} in {mode} ({occ})"
    else:
        head = f"{prefix} run no ACs in {mode} ({occ})"

    # Add safety plan hint.
    if shed_block.get("soc_shed_active_step"):
        head += (
            f" · SoC {snap.soc:.0f}% has engaged safety tier "
            f"below {shed_block['soc_shed_active_step'].get('below_soc')}%"
        )
    elif shed_block.get("soc_shed_next_action"):
        na = shed_block["soc_shed_next_action"]
        delta = na.get("delta_soc")
        thr = na.get("below_soc")
        if delta is not None and thr is not None:
            # delta = snap.soc - threshold. Positive = headroom above trigger.
            headroom = f"{delta:.0f}% headroom" if delta > 0 else "AT trigger"
            head += f" · next safety at SoC {thr}% ({headroom})"
    return head


# ----------------------------------------------------------------- main loop


def main() -> int:
    here = pathlib.Path(__file__).resolve().parent
    cfg_path = pathlib.Path(os.environ.get("SMART_AC_CONFIG", here / "smart_ac.json"))
    cfg = load_config(cfg_path)
    logging.basicConfig(
        level=getattr(logging, cfg.get("log_level", "INFO").upper()),
        format="%(asctime)s %(levelname)s %(message)s",
    )
    if "HA_TOKEN" not in os.environ:
        logging.error("HA_TOKEN env var required")
        return 1

    interval_s = cfg["evaluation_interval_minutes"] * 60
    logging.info("smart_ac starting; eval every %d sec, ha_url=%s", interval_s, cfg["ha_url"])

    last_mode: str | None = None

    while True:
        try:
            # Reload state each tick so external writers (web.py's POST
            # /override endpoint that lets a user pin an AC state until a
            # specific time) can update it between ticks.
            sched = SchedulerState.load()
            snap = Snapshot(cfg)
            # Consume any pending observations from prior ticks BEFORE we
            # act again. Uses the fresh snapshot as the "after" state.
            # We pass in the mode from decide() below via a re-check, but
            # for observation timing what matters is `now` and the
            # pre-computed mode label; we approximate with "?" here since
            # decide() runs next -- the observation record already captured
            # the mode at action-time in `before`.
            process_observations(sched, snap, mode="?")
            target, mode, reasons = decide(snap, sched, cfg)

            # Safety notification produced during decide() -- push before we
            # take actions, so the user gets the "sched is about to shed"
            # warning even if the action itself is preview-only. Consume
            # unconditionally (clear even if push_telegram is disabled) so a
            # stale message never re-emits on a later tick.
            safety_msg = sched.pending_notification
            sched.pending_notification = None
            if safety_msg:
                push_logbook(cfg, safety_msg, entity_id=cfg["status_sensor_entity"])
                logging.warning("%s", safety_msg)
                if snap.notify_telegram:
                    push_telegram(cfg, safety_msg)

            actions: list[tuple[str, str]] = []
            if snap.enabled:
                actions = apply_targets(target, snap, sched, cfg)
            else:
                logging.info("disabled (preview mode); not applying actions")
            # Queue this tick's actions for observation on the next tick.
            enqueue_observation(sched, snap, mode, reasons, actions, cfg)
            sched.save()
            publish_status(snap, mode, target, actions, reasons, cfg, sched=sched)
            log_decision(snap, mode, target, actions, reasons)

            # HA Logbook: only on mode change or when actions taken (avoid spam).
            occ_tag = "unocc" if snap.unoccupied else "occ"
            target_str = ", ".join(sorted(r for r, on in target.items() if on)) or "(none)"
            if mode != last_mode:
                msg = f"Mode {last_mode or '?'} -> {mode} ({occ_tag}), target = {target_str}"
                push_logbook(cfg, msg, entity_id=cfg["status_sensor_entity"])
                if snap.notify_telegram:
                    push_telegram(cfg, f"Smart AC: {msg}")
                last_mode = mode
            for room, svc in actions:
                act = svc.replace("turn_", "").upper()
                # Pull the per-room reason that was already computed in
                # decide() so the log and the Telegram both explain WHY
                # this AC just changed state.
                reason = reasons.get(room, "?")
                push_logbook(
                    cfg,
                    f"{act} {room} -- {reason} (mode {mode}, {occ_tag})",
                    entity_id=f"input_boolean.ac_{room}",
                )
                if snap.notify_telegram:
                    push_telegram(
                        cfg,
                        f"Smart AC: {act} {room} -- {reason} "
                        f"(mode {mode}, {occ_tag})",
                    )

            # Pretty action list with per-room reasons in the journal too,
            # so journalctl -u smart-ac tells you the WHY immediately.
            actions_pretty = [
                f"{svc.replace('turn_', '').upper()}:{room}({reasons.get(room, '?')})"
                for room, svc in actions
            ]
            logging.info(
                "mode=%s soc=%.1f%% batt=%dW pv=%dW load=%dW outdoor=%.1fF "
                "target=%s actions=%s",
                mode, snap.soc, snap.battery_power_w, snap.pv_power_w, snap.load_w,
                snap.outdoor_f,
                sorted([r for r, on in target.items() if on]),
                actions_pretty,
            )
        except Exception:
            logging.exception("tick failed")
        time.sleep(interval_s)


if __name__ == "__main__":
    sys.exit(main())
