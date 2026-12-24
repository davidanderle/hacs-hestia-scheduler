# Hestia Scheduler

A custom Home Assistant integration providing a Nest-style heating schedule with a learning thermostat, preemptive notifications, and a beautiful Lovelace card — designed for multi-zone heating systems.

![Hestia Scheduler Card](assets/screenshot.png)

[![hacs_badge](https://img.shields.io/badge/HACS-Custom-orange.svg)](https://github.com/hacs/integration)
![HA Version](https://img.shields.io/badge/HA-2024.1%2B-blue)
[![hassfest](https://github.com/davidanderle/hacs-hestia-scheduler/actions/workflows/hassfest.yml/badge.svg)](https://github.com/davidanderle/hacs-hestia-scheduler/actions/workflows/hassfest.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)

---

## Overview

Hestia Scheduler was built for a real home with slow-response emitters (underfloor heating, [ThermaSkirt](https://www.discreteheat.com/thermaskirt/products-and-information/overview.aspx)) where a simple on/off thermostat would not extract all the efficiency gains. The system uses Zigbee-based wall-mounted [Bosch Room Thermostat II 230V](https://www.bosch-smarthome.com/uk/en/support/help/product-help/room-thermostat-2-230v-help/) thermostats as **both room thermometers and physical setpoint controls** — they're guest-proof, require no app, and anyone can walk up and adjust the temperature. These thermostats do not phyisically control any relays, but they feed back information to HA. On HA, a software PID controller running on each zone closes the control loop, and the scheduler orchestrates the weekly programme on top.

---
## Disclaimer

The entire repo was vibe-coded in about 8 hours with Cursor following strict instructions I've been brewing in my noggin for a while. However, I did not read or modify a single line of code. It works for me, but use with caution!

---
## Features

- **Nest-style weekly schedule card** — Visual timeline showing temperature segments across the day for each zone, with a current-time needle on today's row and a live fire icon when heating is active
- **Multi-zone support** — Manage any number of heating zones from a single integration, with zone selector tabs showing the current preset icon and live room temperature
- **Preset and temperature slots** — Each schedule slot can set a preset mode (`home`, `away`, `eco`, `sleep`, `boost`, `comfort`) or a specific temperature
- **Learning thermostat (pre-heat)** — Automatically starts heating early enough to reach the target temperature by the scheduled time, accounting for inside and outside temperature and per-zone learned heating rates.
- **Preemptive notifications** — Option to send actionable mobile notifications before configured transitions (e.g. switching to "away") so you can cancel the change if plans change. Excellent when you decide to work from home on days when simply can't get out of the bed on time...
- **Rollback notifications** — If a preemptive notification times out without a response, a follow-up notification lets you restore the previous state after the fact. This way even if you sleep through the schedule change, you can quickly restore the previous slot.
- **Holiday mode** — Hold every enabled zone at its own Away preset or direct temperature, then use uncapped learned pre-heating to reach the scheduled target by the selected return time
- **Restart-safe** — Detects missed transitions on startup and applies the correct schedule state
- **HA native backups** — All schedule data is stored in `.storage/hestia_scheduler.storage` and included automatically in Home Assistant backups

---

## Architecture

This integration is designed around a **standalone heating controller** that does not depend on any external system (such as internet or WiFi) to keep your home warm.

### Two-server setup

| | Server 1 (Heating Controller) | Server 2 (Main HA) |
|---|---|---|
| **Hardware** | RPi 5 (or similar) | HA Green (or similar) |
| **Role** | Runs the scheduler engine, thermal model, PID climate entities, MQTT server, and Zigbee2MQTT. | Receives MQTT events (through MQTT bridge), sends mobile notifications, relays user responses, runs dashboards and other automations |
| **Connectivity** | Operates independently — heating continues even if Server 2, Wi-Fi, or the internet goes down | Connects to Server 1 via an MQTT bridge |

**The key design principle:** Server 1 is fully autonomous. If Server 2 goes offline, the worst that happens is you don't receive phone notifications — the schedule, PID control, and pre-heating all continue running on Server 1 without interruption.

### Single-server use

Hestia Scheduler, its card, Holiday mode, restart recovery and return pre-heating all work on one Home Assistant server. The supplied Kobold Holiday package can also run on that same server: keep the MQTT sensor and automations, publish `hestia/holiday_mode` to the server's local broker, and omit the Mosquitto bridge configuration entirely. The package deliberately uses the same MQTT request/state contract in both layouts; a separate single-server package is not provided.

The important limitations are:

- MQTT remains a dependency. Holiday requests from the example phone automation still make a local MQTT round trip instead of calling `hestia_scheduler.set_holiday` directly.
- The one-server layout removes fault isolation. If that Home Assistant instance or its broker is unavailable, scheduling, heating control and notifications are unavailable together; the two-server design keeps the heating controller autonomous when the main UI/notification server fails.
- `notify.all_phones`, `zone.home`, the dashboard path and the package entity IDs are installation-specific and must exist on the same server or be changed.
- No bridge lines are required on one server. Adding a self-bridge can duplicate messages and should be avoided.
- Existing preemption and rollback examples also use MQTT. They work against the local broker but retain the same local-loopback dependency.

```mermaid
flowchart TB
    subgraph S1["Server 1 — Heating Controller (standalone)"]
        direction TB
        ZM[Zigbee2MQTT]
        PID[PID Climate Entities]
        SE[Scheduler Engine]
        TM[Thermal Model]
        MQ[MQTT Handler]
        ST[(".storage\n(persisted)")]
    end

    subgraph S2["Server 2 — Main HA"]
        direction TB
        PA[Preempt Automation]
        RA[Rollback Automation]
        NF[notify.all_phones]
        PID_M[Mirrored Thermostat]
    end

    subgraph WALL["Wall Thermostats (Zigbee)"]
        direction LR
        WT1["🌡 Room temp sensor\n(PID target_sensor)"]
        WT2["🎛 Physical setpoint control\n(guest-proof)"]
    end

    WALL -- Zigbee <--> ZM
    ZM <--> PID
    SE --> PID
    TM --> SE

    MQ -- preempt --> PA
    PA -- response --> MQ
    MQ -- transition --> RA
    RA -- rollback --> MQ
    PA --> NF
    RA --> NF
    PID -- MQTT <--> PID_M
```

### Physical thermostats as inputs and thermometers

The Zigbee wall thermostats serve a dual purpose:

1. **Temperature sensors** — They report the room temperature back to the PID controller as the `target_sensor`, providing accurate, per-room readings without any additional hardware.
2. **Guest-proof physical controls** — Anyone can walk up to a thermostat and adjust the temperature without needing the HA app, a phone, or any technical knowledge. Changes made on the physical thermostat sync through to Server 1, and if Server 2 is connected, reflect there too.

This means the heating system is fully operable even for guests, children, or anyone unfamiliar with smart home technology — they just use the thermostat on the wall which will sync back to Server 1 and Server 2 equally.

### PID controller

Each zone runs a software PID (Proportional-Integral-Derivative) controller via the [HASmartThermostat](https://github.com/ScratMan/HASmartThermostat) integration. This provides accurate closed-loop temperature control far superior to simple on/off hysteresis, especially important for slow-response emitters like underfloor heating.

The PID controller:
- Takes the wall thermostat's temperature reading as input (`target_sensor`)
- Computes a PWM duty cycle based on the error between current and target temperature
- Supports tunable `Kp`, `Ki`, `Kd` gains, configurable PWM period, and outdoor temperature compensation (`Ke`)
- Exposes preset modes (`home`, `away`, `eco`, `sleep`, `boost`, `comfort`) with per-preset target temperatures

The Hestia Scheduler sits **on top of** the PID controller — it sets the preset or target temperature according to the weekly schedule, and the PID controller handles the actual closed-loop heating control.

Example PID configuration for a zone:

```yaml
climate:
  - platform: smart_thermostat
    name: PID Downstairs
    unique_id: pid_downstairs
    heater: switch.downstairs_heat_call
    target_sensor: sensor.downstairs_thermostat_temperature
    outdoor_sensor: sensor.outdoor_temperature
    min_temp: 5
    max_temp: 30
    target_temp: 20
    keep_alive:
      seconds: 30
    kp: 50
    ki: 0.01
    kd: 6000
    ke: 0.6
    pwm: 00:30:00
    sampling_period: 00:05:00
    away_temp: 12
    eco_temp: 9
    boost_temp: 25
    sleep_temp: 18
    home_temp: 20
    comfort_temp: 22
```

See the [HASmartThermostat documentation](https://github.com/ScratMan/HASmartThermostat) for full parameter reference and PID tuning guidance.

---

## The Lovelace Card

The card provides a visual weekly overview of your heating schedule, inspired by the Nest thermostat's timeline view.

![Schedule Card](assets/screenshot.png)

### Reading the card

- **Zone tabs** — At the top, tabs show each configured zone. The active tab is highlighted. Each tab displays:
  - The **preset icon** for the currently active schedule slot (e.g. a house icon for "home")
  - A **thermometer icon** with the **live room temperature** reading from the zone's thermostat
  - A red **OFF** badge if the zone's schedule is disabled
- **Day rows** — Each row represents one day of the week (Monday–Sunday). Today's row is highlighted with the day name in the accent colour and a **vertical blue marker** at the left edge.
- **Time axis** — Hour markers (0–24) run along the top, aligned with the coloured bars below.
- **Coloured segments** — Each segment represents a schedule slot. The colour is derived from the **target temperature** on a continuous HSL gradient scale spanning 6–25°C (80% saturation, lightness 40–58%):
  - **Deep blue** (6°C) → **teal/cyan** (≈10–12°C) — eco/away setpoints
  - **Greens** (≈15–19°C) — sleep/home setpoints
  - **Yellow-green → yellow** (≈20–22°C) — home/comfort setpoints
  - **Orange → red** (≈23–25°C) — boost/high setpoints
- **Preset icons** — Inside each segment, a small icon identifies the preset:
  - 🏠 `mdi:home` — Home
  - 👤→ `mdi:account-arrow-right` — Away
  - 🍃 `mdi:leaf` — Eco
  - 🛏️ `mdi:bed` — Sleep
  - 🚀 `mdi:rocket-launch` — Boost
  - ☀️ `mdi:white-balance-sunny` — Comfort
  - For direct temperature slots, the numeric value (e.g. `20.0°C`) is shown instead
- **Bell icon** (🔔 `mdi:bell-alert`, gold) — Appears next to the preset icon on **preemptable** slots. This means the scheduler will send a notification to your phone *before* this transition fires, giving you the chance to cancel it. See [Preemptive Action](#preemptive-action-bell-icon) below.
- **Current-time needle** — A vertical blue line on today's row shows the current time, updating every minute.
- **Fire icon** (🔥 `mdi:fire`, red) — Appears on the current-time needle when the zone's climate entity reports `hvac_action: heating`, so you can see at a glance whether the heating is actively firing.
- **Pre-heat gradient** — When the learning thermostat decides to start heating early, a **gradient overlay** blends from the current slot's colour into the next slot's colour. This visually shows the pre-heat window. A small 🔥 fire icon anchored at the bottom marks the exact minute pre-heating began. Per-zone, per-weekday markers are persisted by Home Assistant, so the same bands survive restarts and appear on every dashboard. Slot preset icons remain visible above the gradient.
- **Hover cursor** — Moving the mouse over the weekly grid shows a vertical cursor with a time label, making it easy to read exact times.

### Time zone

Schedule slot times are wall-clock times of the **Home Assistant server** (`Settings → System → General → Time zone`). The card therefore uses the server time zone for everything it shows or computes: today's row, the current-time needle, the preset icons in the tabs, pre-heat band positions, Holiday mode affected segments, the Holiday banner times and the Holiday date/time picker. This applies whatever the viewing device's time zone is, and regardless of the HA user-profile "Time zone: local / server" option. When your phone is in another time zone (e.g. a London server viewed from Budapest), a small label such as `(Europe/London)` appears next to the picker and the banner times as a reminder that these are server times.

The Holiday picker value is a server wall-clock time. On **Holiday** / **Update** it is sent as ISO 8601 with the server's UTC offset (e.g. `2026-12-24T18:00:00+00:00`). A time that does not exist on a spring-forward day (01:30 on the last Sunday of March in London) is moved forward by the gap (02:30 BST); an ambiguous time on the autumn changeover day uses its first occurrence (BST).

### Editing a schedule

Click on any day row to open the **day editor popup**:

![Day Editor](assets/screenshot2.png)

The editor shows:
- **Timeline preview** — A miniature coloured bar at the top reflecting your current edits in real time.
- **Slot list** — Each slot has:
  - **Time** — An `HH:MM` time picker for when this slot activates
  - **Target** — Either a **preset dropdown** (Home, Away, Eco, Sleep, Boost, Comfort) with its icon and colour swatch, or a **direct temperature** input. Click the `→ °C` / `→ Preset` toggle button to switch between modes.
  - **Notify before** — A checkbox and minutes input for preemptive notifications. Check the box and set the lead time (e.g. 15 minutes) to receive an MQTT message before this transition fires. This is typically used on "away" slots so you can cancel the setback if you're unexpectedly still home.
  - **Delete** — A red trash icon to remove the slot.
- **+ Add slot** — Adds a new slot at the bottom, defaulting to 1 hour after the last slot.
- **Copy to days** — Select other days of the week to copy this schedule to when you save. Useful for setting up a consistent weekday schedule.
- **Save / Cancel** — Save commits the schedule via the WebSocket API and immediately reloads the scheduler engine. Cancel discards changes.

### Card configuration

```yaml
type: custom:hestia-schedule-card
```

Optional parameters:

```yaml
type: custom:hestia-schedule-card
default_zone: downstairs       # which zone tab is selected on load
show_current_temp: true        # show thermometer + temperature in tabs (default: true)
zone_id: downstairs            # restrict card to a single zone (omit for all zones with tabs)
```

### Holiday mode

Each zone has a **Holiday mode** target, defaulting to the Away preset. Disabled zones are left untouched. Use the preset/temperature control at the bottom of the card to change a zone's Holiday target. The date/time picker beside **Heating Schedule** defaults to tomorrow at 18:00; while Holiday mode is active it shows the current end time so it can be extended or shortened. The active banner keeps a separate **Cancel** button.

Return dates must be in the future and no more than 60 days away. The phone/MQTT parser also accepts `3d`, `2w`, `36h`, `28/11`, `28/11 18:00` and `28/11/2026 18:00`. Date-only and day/week replies use 18:00. Normal schedule pre-heating retains its four-hour cap; the Holiday return estimate is uncapped and receives a 15% safety margin.

The return target is the **warmer of the scheduled slot and the Home preset**, so the house is warm when you arrive even if the return time lands in a cooler slot (e.g. a 16:00 return during an Eco slot that precedes a 17:00 Home slot). A raised return target is held until the next scheduled slot. The hold is kept in memory: it survives zone reloads (schedule or Holiday target edits) but not a Home Assistant restart, after which the scheduled slot applies as normal. If the Home preset temperature is unknown, the scheduled slot is used.

---

## Preemptive Action (Bell Icon)

The bell icon (`mdi:bell-alert`) on the schedule card marks a **preemptable transition** — a slot where you want advance warning before the scheduler changes the heating.

The most common use case: you have an "away" slot at 08:30 on weekdays. On most days you leave for work and the house should setback. But sometimes you work from home, and you don't want the house to go cold. The preemptive notification gives you a chance to cancel.

### How it works

1. **Lead time** — The notification is sent `preempt_lead_minutes` (default: 15) before the scheduled transition time. This is configurable per slot in the day editor.
2. **Phone notification** — Server 2 receives the preemption event via MQTT and sends an actionable notification to all configured phones:
   > *"Downstairs schedule change: Switching to 'away' at 9:00. Cancel or it proceeds automatically."*
   >
   > **[Cancel]**
3. **User response** —
   - **Tap "Cancel"**: The transition is skipped, the current preset remains active until the next slot.
   - **Dismiss / Ignore**: The transition proceeds as scheduled when the time arrives.
4. **Rollback** — If the notification was ignored (timed out with no response) and the transition proceeded, a **follow-up notification** is sent:
   > *"Downstairs schedule change: switched from 'home' to 'away'. Tap below to revert."*
   >
   > **[Restore]**

   This rollback option remains available until the next scheduled transition (or 6 hours, whichever comes first). This covers the "I was in the shower and missed the notification" scenario.
5. **Missed transitions** — If Server 1 restarts and a preemptable transition was missed during downtime, the slot is applied but a rollback notification is published so you can still revert.

---

## Learning Thermostat (Pre-Heat)

Slow emitters like underfloor heating can take 30–120+ minutes to bring a room up to temperature. The learning thermostat estimates how early to start heating so the room reaches the target by the scheduled time.

### How it works

```
adjusted_rate = base_rate × max(0.3, 1 − loss_factor × (ref_outside − outside_temp))
lead_minutes  = (target_temp − current_temp) / adjusted_rate × 60
```

- **`base_rate`** — The heat-up rate for this zone in °C/hour. The code default is **0.5** (set during zone setup). This is a reasonable starting point for underfloor heating; for faster-response emitters like radiators, set it to **1.0** in the zone setup wizard. The system learns the true value over time regardless — the initial setting only determines how quickly it converges.
- **`loss_factor`** — How much colder outside air reduces the effective heat-up rate (default: 0.03 per °C below reference).
- **`ref_outside_temp`** — The reference outside temperature at which the base rate was calibrated (default: 10°C).

After each heat-up cycle, the model updates `base_rate` and `loss_factor` via an **adaptive exponential moving average**. The learning rate α starts high when history is short and converges to the steady-state value as more events accumulate:

```
α = max(0.15,  1 / (n_events + 1))
```

This means:
- 1st event: α = 0.50 — the first real observation carries 50% weight, overriding the initial guess quickly
- 2nd event: α = 0.33
- 5th event: α = 0.17
- 7th+ event: α = 0.15 — steady-state, slow drift

`loss_factor` is clamped to **[0.005, 0.1]** — the floor of 0.005 prevents it from reaching zero, which would completely disable the outside-temperature correction.

The model records the heat event as soon as the room temperature is within **0.3°C** of the target (to account for PID controller hysteresis/asymptotic approach), using the actual temperature gained and elapsed time. Normal learning still requires at least a **0.5°C** rise. If the target is missed, tracking continues after the target slot begins and ends when the target is reached, the next schedule change occurs, or the climate entity is turned off. At the target-slot boundary a shortfall correction reduces `base_heat_rate` in proportion to the miss (maximum **15% per event**), even when the partial rise is too small for normal learning. This makes the following evening's lead time grow instead of repeatedly starting too late.

Accepted incomplete cycles are stored with `completed: false`. Logs say **recorded** only when the thermal model accepted the sample; rejected samples include the validation reason.

The pre-heat lead time is re-evaluated whenever the room or outside temperature changes (via HA state change events), so the system adapts in real time if conditions shift (e.g. a sudden cold snap or opening a window). If the re-evaluation finds the room already at (or above) target, any pending pre-heat timer is cancelled; if it finds a pre-heat is now needed or should start more than a minute earlier/later, the timer is re-armed.

#### Look-ahead

The scheduler does not only look at the next transition. Every later transition that could still need to start heating before the next one (i.e. within the four-hour lead cap after it, or the uncapped Holiday return) is evaluated from the current room temperature, and the pre-heat with the **earliest start** is armed. This covers a short cooler slot sitting inside a warmer slot's lead time, such as Eco at 16:00 followed by Home at 17:00: heating towards Home starts on time instead of only after the Eco slot begins. While that pre-heat runs, an intermediate slot that is not warmer than the pre-heat target becomes the nominal active slot but does not change the thermostat, and it does not end the learning sample. Skipping the intermediate slot (pre-emption or `skip_next_transition`) leaves the later pre-heat running. The pre-heat sensor exposes the planned target as `planned_preheat_slot_time`, `planned_preheat_preset`/`planned_preheat_temperature` and `planned_preheat_transition_local`; `lead_minutes` and `resolved_target_temp` refer to that planned slot.

### Pre-heat on the card

When pre-heating is active or predicted, the card shows a **gradient overlay** blending from the current segment colour into the upcoming segment's colour. Markers are stored per zone, weekday and target slot (`preheat_markers[day]["HH:MM"]`), so every slot which needed pre-heating keeps its own band. A later week's occurrence replaces only the marker for the same slot. Each marker contains its start time, target-slot time, start/reached temperatures, completion state and `tracking_ended_at` (null while learning is still in progress).

The markers live in `.storage/hestia_scheduler.storage` and are returned in the same nested shape by the coordinator API and pre-heat sensor. Existing one-marker-per-weekday storage is migrated automatically. Saving a day's schedule removes markers for deleted slots; copying a schedule therefore prunes the copied-to day in the same way. If a new pre-heat starts while the previous cycle is still learning, the previous cycle is first recorded as incomplete so samples cannot be mixed or lost.

For a pre-heat which begins on an earlier day than its target slot, the marker belongs to the **target slot's day**. The card draws the gradient as continuous pieces from the start day's row to the target day's row (two pieces across midnight; long Holiday-return leads can span more days). The crossing is decided by the start's weekday in the server time zone, not by comparing clock times. Live sensor values replace the persisted marker for the slot currently pre-heating. The card does not use browser `localStorage`, so every dashboard shows the same bands and they survive refreshes and restarts.

### Startup

After a Home Assistant restart the thermostat may not report a room temperature straight away. No pre-heat is planned while the room temperature is unknown. During that time the pre-heat sensor reports `lead_minutes: null` (not `0`) and the next pre-heat sensor is `unknown`. When the climate entity first reports a valid `current_temperature`, the preset temperature cache is refreshed and the zone is re-planned. Any pending pre-heat timer is replaced, never duplicated. Scheduled slots still apply on time; only the pre-heat waits for the temperature.

---

## Cross-Instance Integration

### Location sharing (Server 2 → Server 1)

GPS / occupancy state from phones connected to Server 2 can be shared to Server 1 via MQTT. This allows automations on Server 1 to react to whether anyone is home, though in practice a fixed schedule with preemptive notifications was found to be more reliable than GPS-based away detection (short trips to the shops would wrongly trigger cold setbacks before the occupants returned).

### Morning alarm clocks

Morning alarm data from Server 2 (or directly from phone APIs) could easily feed into the scheduler via MQTT or service calls to adjust the pre-heat start time. For example, if your alarm is set for 06:30 instead of the usual 07:30, the scheduler could start pre-heating an hour earlier so the house is warm when you wake up. The MQTT bridge and service infrastructure are already in place — this only requires a lightweight automation on Server 2.

---

## Installation

### Via HACS (recommended)

1. In HACS, go to **Integrations** → menu (top right) → **Custom repositories**
2. Add `https://github.com/davidanderle/hacs-hestia-scheduler` with category **Integration**
3. Install **Hestia Scheduler** and restart Home Assistant
4. Go to **Settings → Integrations → Add Integration** and search for **Hestia Scheduler**

### Manual

Copy `custom_components/hestia_scheduler/` into your HA config `custom_components/` directory and restart.

---

## Configuration

### Initial setup

1. Go to **Settings → Integrations → Add Integration → Hestia Scheduler**
2. Configure your first zone:
   - **Zone ID**: short identifier, e.g. `downstairs`
   - **Zone name**: display name, e.g. `Downstairs`
   - **Climate entity**: the PID climate entity to control (e.g. `climate.pid_downstairs`)
   - **Outside temperature sensor** (optional): improves learning thermostat accuracy
   - **Base heat rate** (°C/hr): starting value for the thermal model. Use `0.5` for underfloor heating, `1.0` for thermaskirt or radiators. The system will learn the real value from observed heat-up events, so this is just a warm-start hint.

### Adding more zones

Go to **Settings → Integrations → Hestia Scheduler → Configure** and choose **Add zone**.

### Renaming a zone ID

The zone **name** is just a label, but the zone **ID** is the key used in MQTT topics, service calls and the card config, and it can't be edited in the options flow (which would treat a changed ID as "remove zone + add zone" and lose the schedule and learned thermal data). To change it, call the `hestia_scheduler.rename_zone` action from **Developer Tools → Actions**:

```yaml
action: hestia_scheduler.rename_zone
data:
  zone_id: downstairs
  new_zone_id: "1"
```

The schedule, learned thermal parameters, skipped/rolled-back slot history and the zone's entities (`entity_id`s and history) are kept, and the integration reloads itself. Afterwards, update anything of yours that used the old ID: automations calling this integration's actions, MQTT topics you match on explicitly, and a card's `zone_id` / `default_zone` option.

### Lovelace card setup

The card resource is registered automatically by the integration. If needed, manually add `/hestia_scheduler/hestia-schedule-card.js` as a module in **Lovelace resources**.

---

## MQTT Setup (Server 2 Bridge)

Add these lines to the Mosquitto bridge configuration on Server 2 (e.g. `/share/mosquitto/bridge.conf`):

```
# Hestia Scheduler: preemption + rollback
topic hestia/scheduler/+/preempt in 0
topic hestia/scheduler/+/preempt/response out 0
topic hestia/scheduler/+/transition in 0
topic hestia/scheduler/+/rollback out 0
topic hestia/scheduler/state in 0
topic hestia/holiday_mode out 0
```

Restart Mosquitto after editing.

### MQTT topics reference

| Topic | Direction | Purpose |
|-------|-----------|---------|
| `hestia/scheduler/{zone_id}/preempt` | Server 1 → Server 2 | Pre-transition notification payload |
| `hestia/scheduler/{zone_id}/preempt/response` | Server 2 → Server 1 | User response: `{"action": "skip"}` or `{"action": "proceed"}` |
| `hestia/scheduler/{zone_id}/transition` | Server 1 → Server 2 | Post-transition event (includes rollback context) |
| `hestia/scheduler/{zone_id}/rollback` | Server 2 → Server 1 | Rollback command: `{"action": "restore_previous"}` |
| `hestia/holiday_mode` | Server 2 → Server 1 | Set/clear Holiday mode; accepts `request_id` plus `text`, ISO `until`, or `action: clear` |
| `hestia/scheduler/state` | Server 1 → Server 2 | Full retained schedule state, including the `holiday` block and its latest correlated request result |

Every zone-specific payload identifies the zone the same way as the state message does: `zone_id` is the machine identifier (the same value as in the topic — use it for topics and notification tags) and `name` is the display name (use it in anything user-facing).

Holiday requests are correlated through `holiday.last_request` in the retained `hestia/scheduler/state` payload:

```json
{"holiday": {"active": true, "until": "2026-11-28T18:00:00+00:00",
 "last_request": {"request_id": "abc-123", "ok": true, "until": "2026-11-28T18:00:00+00:00", "error": null}}}
```

**`preempt`**

```json
{"zone_id": "3", "name": "Study", "current_temp": 19.5, "current_preset": "home",
 "next_temp": null, "next_preset": "away", "scheduled_time": "08:30", "deadline_seconds": 900}
```

**`transition`**

```json
{"zone_id": "3", "name": "Study", "event": "transition_executed", "user_responded": false,
 "new_temp": null, "new_preset": "away", "previous_temp": null, "previous_preset": "home",
 "rollback_available": true, "rollback_expires": "2026-01-01T14:30:00+00:00"}
```

---

## Server 2 Automations

### Preemption notification

```yaml
alias: "Hestia Schedule: Preemption Notification"
description: ""
triggers:
  - trigger: mqtt
    options:
      topic: hestia/scheduler/+/preempt
actions:
  - variables:
      data: "{{ trigger.payload | from_json }}"
      zone_id: "{{ data.zone_id }}"
      zone_name: "{{ data.name }}"
      current_preset: "{{ data.current_preset | default('unknown') }}"
      next_preset: "{{ data.next_preset | default(none) }}"
      next_temp: "{{ data.next_temp | default(none) }}"
      scheduled_time: "{{ data.scheduled_time }}"
      deadline: "{{ data.deadline_seconds | int(60) }}"
      action_skip: HESTIA_PREEMPT_SKIP_{{ context.id }}
      target_label: >-
        {% if next_preset %}{{ next_preset }}{% else %}{{ next_temp }}°C{% endif
        %}
  - action: notify.all_phones
    data:
      title: 🌡️ {{ zone_name }} schedule change
      message: >-
        Switching to '{{ target_label }}' at {{ scheduled_time }}. Cancel or it
        proceeds automatically.
      data:
        tag: hestia_preempt_{{ zone_id }}
        ttl: 0
        priority: high
        actions:
          - action: "{{ action_skip }}"
            title: Cancel
  - wait_for_trigger:
      - trigger: event
        event_type: mobile_app_notification_action
        event_data:
          action: "{{ action_skip }}"
      - trigger: event
        event_type: mobile_app_notification_cleared
        event_data:
          tag: hestia_preempt_{{ zone_id }}
    timeout:
      seconds: "{{ deadline | int }}"
    continue_on_timeout: true
  - if:
      - condition: template
        value_template: "{{ wait.trigger is defined and wait.trigger is not none }}"
    then:
      - variables:
          response: >-
            {% if wait.trigger.event.event_type ==
            'mobile_app_notification_action' %}skip{% else %}proceed{% endif %}
      - action: mqtt.publish
        data:
          topic: hestia/scheduler/{{ zone_id }}/preempt/response
          payload: "{\"action\": \"{{ response }}\"}"
mode: parallel
max: 4
```

### Rollback notification

```yaml
alias: "Hestia Schedule: Rollback Notification"
description: ""
triggers:
  - trigger: mqtt
    options:
      topic: hestia/scheduler/+/transition
conditions:
  - condition: template
    value_template: >-
      {% set d = trigger.payload | from_json %}
      {{ (d.rollback_available | default(false))
         and not (d.user_responded | default(false)) }}
actions:
  - variables:
      data: "{{ trigger.payload | from_json }}"
      zone_id: "{{ data.zone_id }}"
      zone_name: "{{ data.name }}"
      new_preset: "{{ data.new_preset | default('unknown') }}"
      prev_preset: "{{ data.previous_preset | default('unknown') }}"
      action_restore: HESTIA_ROLLBACK_{{ context.id }}
  - action: notify.all_phones
    data:
      title: 🌡️ {{ zone_name }} schedule change
      message: >-
        Switched from '{{ prev_preset }}' to '{{ new_preset }}'. Tap restore to
        undo.
      data:
        tag: hestia_rollback_{{ zone_id }}
        ttl: 0
        priority: high
        actions:
          - action: "{{ action_restore }}"
            title: Restore
  - wait_for_trigger:
      - trigger: event
        event_type: mobile_app_notification_action
        event_data:
          action: "{{ action_restore }}"
    timeout: "02:00:00"
    continue_on_timeout: true
  - if:
      - condition: template
        value_template: "{{ wait.trigger is defined and wait.trigger is not none }}"
    then:
      - action: mqtt.publish
        data:
          topic: hestia/scheduler/{{ zone_id }}/rollback
          payload: "{\"action\": \"restore_previous\"}"
      - action: notify.all_phones
        data:
          title: 🌡️ {{ zone_name }} schedule restored
          message: "{{ zone_name }} schedule restored to {{ prev_preset }}."
          data:
            tag: hestia_rollback_{{ zone_id }}
mode: parallel
max: 4
```

---

## Schedule Data Model

Each zone has a weekly schedule. Each day is a list of time slots. A slot holds its setpoint **until the next slot** (the last slot of a day carries over to the next day's first slot):

```yaml
- time: "07:30"
  preset: "home"          # OR use temperature (not both)
  temperature: null
  preemptable: false
  preempt_lead_minutes: 15

- time: "08:30"
  preset: "away"
  temperature: null
  preemptable: true       # triggers preemptive notification
  preempt_lead_minutes: 15
```

**Available presets:** `home`, `away`, `eco`, `sleep`, `boost`, `comfort`

---

## Sensor Entities

The integration creates these sensor entities per zone, all on the zone's device under **Settings → Integrations → Hestia Scheduler**:

| Entity | Unique ID suffix | State | Notes |
|--------|------------------|-------|-------|
| `sensor.hestia_<zone>_schedule` | `schedule` | Active preset / temperature | See below |
| `sensor.hestia_<zone>_pre_heat` | `preheat` | `preheating` / `scheduled` / `idle` | Used by the card; see below |
| `sensor.hestia_<zone>_next_pre_heat` | `next_preheat` | Timestamp of the next pre-heat start | `device_class: timestamp` |
| `sensor.hestia_<zone>_base_heat_rate` | `base_heat_rate` | Learned base heat rate (°C/h) | Diagnostic, `state_class: measurement` |
| `sensor.hestia_<zone>_loss_factor` | `loss_factor` | Learned loss factor (unitless) | Diagnostic, `state_class: measurement` |

Unique IDs are `hestia_scheduler_<zone_id>_<suffix>`; `rename_zone` migrates all of them.

### Schedule sensor (`sensor.hestia_<zone>_schedule`)

| Attribute | Description |
|-----------|-------------|
| State | Current active preset or temperature |
| `next_preset` / `next_temperature` | Upcoming slot target |
| `next_time` / `next_transition` | When the next slot fires |
| `preheating` | `true` while pre-heating is active |
| `enabled` | Whether the zone schedule is active |

### Pre-heat sensor (`sensor.hestia_<zone>_pre_heat`)

| Attribute | Description |
|-----------|-------------|
| State | `preheating`, `scheduled`, or `idle` |
| `current_room_temp` | Current room temperature |
| `outside_temp` | Current outside temperature |
| `base_heat_rate_c_hr` | Learned base heat rate (°C/hr) |
| `adjusted_heat_rate_c_hr` | Heat rate adjusted for current outside temp |
| `lead_minutes` | Estimated pre-heat lead time (`null` while the room temperature is not known yet) |
| `preheat_start_local` | When pre-heating will start (or did start) |
| `preheat_target_day` / `preheat_target_slot_time` | Weekday and slot currently being pre-heated |
| `resolved_target_temp` | Target temperature for the next slot |
| `temp_delta` | Difference between target and current temp |
| `preset_temp_cache` | Learned preset → temperature mappings |
| `loss_factor` | Current learned outside-temperature correction factor |
| `preheat_markers` | Persisted markers keyed by weekday, then target slot time |

### Next pre-heat sensor (`sensor.hestia_<zone>_next_pre_heat`)

The state is the planned pre-heat start (from the look-ahead plan). While a pre-heat runs, the state stays at that pre-heat's actual start until its target slot begins, with `active: true`; it then moves to the next planned start. If learning continues after a missed target, that does not count as running. The state is `unknown` when no pre-heat is planned or needed, when the zone is disabled, or while the room temperature is not known yet.

| Attribute | Description |
|-----------|-------------|
| `active` | `true` while the shown pre-heat is running |
| `target_slot_time` / `target_preset` / `target_temperature` | The slot the pre-heat aims for |
| `target_transition` | ISO time of that slot's transition |
| `lead_minutes` | Minutes between the pre-heat start and the target transition |
| `holiday_return` | `true` when heating for a Holiday mode return |
| `resolved_target_temp` | Target temperature, with presets resolved |

### Learning sensors (`sensor.hestia_<zone>_base_heat_rate`, `sensor.hestia_<zone>_loss_factor`)

These are read-only diagnostic views of the learned thermal parameters. They update after learning, after a shortfall correction, and after the `set_thermal_parameters`, `reset_thermal_parameters` and `clear_heat_history` services. The values remain stored in `.storage/hestia_scheduler.storage`; to change them, use the services. The base heat rate sensor also has `history_count`, `last_event_at` and `last_event_completed`.

---

## Services

| Service | Description |
|---------|-------------|
| `hestia_scheduler.set_zone_schedule` | Replace the schedule for a specific day in a zone |
| `hestia_scheduler.enable_zone` | Enable scheduling for a zone |
| `hestia_scheduler.disable_zone` | Disable scheduling (heating continues but is not auto-controlled) |
| `hestia_scheduler.skip_next_transition` | Skip the next scheduled transition (one-off manual override) |
| `hestia_scheduler.rename_zone` | Change a zone's ID (`zone_id` → `new_zone_id`), keeping its schedule, learned thermal data and entities |
| `hestia_scheduler.set_holiday` | Set Holiday mode with `until` or `until_text`; the optional response is `{ok, until, error}` and invalid input is reported as a validation error |
| `hestia_scheduler.clear_holiday` | Cancel Holiday mode and immediately resume normal schedules |
| `hestia_scheduler.set_zone_holiday_target` | Set one zone's Holiday preset or direct temperature |
| `hestia_scheduler.set_thermal_parameters` | Set `base_heat_rate`, `loss_factor`, or both (validated ranges: 0.05–5.0 and 0.005–0.1) |
| `hestia_scheduler.reset_thermal_parameters` | Reset base heat rate and loss factor to defaults without deleting history/presets |
| `hestia_scheduler.clear_heat_history` | Delete all stored heat-up events for one zone without resetting parameters |
| `hestia_scheduler.set_preset_temperature` | Set or replace one stored preset temperature |
| `hestia_scheduler.remove_preset_temperature` | Remove a stale stored preset temperature so it can be learned again |

Maintenance example for a stale persisted `away: 14.0` mapping:

```yaml
action: hestia_scheduler.remove_preset_temperature
data:
  zone_id: bedroom
  preset: away
```

To seed corrected model values without stopping Home Assistant:

```yaml
action: hestia_scheduler.set_thermal_parameters
data:
  zone_id: downstairs
  base_heat_rate: 0.62
  loss_factor: 0.035
```

---

## License

MIT -- see [LICENSE](LICENSE).

