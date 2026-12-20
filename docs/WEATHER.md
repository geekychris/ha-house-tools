# Weather subsystem (opt-in; disabled in the SF install)

There is code in this repo for a small weather fetcher + a family of Telegram commands and alerts that consume its forecast. **It is intentionally not deployed at San Felipe.** This document describes what the subsystem does and how to turn it on if a future maintainer decides to.

## TL;DR

- `weather/openmeteo.py` fetches an hourly + daily forecast from Open-Meteo (a free public API) every 30 min on `pi-sf` and pushes a handful of `sensor.weather_*` entities into HA.
- Several optional consumers were built on top of these sensors: a `/weather` Telegram command, a "tomorrow may be tight" heads-up alert, a bedtime rollup with a tomorrow section, and a solar-underperformance detector (`weather/anomaly.py`).
- **The decision (2026-07-03)** was to keep the code in the repo for optional future use, but NOT to deploy `openmeteo.py` to `pi-sf`. The weather-dependent Telegram command and heads-up alert have been removed; the bedtime rollup exists but no longer references weather sensors.

## What each piece does

### `weather/openmeteo.py` (systemd timer on `pi-sf`)

Runs every 30 min. For a configured lat/lon (`weather/weather.json`), fetches:

- hourly `cloud_cover`, `shortwave_radiation`, `temperature_2m`
- daily `temperature_2m_max/min`, `shortwave_radiation_sum`, `cloud_cover_mean`, `precipitation_sum`

Reduces those into four HA sensors:

| Entity                              | State (main value)     | Attributes                                                    |
|-------------------------------------|-----------------------|---------------------------------------------------------------|
| `sensor.weather_expected_pv_now`    | expected PV W now      | `cloud_now_pct`, `cloud_next_hr_pct`, `expected_pv_w_next_hr` |
| `sensor.weather_tomorrow_pv_kwh`    | tomorrow's PV kWh      | `tmw_tmax_f`, `tmw_tmin_f`, `tmw_cloud_pct`, `tmw_precip_mm`  |
| `sensor.weather_cloud_now`          | cloud %                | —                                                             |
| `sensor.weather_outdoor_temp_now`   | °F                     | —                                                             |

The "expected PV" model is intentionally simple: `radiation_w_per_m2 * panel_kw * efficiency`. Fine for ratio-based anomaly detection; do not trust as an absolute forecast.

### `weather/anomaly.py` (systemd timer on `pi-sf`)

Runs every 15 min. Compares live PV (from the EG4 inverter) to `sensor.weather_expected_pv_now`. Fires a Telegram alert when actual is materially below expected AND the sun should be up AND the sky is genuinely clear (so we're not just seeing normal cloud attenuation).

Catches panel soiling, unnoticed shading, and MPPT drift. Deliberately silent on cloudy days.

State is persisted in `/tmp/pv_anomaly.json` so it doesn't re-alert every tick during the same event.

### Deleted: `/weather` Telegram command

Would have replied to `/weather` with a "now + tomorrow" snapshot using the sensors above. **Removed from HA and from `install_all.py`** on 2026-07-03. If reinstating: re-add `create_telegram_weather_command.py` (see git history), re-add it to `install_all.py`, and re-add `/weather` to `set_telegram_bot_commands.py`.

### Deleted: "tomorrow may be tight" heads-up alert

Would have fired at 21:30 local with a Telegram push if tomorrow's high looked hot AND expected PV was weak AND SoC was low. **Removed from HA and from `install_all.py`** on 2026-07-03. If reinstating: same recovery path (re-add `create_telegram_weather_ac_hint.py`).

### Kept without weather: `create_telegram_bedtime_rollup.py`

The daily 21:00 rollup was originally designed to include a "Tomorrow" section. That section was stripped when the weather subsystem was turned off. The rollup still fires nightly with today's solar / load / SoC / water totals — those don't depend on the weather sensors.

If openmeteo is later enabled, restore the weather section by adding a Jinja block reading `sensor.weather_tomorrow_pv_kwh` and its attributes; the previous version (with the section) is in git history.

## Why it's off at SF

Chris's decision. The stated reason is "too expensive". The likely factors:

- **Pi-sf compute + power.** A pi running an extra systemd timer 24/7 has a non-trivial cost on an off-grid battery. Fetch + push cycles every 30 min for openmeteo, every 15 min for anomaly.py.
- **Bandwidth on a metered off-grid link.** Every fetch is a public HTTPS call to Open-Meteo. Small (~5 KB), but adds up if the connection is metered or flaky.
- **Marginal benefit vs cost.** The forecast is broad-brush (municipal-level), and Chris has strong direct signal from live PV. Anomaly.py's value is real but requires a clear-sky baseline the local geometry may not always give cleanly.
- **Operational surface area.** Every deployed service is one more thing that can fail, need a restart, need credentials rotated, etc.

## How to enable it later (recipe)

1. **Restore the two create-scripts** from git history if they aren't in the working tree:
   ```bash
   cd ~/code/claude_world/ha-house-tools
   git log --diff-filter=D --name-only -- create_telegram_weather_command.py
   git show <sha>:create_telegram_weather_command.py > create_telegram_weather_command.py
   # repeat for create_telegram_weather_ac_hint.py
   ```

2. **Restore the tomorrow-forecast section** in `create_telegram_bedtime_rollup.py` (also in git history).

3. **Deploy `openmeteo.py` to pi-sf** (this scp's it; installation on the pi is manual):
   ```bash
   export PI_HOST=chris@pi-sf.hitorro.com
   export HA_URL=http://ha-sf.hitorro.com:8123
   export HA_TOKEN=$(cat ~/code/claude_world/homeassistant/token.txt)
   python3 setup_weather.py
   ```
   Then SSH to `pi-sf` and follow the printed one-time systemd install commands. Edit `weather.json` with real lat/lon.

4. **Deploy `anomaly.py`** (if you want solar underperformance detection). Extend `setup_weather.py`'s `source_files` tuple to include `anomaly.py`, `weather-anomaly.service`, `weather-anomaly.timer` (see git history for the previously-applied patch), re-run it, and install the anomaly timer alongside weather.timer.

5. **Re-wire `install_all.py`** — add the two `create_telegram_weather_*.py` entries back to the automation list.

6. **Re-register `/weather`** in `set_telegram_bot_commands.py` and re-run it.

7. **Verify** — `curl` the HA `/api/states` endpoint and grep for `sensor.weather_`. Once all four appear with sensible values, `/weather` in Telegram should work, the bedtime rollup will show the tomorrow section, and the anomaly detector will start comparing live PV to expected.

## References

- `weather/openmeteo.py` — the fetcher itself
- `weather/anomaly.py` — the solar underperformance detector
- `weather/weather.example.json` — the config template (copy to `weather.json` on the pi)
- `setup_weather.py` — deployment driver
- `create_telegram_bedtime_rollup.py` — the still-active 21:00 rollup (no weather)
- Git history for `create_telegram_weather_command.py` and `create_telegram_weather_ac_hint.py` (deleted 2026-07-03)
