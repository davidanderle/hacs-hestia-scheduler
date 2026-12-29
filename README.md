# Hestia Scheduler

A Home Assistant integration for multi-zone heating: a Nest-style weekly schedule, pre-heating that learns how fast each room warms up, and phone notifications that let you cancel a change before it happens, or offer Holiday mode through a notification when nobody has been home for 3 hours.

![Hestia Scheduler Card](assets/screenshot.png)

[![Marketplace](https://img.shields.io/badge/Marketplace-Custom-orange.svg)](https://www.home-assistant.io/integrations/marketplace/)
![HA Version](https://img.shields.io/badge/HA-2025.4%2B-blue.svg)
[![hassfest](https://github.com/davidanderle/hacs-hestia-scheduler/actions/workflows/hassfest.yml/badge.svg)](https://github.com/davidanderle/hacs-hestia-scheduler/actions/workflows/hassfest.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)

- **Weekly card**: every zone's schedule at a glance, edited in place
- **Learning pre-heat**: starts early enough to be warm on time, allowing for the outside temperature
- **Cancel or undo**: a notification before chosen changes, and one to restore the previous setting afterwards
- **Holiday mode**: holds every zone at its own setback, and is warm again before you return
- **Forgot to set it?** When everyone has been out for 3 hours, your phone asks when you will be back; your reply turns Holiday mode on
- **Restart-safe**: applies whatever was missed while Home Assistant was down or a thermostat was offline
- **Heating and cooling**: also for thermostats that cool, or keep the room between two temperatures

It was built for slow emitters (underfloor heating, [ThermaSkirt](https://www.discreteheat.com/thermaskirt/products-and-information/overview.aspx)) and controls heating through `climate` entities. The author uses [HASmartThermostat](https://github.com/ScratMan/HASmartThermostat) PID controllers with Zigbee wall thermostats, but a PID controller is not required.

More detail: [architecture, MQTT and phone notifications](docs/architecture.md) · [thermal model](docs/thermal-model.md)

> Most of this code was written with AI assistants. It heats the author's home, but use it with caution.

## Installation

You need:

- Home Assistant 2025.4 or newer, set to °C
- a `climate` entity for each zone; see [Thermostats](#thermostats)
- only for phone notifications or a second server: the **MQTT** integration, connected to a broker

<!-- ha-marketplace:exclude-start -->
With the built-in **Marketplace** (Home Assistant 2026.11 or newer, formerly HACS):

1. Go to **Settings → Marketplace → Add from link**, enter `https://github.com/davidanderle/hacs-hestia-scheduler` and select **Add**. Custom repositories need a connected GitHub account; the Marketplace asks for it.
2. Open **Hestia Scheduler** in the list and select **Install**. The setup of your first zone opens.

Without the Marketplace, copy `custom_components/hestia_scheduler/` into your `custom_components/` folder and restart Home Assistant.
<!-- ha-marketplace:exclude-end -->

Then add the card: **Settings → Dashboards → menu → Resources → Add resource**, URL `/hestia_scheduler/hestia-schedule-card.js`, type **JavaScript module**. (If the menu has no **Resources**, turn on *Advanced mode* in your user profile.)

## Zones

**Settings → Devices & services → Add integration → Hestia Scheduler** adds one zone. Repeat for each zone.

| Field | |
|---|---|
| Zone name | Shown on the card and in notifications |
| Zone ID | Used in MQTT topics and actions, e.g. `downstairs` |
| Climate entity | The thermostat to schedule |
| Outside temperature sensor | Optional; improves the pre-heat estimate |
| Initial heat-up rate | Starting value; the real one is learned. About 0.5 °C/h for underfloor heating, 1.0 for radiators |

**Configure** on an entry changes its entities, and renaming the entry renames the zone. Deleting the entry deletes the zone's schedule and learned data. To change a zone ID without losing them, use the [`rename_zone`](#actions) action, then update your own automations and the card options that use the old ID.

## Thermostats

| Thermostat | |
|---|---|
| Without presets | Use temperatures in the slots. Holiday mode heats below 12 °C and, if the thermostat can cool, cools above 30 °C, until you set other temperatures on the card |
| Cooling | In `cool` mode, rooms are pre-cooled just as they are pre-heated in `heat` mode. The cooling rate is learned separately |
| Heating and cooling | A slot can have a second temperature: heat below the first, cool above it. Without it, the thermostat's upper limit stays where it is |
| `heat_cool` or `auto` with a single target | Pre-heats but does not pre-cool, because a lower target there is usually a setback |

The scheduler never switches the thermostat's mode.

If a thermostat is offline or does not respond, the change is repeated every minute, and as soon as the thermostat is back, until it succeeds or the next slot replaces it. The Schedule sensor's `applied` attribute is `false` in the meantime. It also stays `false` if the thermostat refuses a target, for example one below its minimum; the reason is in the log.

## Card

```yaml
type: custom:hestia-schedule-card
default_zone: downstairs   # optional: tab selected on load
zone_id: downstairs        # optional: show only this zone
show_current_temp: true    # optional: room temperature in the tabs
```

- **Colours** follow the target temperature, from blue (6 °C) through green to red (25 °C).
- **Needle**: the current time, with a flame while the zone is heating or a snowflake while it is cooling.
- **Gradient with a small flame or snowflake**: a pre-heat or pre-cool of the last seven days, from its actual start to the slot it was for.
- **Bell**: you are notified before this change.
- **Red icon**: the change was skipped or undone; the icon shows what was kept instead.

All times are in the **server's** time zone. If your device is in another one, a label such as `(Europe/London)` says so.

Click a day to edit it. Each slot has a start time, a preset or a temperature, and an optional notification. **Copy to days** saves the same slots to other days as well.

![Day Editor](assets/screenshot2.png)

A slot lasts until the next one, also past midnight.

## Notifications

Notifications need the MQTT integration. If a slot has a bell and MQTT is not set up, Home Assistant shows a repair issue. If MQTT is set up but its broker is down, no notification is sent. Either way the change goes ahead on time.

For a slot with a bell, the scheduler publishes an MQTT message a set time before the change (15 minutes by default). An automation turns it into a phone notification:

- **Cancel** skips the change until the next slot.
- **No answer**: the change goes ahead and a second notification offers **Restore**, until the next slot but for at most 6 hours.

The automations are in [docs/architecture.md](docs/architecture.md#server-2-automations).

## Holiday mode

Choose when you will be back at the top of the card and press **Holiday**. Every enabled zone switches to its Holiday target, Away unless you change it at the bottom of the card. **Cancel** resumes the schedule at once.

Heating starts early enough to reach the target at your return, however long that takes. The target is the scheduled slot or the Home preset, whichever is warmer (cooler in `cool` mode), and is held until the next slot.

**Reminder when everyone is out.** [This automation](docs/architecture.md#ask-for-holiday-mode-when-nobody-is-home) sends a notification once nobody has been home for 3 hours. Reply with your return, such as `3d`, to turn Holiday mode on, or ignore it to leave the schedule running.

The return can be up to 60 days away. The `set_holiday` action and MQTT also accept `3d`, `2w`, `36h`, `28/11`, `28/11 18:00` and `28/11/2026 18:00`; without a time, 18:00 is used.

## Entities

Each zone is a device with five sensors:

| Sensor | State | Main attributes |
|---|---|---|
| Schedule | Active preset or temperature, `idle` or `disabled` | `applied`, `next_preset`, `next_temperature`, `next_temperature_high`, `next_time`, `next_transition`, `preheating`, `holiday_active`, `holiday_until`, `holiday_target` |
| Pre-heat | `preheating`, `precooling`, `scheduled`, `idle` or `disabled` | `mode`, `target_slot_time`, `resolved_target_temp`, `current_room_temp`, `temp_delta`, `outside_temp`, `adjusted_heat_rate_c_hr`, `lead_minutes`, `preheat_started_at`, `preheat_start_room_temp` |
| Next pre-heat | Start of the running or next planned pre-heat | `active`, `mode`, `target_slot_time`, `target_preset`, `target_temperature`, `target_temperature_high`, `target_transition`, `lead_minutes`, `holiday_return` |
| Base heat rate | Learned, °C/h | `history_count`, `last_event_at`, `last_event_completed`; once learned, `cooling_rate`, `cooling_loss_factor`, `cooling_history_count` |
| Loss factor | Learned, per °C | |

*Next pre-heat* is `unknown` when none is planned or the room temperature is not known yet.

## Actions

All are named `hestia_scheduler.<action>`. **Developer Tools → Actions** describes their fields.

| Action | |
|---|---|
| `set_zone_schedule` | Replace one day of a zone's schedule |
| `enable_zone`, `disable_zone` | Turn a zone's schedule on or off; off leaves the thermostat as it is |
| `skip_next_transition` | Skip the next change |
| `rename_zone` | Change a zone ID, keeping its schedule, learned data and entities |
| `set_holiday`, `clear_holiday` | Start or end Holiday mode |
| `set_zone_holiday_target` | Set a zone's Holiday preset or temperature |
| `set_thermal_parameters`, `reset_thermal_parameters` | Set the learned values, or return them to the defaults |
| `clear_heat_history` | Forget the recorded heat-ups and cool-downs but keep the learned values |
| `set_preset_temperature`, `remove_preset_temperature` | Correct or forget a learned preset temperature |

`set_thermal_parameters` and the two preset actions change the heating values, or the cooling values with `mode: cool`.

```yaml
action: hestia_scheduler.set_zone_schedule
data:
  zone_id: downstairs
  day: mon
  slots:
    - time: "07:30"
      preset: home
    - time: "08:30"
      preset: away
      preemptable: true          # notify first ...
      preempt_lead_minutes: 15   # ... this long before
    - time: "17:00"
      temperature: 20.5
      temperature_high: 25       # optional: cool above this
```

## Development

```bash
pip install pytest && python -m pytest tests        # fast, without Home Assistant
pip install pytest-homeassistant-custom-component paho-mqtt
python -m pytest tests/integration                  # in a real Home Assistant
```

Run them separately: the first set replaces Home Assistant with stubs.

## License

MIT, see [LICENSE](LICENSE).
