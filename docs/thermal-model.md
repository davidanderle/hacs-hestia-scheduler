# Thermal model

How the scheduler decides when to start heating, and what it learns.

## Estimate

```
rate         = base_heat_rate × max(0.3, 1 − loss_factor × (10 °C − outside_temp))
lead_minutes = (target − room) / rate × 60 × 1.10
```

- **`base_heat_rate`** (°C/h): how fast the room warms when it is 10 °C outside.
- **`loss_factor`** (per °C): how much each degree colder slows that down. Default 0.03.
- **1.10** is a safety margin. Without it, about half of all pre-heats would finish late.

Without an outside sensor, 10 °C is assumed. The lead is at least 5 minutes and at most 4 hours; the return from Holiday mode has no upper limit.

**Cooling** uses the same formula with a base rate and loss factor of its own, and the temperatures turned round: `room − target`, and `outside_temp − 25 °C`, because hot weather is what slows cooling down. The base rate starts at 1.0 °C/h.

## Learning

A pre-heat is recorded when the room comes within 0.3 °C of the target. If it misses the target, tracking continues until the target is reached, the next slot begins or the thermostat is turned off or to another mode, and the event is stored with `completed: false`. Both kinds count, because both measure a rate.

An event is rejected, with the reason in the log, if the room warmed (or cooled) by less than 0.5 °C, if it took less than 5 minutes, or if the rate is outside 0.02–10 °C/h. The last 50 events are kept.

**Base heat rate** is a moving average of the observed rates, corrected to 10 °C outside. Event *n* has weight `max(0.15, 1 / (n + 1))`: the first counts for 50 %, the second for 33 %, and from the sixth on each counts for 15 %. Range 0.05–5.0.

**Loss factor** can only be learned from events at different outside temperatures. It is fitted by weighted least squares over the last 20 events, and only once there are at least 5 of them with a spread (standard deviation) of at least 2 °C. Until then it keeps its value. Range 0.005–0.1.

The [maintenance actions](../README.md#actions) set or reset both values.

## Planning

The plan is refreshed whenever the room or outside temperature changes, and the timer moves once the start differs by more than a minute.

**Look-ahead.** All transitions that may need heat before the next one are considered, and the earliest start wins. With Eco at 16:00 and Home at 17:00, heating for Home can start before 16:00. The Eco slot then becomes active on schedule but does not interrupt the heating. Heating and cooling are not mixed: the look-ahead ends at the first slot that needs the other one.

**Unknown temperature.** After a restart the thermostat may not report a room temperature yet. No pre-heat is planned until it does (`lead_minutes` is `null`, not `0`). Scheduled slots still apply on time.

**Preset temperatures** are read from the thermostat's `<preset>_temp` attributes if it has them, and otherwise learned when a preset is active. Heating and cooling have separate ones.

## Bands on the card

Each pre-heat is stored as a marker under its target slot's weekday and time. The card draws it from the actual start to the target slot, across midnight if necessary. A marker is removed

- a week after the pre-heat started, so the card only shows the last seven days, also during a long Holiday;
- when the same slot is pre-heated again;
- when its slot is deleted from the schedule.

Marks for skipped and restored slots expire after a week too.
