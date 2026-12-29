# Architecture

Hestia Scheduler runs on one Home Assistant server. The author splits heating from everything else over two, so that heating does not depend on Wi-Fi, the internet or the main server.

## Two servers

| | Server 1 (Heating Controller) | Server 2 (Main HA) |
|---|---|---|
| **Hardware** | RPi 5 (or similar) | HA Green (or similar) |
| **Role** | Runs the scheduler engine, thermal model, PID climate entities, MQTT server, and Zigbee2MQTT. | Receives MQTT events (through MQTT bridge), sends mobile notifications, relays user responses, runs dashboards and other automations |
| **Connectivity** | Operates independently — heating continues even if Server 2, Wi-Fi, or the internet goes down | Connects to Server 1 via an MQTT bridge |

**The key design principle:** Server 1 is fully autonomous. If Server 2 goes offline, the worst that happens is you don't receive phone notifications — the schedule, PID control, and pre-heating all continue running on Server 1 without interruption.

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

A **single server** works too, and without MQTT: the schedule, pre-heating, the card and Holiday mode do not use it. The phone automations below do, so for those add the MQTT integration and a local broker. Leave out the bridge configuration: a bridge from a broker to itself duplicates messages.

## When MQTT is missing or down

MQTT carries notifications and requests, never the heating itself.

| Situation | What happens |
|---|---|
| MQTT is not set up | The setup of the first zone says what will not work. A repair issue appears once a slot has a bell |
| MQTT is added, reloaded or removed later | The scheduler follows by itself; no restart is needed |
| The broker is down before a change | No notification is sent and the change goes ahead on time |
| The broker comes back | The retained state is published again |

Server 1 can only tell whether MQTT is set up and connected on its own side. It cannot see whether the bridge or the automations on Server 2 are listening, so test those with a bell slot a few minutes ahead.

## Physical thermostats as inputs and thermometers

The Zigbee wall thermostats serve a dual purpose:

1. **Temperature sensors** — They report the room temperature back to the PID controller as the `target_sensor`, providing accurate, per-room readings without any additional hardware.
2. **Guest-proof physical controls** — Anyone can walk up to a thermostat and adjust the temperature without needing the HA app, a phone, or any technical knowledge. Changes made on the physical thermostat sync through to Server 1, and if Server 2 is connected, reflect there too.

This means the heating system is fully operable even for guests, children, or anyone unfamiliar with smart home technology — they just use the thermostat on the wall which will sync back to Server 1 and Server 2 equally.

## PID controller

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

## Inside the integration

Each zone is one config entry. All zones share one hub, which owns the storage, the thermal model, the MQTT handler and the scheduler engine.

| Module | Role |
|--------|------|
| `hub.py` | Starts the shared parts with the first zone and stops them with the last |
| `scheduler_engine.py` | One timer per zone: slot changes, pre-heats, Holiday mode, restart recovery |
| `thermostat.py` | What a climate entity supports (heating, cooling, one target or two) and how to send it a slot |
| `mqtt_handler.py` | Notifications, replies and Holiday requests; optional, and never raises into the engine |
| `thermal_model.py` | Lead-time estimate and learning; see [thermal-model.md](thermal-model.md) |
| `coordinator.py` | Pushes a snapshot of the zone to its sensors, and tells the card when to reload |
| `store.py` | Schedules, learned data and card history in `.storage/hestia_scheduler.storage` |
| `migration.py` | Splits the old all-zones entry into one entry per zone |

Zone names and entity choices live in the config entry; schedules and learned data live in `.storage`. Both are part of Home Assistant backups.

## MQTT bridge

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

## MQTT topics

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
{"zone_id": "3", "name": "Study",
 "current_temp": 19.5, "current_temp_high": null, "current_preset": "home",
 "next_temp": null, "next_temp_high": null, "next_preset": "away", "scheduled_time": "08:30", "deadline_seconds": 900}
```

**`transition`**

```json
{"zone_id": "3", "name": "Study", "event": "transition_executed", "user_responded": false,
 "new_temp": null, "new_temp_high": null, "new_preset": "away",
 "previous_temp": 20.0, "previous_temp_high": null, "previous_preset": "home",
 "rollback_available": true, "rollback_expires": "2026-01-01T14:30:00+00:00"}
```

The `*_temp_high` values are only set for a target with two temperatures.

## Server 2 automations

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

### Ask for Holiday mode when nobody is home

`zone.home` counts the people at home. After 3 hours at 0, this asks for your return and turns Holiday mode on with the reply. Accepted replies are listed under [Holiday mode](../README.md#holiday-mode).

```yaml
alias: "Hestia: Offer Holiday mode when nobody is home"
triggers:
  - trigger: state
    entity_id: zone.home
    to: "0"
    for: "03:00:00"
conditions:
  - condition: state
    entity_id: binary_sensor.hestia_holiday_mode
    state: "off"
actions:
  - variables:
      action_reply: HESTIA_HOLIDAY_{{ context.id }}
  - action: notify.all_phones
    data:
      title: 🌴 Nobody has been home for 3 hours
      message: Turn on Holiday mode? Reply with your return, e.g. 3d or 28/11 18:00.
      data:
        tag: hestia_holiday
        actions:
          - action: "{{ action_reply }}"
            title: Set return
            behavior: textInput
  - wait_for_trigger:
      - trigger: event
        event_type: mobile_app_notification_action
        event_data:
          action: "{{ action_reply }}"
    timeout: "12:00:00"
    continue_on_timeout: false
  - action: mqtt.publish
    data:
      topic: hestia/holiday_mode
      payload: >-
        {{ {"request_id": context.id,
            "text": wait.trigger.event.data.reply_text} | to_json }}
mode: restart
```

The condition stops it from asking when Holiday mode is already on. It needs this sensor in `configuration.yaml`:

```yaml
mqtt:
  - binary_sensor:
      name: Hestia holiday mode
      unique_id: hestia_holiday_mode
      state_topic: hestia/scheduler/state
      value_template: "{{ 'ON' if value_json.holiday.active else 'OFF' }}"
```

To confirm the result on the phone, look for the same `request_id` in `holiday.last_request` of the state message: it has the accepted return, or the error if the reply was not understood.
