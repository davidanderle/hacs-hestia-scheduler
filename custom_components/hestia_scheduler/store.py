"""Persistent storage for Hestia Scheduler.

Holds what the user and the thermal model produce at runtime: schedules, learned
parameters, Holiday mode and the card's pre-heat bands.  What a zone *is* (its
name, climate entity and outside sensor) belongs to its config entry and is only
mirrored here in memory.

Written to .storage/hestia_scheduler.storage, which HA backups include.
"""
from __future__ import annotations

import logging
from collections import OrderedDict
from dataclasses import dataclass, field, asdict, replace
from datetime import datetime, timedelta
from typing import Any, cast

from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.storage import Store
import homeassistant.util.dt as dt_util

from .const import (
    DOMAIN,
    STORAGE_KEY,
    STORAGE_VERSION,
    SAVE_DELAY,
    HISTORY_RETENTION_DAYS,
    WEEKDAYS,
    COOL,
    HEAT,
    DEFAULT_COOL_RATE,
    DEFAULT_HEAT_RATE_UNDERFLOOR,
    DEFAULT_LOSS_FACTOR,
    ATTR_ZONE_ID,
    ATTR_ZONE_NAME,
    ATTR_CLIMATE_ENTITY,
    ATTR_OUTSIDE_TEMP_ENTITY,
    ATTR_ENABLED,
    ATTR_DAYS,
    ATTR_TIME,
    ATTR_TEMPERATURE,
    ATTR_TEMPERATURE_HIGH,
    ATTR_PRESET,
    ATTR_PREEMPTABLE,
    ATTR_PREEMPT_LEAD_MINUTES,
    ATTR_THERMAL,
    ATTR_COOLING,
    ATTR_BASE_HEAT_RATE,
    ATTR_LOSS_FACTOR,
    ATTR_HEAT_HISTORY,
    ATTR_PREHEAT_MARKERS,
    ATTR_PRESET_TEMPERATURES,
    ATTR_SHUTDOWN_TIME,
    ATTR_UNAPPLIED_ZONES,
    ATTR_ZONES,
    ATTR_SLOT_OVERRIDES,
    ATTR_HOLIDAY,
    ATTR_HOLIDAY_TARGET,
    ATTR_HOLIDAY_UNTIL,
    ATTR_HOLIDAY_SET_AT,
    ATTR_HOLIDAY_SOURCE,
    DEFAULT_PREEMPT_LEAD_MINUTES,
    MAX_HEAT_HISTORY,
)

_LOGGER = logging.getLogger(__name__)

DATA_REGISTRY = f"{DOMAIN}_storage"


# ---------------------------------------------------------------------------
# Dataclasses
# ---------------------------------------------------------------------------

@dataclass
class ScheduleSlot:
    """A single time-based schedule slot."""
    time: str                            # "HH:MM" 24-hour
    temperature: float | None = None     # direct temperature target
    preset: str | None = None            # preset name (home/away/eco/sleep/boost)
    preemptable: bool = False            # notify before this transition
    preempt_lead_minutes: int = DEFAULT_PREEMPT_LEAD_MINUTES
    # Cool above this; without it ``temperature`` is the only target.
    temperature_high: float | None = None

    def __post_init__(self):
        if self.temperature is None and self.preset is None:
            raise ValueError(f"Slot at {self.time} must specify either temperature or preset")
        if self.temperature is not None and self.preset is not None:
            raise ValueError(f"Slot at {self.time} cannot specify both temperature and preset")
        if self.temperature_high is not None:
            if self.temperature is None:
                raise ValueError(f"Slot at {self.time}: temperature_high needs a temperature")
            if self.temperature_high < self.temperature:
                raise ValueError(
                    f"Slot at {self.time}: temperature_high is below temperature"
                )

    @property
    def label(self) -> str:
        """The target as shown to the user."""
        if self.preset is not None:
            return self.preset
        if self.temperature_high is not None:
            return f"{self.temperature}–{self.temperature_high}°C"
        return f"{self.temperature}°C"

    def same_target(self, other: "ScheduleSlot") -> bool:
        return (self.preset, self.temperature, self.temperature_high) == (
            other.preset, other.temperature, other.temperature_high
        )

    def to_dict(self) -> dict:
        return {
            ATTR_TIME: self.time,
            ATTR_TEMPERATURE: self.temperature,
            ATTR_TEMPERATURE_HIGH: self.temperature_high,
            ATTR_PRESET: self.preset,
            ATTR_PREEMPTABLE: self.preemptable,
            ATTR_PREEMPT_LEAD_MINUTES: self.preempt_lead_minutes,
        }

    @classmethod
    def from_dict(cls, data: dict) -> "ScheduleSlot":
        return cls(
            time=data[ATTR_TIME],
            temperature=data.get(ATTR_TEMPERATURE),
            temperature_high=data.get(ATTR_TEMPERATURE_HIGH),
            preset=data.get(ATTR_PRESET),
            preemptable=data.get(ATTR_PREEMPTABLE, False),
            preempt_lead_minutes=data.get(ATTR_PREEMPT_LEAD_MINUTES, DEFAULT_PREEMPT_LEAD_MINUTES),
        )


@dataclass
class HeatUpEvent:
    """A recorded heat-up (or cool-down) event for the thermal model."""
    timestamp: str               # ISO format
    start_temp: float
    target_temp: float
    outside_temp: float | None
    minutes_to_reach: float
    completed: bool = True

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict) -> "HeatUpEvent":
        return cls(**data)


@dataclass
class PreHeatMarker:
    """One persisted pre-heat band, keyed by its target schedule slot."""

    start_time: str
    target_slot_time: str
    start_temp: float | None
    reached_temp: float | None
    completed: bool = False
    tracking_ended_at: str | None = None
    cooling: bool = False

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict) -> "PreHeatMarker":
        return cls(
            start_time=str(data["start_time"]),
            target_slot_time=str(data["target_slot_time"]),
            start_temp=(
                float(data["start_temp"])
                if data.get("start_temp") is not None
                else None
            ),
            reached_temp=(
                float(data["reached_temp"])
                if data.get("reached_temp") is not None
                else None
            ),
            completed=bool(data.get("completed", False)),
            tracking_ended_at=(
                str(data["tracking_ended_at"])
                if data.get("tracking_ended_at") is not None
                else None
            ),
            cooling=bool(data.get("cooling", False)),
        )


@dataclass
class HolidayConfig:
    """Persisted whole-house holiday period."""

    until: datetime
    set_at: datetime
    source: str = "service"

    def is_active(self, now: datetime) -> bool:
        """Return whether this holiday period contains ``now``."""
        return (
            dt_util.as_utc(self.set_at)
            <= dt_util.as_utc(now)
            < dt_util.as_utc(self.until)
        )

    def to_dict(self) -> dict:
        return {
            ATTR_HOLIDAY_UNTIL: self.until.isoformat(),
            ATTR_HOLIDAY_SET_AT: self.set_at.isoformat(),
            ATTR_HOLIDAY_SOURCE: self.source,
        }

    @classmethod
    def from_dict(cls, data: dict) -> "HolidayConfig":
        until = dt_util.parse_datetime(data[ATTR_HOLIDAY_UNTIL])
        set_at = dt_util.parse_datetime(data[ATTR_HOLIDAY_SET_AT])
        if until is None or set_at is None:
            raise ValueError("Invalid persisted Holiday mode date/time")
        if until.tzinfo is None or set_at.tzinfo is None:
            raise ValueError("Persisted Holiday mode date/time has no timezone")
        return cls(
            until=dt_util.as_utc(until),
            set_at=dt_util.as_utc(set_at),
            source=data.get(ATTR_HOLIDAY_SOURCE, "service"),
        )


@dataclass
class ZoneThermalParams:
    """Per-zone thermal model parameters, for heating or for cooling."""
    base_heat_rate: float = DEFAULT_HEAT_RATE_UNDERFLOOR   # C/hr at the reference outside temp
    loss_factor: float = DEFAULT_LOSS_FACTOR
    history: list[HeatUpEvent] = field(default_factory=list)
    preset_temperatures: dict[str, float] = field(default_factory=dict)

    def to_dict(self) -> dict:
        return {
            ATTR_BASE_HEAT_RATE: self.base_heat_rate,
            ATTR_LOSS_FACTOR: self.loss_factor,
            ATTR_HEAT_HISTORY: [e.to_dict() for e in self.history],
            ATTR_PRESET_TEMPERATURES: self.preset_temperatures,
        }

    @classmethod
    def from_dict(cls, data: dict) -> "ZoneThermalParams":
        # Older storage also carried a per-zone "ref_outside_temp"; it was never
        # anything but the constant REF_OUTSIDE_TEMP and is ignored here.
        history = [HeatUpEvent.from_dict(e) for e in data.get(ATTR_HEAT_HISTORY, [])]
        return cls(
            base_heat_rate=data.get(ATTR_BASE_HEAT_RATE, DEFAULT_HEAT_RATE_UNDERFLOOR),
            loss_factor=data.get(ATTR_LOSS_FACTOR, DEFAULT_LOSS_FACTOR),
            history=history,
            preset_temperatures=data.get(ATTR_PRESET_TEMPERATURES, {}),
        )


@dataclass
class ZoneConfig:
    """A heating zone."""
    zone_id: str
    # Mirrored from the zone's config entry (async_claim_zone), never persisted.
    name: str = ""
    climate_entity: str = ""
    outside_temp_entity: str | None = None
    # Persisted
    enabled: bool = True
    days: dict[str, list[ScheduleSlot]] = field(default_factory=dict)
    thermal: ZoneThermalParams = field(default_factory=ZoneThermalParams)
    cooling: ZoneThermalParams = field(
        default_factory=lambda: ZoneThermalParams(base_heat_rate=DEFAULT_COOL_RATE)
    )
    # Tracks slots that were skipped or rolled back this week.
    # Key: "day:HH:MM", value: {"at": ISO timestamp, "restored_preset": str|None, "restored_temp": float|None}
    slot_overrides: dict[str, dict] = field(default_factory=dict)
    # Last pre-heat marker for each weekday and target slot.  A new occurrence
    # replaces only that slot's marker, not the other pre-heats on the day.
    preheat_markers: dict[str, dict[str, PreHeatMarker]] = field(
        default_factory=dict
    )
    holiday_target: ScheduleSlot = field(
        default_factory=lambda: ScheduleSlot(time="00:00", preset="away")
    )

    def __post_init__(self):
        # Ensure all weekdays are present
        for day in WEEKDAYS:
            if day not in self.days:
                self.days[day] = []

    def thermal_for(self, mode: str) -> ZoneThermalParams:
        return self.cooling if mode == COOL else self.thermal

    def to_dict(self) -> dict:
        return {
            ATTR_ZONE_ID: self.zone_id,
            ATTR_ENABLED: self.enabled,
            ATTR_DAYS: {
                day: [slot.to_dict() for slot in slots]
                for day, slots in self.days.items()
            },
            ATTR_THERMAL: self.thermal.to_dict(),
            ATTR_COOLING: self.cooling.to_dict(),
            ATTR_SLOT_OVERRIDES: self.slot_overrides,
            ATTR_PREHEAT_MARKERS: {
                day: {
                    slot_time: marker.to_dict()
                    for slot_time, marker in markers.items()
                }
                for day, markers in self.preheat_markers.items()
                if markers
            },
            ATTR_HOLIDAY_TARGET: self.holiday_target.to_dict(),
        }

    @classmethod
    def from_dict(cls, data: dict) -> "ZoneConfig":
        days: dict[str, list[ScheduleSlot]] = {}
        for day, slots in data.get(ATTR_DAYS, {}).items():
            days[day] = [ScheduleSlot.from_dict(s) for s in slots]
        thermal = ZoneThermalParams.from_dict(data.get(ATTR_THERMAL, {}))
        raw_markers = data.get(ATTR_PREHEAT_MARKERS, {})
        markers: dict[str, dict[str, PreHeatMarker]] = {}
        for day, day_markers in raw_markers.items():
            if day not in WEEKDAYS or not isinstance(day_markers, dict):
                continue
            # Before per-slot markers were introduced, each weekday directly
            # contained one marker.  Its own target_slot_time is the new key.
            if "start_time" in day_markers:
                marker = PreHeatMarker.from_dict(day_markers)
                markers[day] = {marker.target_slot_time: marker}
                continue
            parsed: dict[str, PreHeatMarker] = {}
            for slot_time, marker_data in day_markers.items():
                marker = PreHeatMarker.from_dict(marker_data)
                # The value is authoritative if an externally edited storage
                # file has a key which disagrees with the marker payload.
                parsed[marker.target_slot_time] = marker
            if parsed:
                markers[day] = parsed

        zone = cls(
            zone_id=data[ATTR_ZONE_ID],
            enabled=data.get(ATTR_ENABLED, True),
            days=days,
            thermal=thermal,
            cooling=ZoneThermalParams.from_dict(
                {ATTR_BASE_HEAT_RATE: DEFAULT_COOL_RATE, **data.get(ATTR_COOLING, {})}
            ),
            slot_overrides=data.get(ATTR_SLOT_OVERRIDES, {}),
            preheat_markers=markers,
            holiday_target=ScheduleSlot.from_dict(
                data.get(
                    ATTR_HOLIDAY_TARGET,
                    {ATTR_TIME: "00:00", ATTR_PRESET: "away"},
                )
            ),
        )
        zone.prune_slot_history()
        return zone

    def prune_slot_history(self) -> None:
        """Drop pre-heat markers and overrides whose schedule slot is gone."""
        times = {day: {slot.time for slot in slots} for day, slots in self.days.items()}
        markers = {
            day: {t: m for t, m in day_markers.items() if t in times.get(day, ())}
            for day, day_markers in self.preheat_markers.items()
        }
        self.preheat_markers = {day: kept for day, kept in markers.items() if kept}
        self.slot_overrides = {
            key: info
            for key, info in self.slot_overrides.items()
            if key.partition(":")[2] in times.get(key.partition(":")[0], ())
        }

    def without_expired_history(self, now: datetime) -> "ZoneConfig":
        """Return this zone without history older than a rolling week.

        Pre-heat bands expire a week after the pre-heat *started*, so a band
        vanishes when the time of day it covers comes round again, and is not
        mistaken for a pre-heat that is running now.  Returns ``self`` when
        nothing has expired.
        """
        markers = {
            day: {
                t: m for t, m in day_markers.items()
                if not _history_expired(m.start_time, now)
            }
            for day, day_markers in self.preheat_markers.items()
        }
        markers = {day: kept for day, kept in markers.items() if kept}
        overrides = {
            key: info for key, info in self.slot_overrides.items()
            if not _history_expired(info.get("at"), now)
        }
        if markers == self.preheat_markers and overrides == self.slot_overrides:
            return self
        return replace(self, preheat_markers=markers, slot_overrides=overrides)


def _history_expired(timestamp: str | None, now: datetime) -> bool:
    """Return whether ``timestamp`` is a week or more ago (server wall-clock days)."""
    then = dt_util.parse_datetime(timestamp) if timestamp else None
    if then is None:
        return True
    expiry = dt_util.as_local(then) + timedelta(days=HISTORY_RETENTION_DAYS)
    return dt_util.as_utc(expiry) <= now


def normalise_zone_id(value: str) -> str:
    """Return ``value`` as a zone ID.  Raises ValueError if it cannot be one."""
    zone_id = value.strip().lower().replace(" ", "_")
    # The ID is a level in the MQTT topics (hestia/scheduler/<id>/...).
    if not zone_id or any(char in zone_id for char in "/+#"):
        raise ValueError(
            f"Invalid zone ID {zone_id!r}: must not be empty or contain '/', '+' or '#'"
        )
    return zone_id


def _normalise_slots(slots: list[dict]) -> list[ScheduleSlot]:
    """Validate, normalise ("7:5" -> "07:05") and sort a day's slots.

    Raises ValueError on malformed input so the WebSocket/service caller gets
    an error instead of a schedule that later crashes the engine.
    """
    out: list[ScheduleSlot] = []
    seen: set[str] = set()
    for raw in slots:
        if not isinstance(raw, dict):
            raise ValueError(f"Invalid slot {raw!r}")
        try:
            h_str, m_str = str(raw[ATTR_TIME]).split(":")[:2]
            h, m = int(h_str), int(m_str)
        except (KeyError, ValueError) as err:
            raise ValueError(f"Invalid slot time in {raw!r}") from err
        if not (0 <= h <= 23 and 0 <= m <= 59):
            raise ValueError(f"Invalid slot time in {raw!r}")
        time_str = f"{h:02d}:{m:02d}"
        if time_str in seen:
            raise ValueError(f"Duplicate slot time {time_str}")
        seen.add(time_str)
        slot = dict(raw)
        slot[ATTR_TIME] = time_str
        for key in (ATTR_TEMPERATURE, ATTR_TEMPERATURE_HIGH):
            temp = slot.get(key)
            if temp is None:
                continue
            try:
                temp = float(temp)
            except (TypeError, ValueError) as err:
                raise ValueError(f"Invalid {key} in {raw!r}") from err
            if temp != temp:  # NaN
                raise ValueError(f"Invalid {key} in {raw!r}")
            slot[key] = temp
        out.append(ScheduleSlot.from_dict(slot))  # raises on preset/temperature conflicts
    out.sort(key=lambda s: s.time)
    return out


# ---------------------------------------------------------------------------
# ScheduleStorage
# ---------------------------------------------------------------------------

class ScheduleStorage:
    """Holds all zone data in memory and persists to .storage/."""

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass
        self.zones: OrderedDict[str, ZoneConfig] = OrderedDict()
        # Zones that still have to be moved into a config entry of their own:
        # zone_id -> {name, climate_entity, outside_temp_entity}.  Persisted
        # with the zone until then, so an interrupted migration can resume.
        self._legacy: dict[str, dict] = {}
        self.shutdown_time: str | None = None
        # Zones whose thermostat had not taken the active slot at shutdown.
        self.unapplied_zones: list[str] = []
        self.holiday: HolidayConfig | None = None
        self._store = Store(hass, STORAGE_VERSION, STORAGE_KEY)

    async def async_load(self) -> None:
        """Load data from .storage/ into memory."""
        data = await self._store.async_load()
        zones: OrderedDict[str, ZoneConfig] = OrderedDict()
        storage_changed = False

        if data is not None:
            for zone_data in data.get(ATTR_ZONES, []):
                try:
                    zone = ZoneConfig.from_dict(zone_data).without_expired_history(
                        dt_util.utcnow()
                    )
                    zones[zone.zone_id] = zone
                    if zone_data.get(ATTR_CLIMATE_ENTITY):
                        self._legacy[zone.zone_id] = {
                            ATTR_ZONE_NAME: zone_data.get(ATTR_ZONE_NAME) or zone.zone_id,
                            ATTR_CLIMATE_ENTITY: zone_data[ATTR_CLIMATE_ENTITY],
                            ATTR_OUTSIDE_TEMP_ENTITY: zone_data.get(
                                ATTR_THERMAL, {}
                            ).get(ATTR_OUTSIDE_TEMP_ENTITY),
                        }
                    saved = zone.to_dict()
                    if any(
                        zone_data.get(key, {}) != saved[key]
                        for key in (ATTR_PREHEAT_MARKERS, ATTR_SLOT_OVERRIDES)
                    ):
                        storage_changed = True
                except Exception as err:
                    _LOGGER.error("Failed to load zone %s: %s", zone_data.get(ATTR_ZONE_ID), err)

            self.shutdown_time = data.get(ATTR_SHUTDOWN_TIME)
            self.unapplied_zones = data.get(ATTR_UNAPPLIED_ZONES, [])
            holiday_data = data.get(ATTR_HOLIDAY)
            if holiday_data:
                try:
                    self.holiday = HolidayConfig.from_dict(holiday_data)
                except (KeyError, TypeError, ValueError) as err:
                    _LOGGER.error("Failed to load holiday state: %s", err)

        self.zones = zones
        if storage_changed:
            # Persist marker migration and pruning without waiting for a later
            # schedule edit.
            self.async_schedule_save()
        _LOGGER.debug("Loaded %d zones from storage", len(self.zones))

    @callback
    def async_schedule_save(self) -> None:
        self._store.async_delay_save(self._data_to_save, SAVE_DELAY)

    async def async_save(self) -> None:
        await self._store.async_save(self._data_to_save())

    @callback
    def _data_to_save(self) -> dict:
        data: dict[str, Any] = {
            ATTR_ZONES: [
                {**zone.to_dict(), **self._legacy.get(zone.zone_id, {})}
                for zone in self.zones.values()
            ],
        }
        if self.shutdown_time:
            data[ATTR_SHUTDOWN_TIME] = self.shutdown_time
            if self.unapplied_zones:
                data[ATTR_UNAPPLIED_ZONES] = self.unapplied_zones
        if self.holiday:
            data[ATTR_HOLIDAY] = self.holiday.to_dict()
        return data

    async def async_delete(self) -> None:
        _LOGGER.info("Removing all Hestia Scheduler data")
        self.zones = OrderedDict()
        self._legacy = {}
        self.holiday = None
        await self._store.async_remove()

    # ------------------------------------------------------------------
    # Zone CRUD
    # ------------------------------------------------------------------

    @callback
    def async_get_zone(self, zone_id: str) -> ZoneConfig | None:
        return self.zones.get(zone_id)

    @callback
    def async_get_all_zones(self) -> list[ZoneConfig]:
        return list(self.zones.values())

    @callback
    def async_claim_zone(
        self,
        zone_id: str,
        *,
        name: str,
        climate_entity: str,
        outside_temp_entity: str | None,
        base_heat_rate: float = DEFAULT_HEAT_RATE_UNDERFLOOR,
    ) -> ZoneConfig:
        """Attach a config entry's settings to its zone, creating it if new.

        ``base_heat_rate`` only seeds the model of a new zone.
        """
        zone = self.zones.get(zone_id) or ZoneConfig(
            zone_id=zone_id,
            thermal=ZoneThermalParams(base_heat_rate=base_heat_rate),
        )
        zone = self.zones[zone_id] = replace(
            zone,
            name=name,
            climate_entity=climate_entity,
            outside_temp_entity=outside_temp_entity,
        )
        self._legacy.pop(zone_id, None)
        self.async_schedule_save()
        return zone

    @property
    def legacy_zones(self) -> dict[str, dict]:
        """Zones waiting for their own config entry, with its settings."""
        return dict(self._legacy)

    @callback
    def async_add_legacy_zone(self, conf: dict) -> None:
        """Queue a zone from a version 1 config entry, unless already queued."""
        zone_id = conf[ATTR_ZONE_ID]
        if zone_id in self._legacy:
            return
        if zone_id not in self.zones:
            self.zones[zone_id] = ZoneConfig(
                zone_id=zone_id,
                thermal=ZoneThermalParams(
                    base_heat_rate=conf.get(
                        ATTR_BASE_HEAT_RATE, DEFAULT_HEAT_RATE_UNDERFLOOR
                    )
                ),
            )
        self._legacy[zone_id] = {
            ATTR_ZONE_NAME: conf.get(ATTR_ZONE_NAME) or zone_id,
            ATTR_CLIMATE_ENTITY: conf[ATTR_CLIMATE_ENTITY],
            ATTR_OUTSIDE_TEMP_ENTITY: conf.get(ATTR_OUTSIDE_TEMP_ENTITY) or None,
        }
        self.async_schedule_save()

    @callback
    def async_set_zone_enabled(self, zone_id: str, enabled: bool) -> ZoneConfig:
        zone = self.zones[zone_id] = replace(self.zones[zone_id], enabled=enabled)
        self.async_schedule_save()
        return zone

    @callback
    def async_update_zone_schedule(self, zone_id: str, day: str, slots: list[dict]) -> ZoneConfig:
        zone = self.zones[zone_id]
        updated = replace(zone, days={**zone.days, day: _normalise_slots(slots)})
        updated.prune_slot_history()
        self.zones[zone_id] = updated
        self.async_schedule_save()
        return updated

    @callback
    def async_set_zone_holiday_target(
        self,
        zone_id: str,
        *,
        preset: str | None = None,
        temperature: float | None = None,
        temperature_high: float | None = None,
    ) -> ZoneConfig:
        """Set the target used by an enabled zone during holiday mode."""
        target = ScheduleSlot(
            time="00:00",
            preset=preset,
            temperature=float(temperature) if temperature is not None else None,
            temperature_high=(
                float(temperature_high) if temperature_high is not None else None
            ),
        )
        zone = self.zones[zone_id]
        updated = replace(zone, holiday_target=target)
        self.zones[zone_id] = updated
        self.async_schedule_save()
        return updated

    @callback
    def async_rename_zone(self, zone_id: str, new_zone_id: str) -> ZoneConfig:
        """Change a zone's ID, keeping its schedule, thermal data and position."""
        if zone_id not in self.zones:
            raise KeyError(zone_id)
        if new_zone_id in self.zones:
            raise ValueError(f"Zone {new_zone_id!r} already exists")
        renamed = replace(self.zones[zone_id], zone_id=new_zone_id)
        items = [
            (new_zone_id, renamed) if zid == zone_id else (zid, zone)
            for zid, zone in self.zones.items()
        ]
        self.zones = OrderedDict(items)  # rebuilt to keep the zone order
        self.async_schedule_save()
        return renamed

    @callback
    def async_delete_zone(self, zone_id: str) -> bool:
        if zone_id not in self.zones:
            return False
        del self.zones[zone_id]
        self._legacy.pop(zone_id, None)
        self.async_schedule_save()
        return True

    @callback
    def async_update_thermal_params(
        self, zone_id: str, thermal: ZoneThermalParams, mode: str = HEAT
    ) -> None:
        zone = self.zones[zone_id]
        key = ATTR_COOLING if mode == COOL else ATTR_THERMAL
        self.zones[zone_id] = replace(zone, **{key: thermal})
        self.async_schedule_save()

    @callback
    def async_append_heat_event(
        self, zone_id: str, event: HeatUpEvent, mode: str = HEAT
    ) -> None:
        zone = self.zones.get(zone_id)
        if not zone:
            return
        params = zone.thermal_for(mode)
        history = [*params.history, event][-MAX_HEAT_HISTORY:]
        self.async_update_thermal_params(
            zone_id, replace(params, history=history), mode
        )

    @callback
    def async_clear_heat_history(self, zone_id: str) -> None:
        """Remove every learned heat-up and cool-down sample for a zone."""
        zone = self.zones[zone_id]
        for mode in (HEAT, COOL):
            self.async_update_thermal_params(
                zone_id, replace(zone.thermal_for(mode), history=[]), mode
            )

    @callback
    def async_set_preset_temperature(
        self, zone_id: str, preset: str, temperature: float, mode: str = HEAT
    ) -> None:
        """Set one persisted preset-to-temperature mapping."""
        params = self.zones[zone_id].thermal_for(mode)
        presets = {**params.preset_temperatures, preset: float(temperature)}
        self.async_update_thermal_params(
            zone_id, replace(params, preset_temperatures=presets), mode
        )

    @callback
    def async_remove_preset_temperature(
        self, zone_id: str, preset: str, mode: str = HEAT
    ) -> bool:
        """Remove one persisted preset-to-temperature mapping."""
        params = self.zones[zone_id].thermal_for(mode)
        if preset not in params.preset_temperatures:
            return False
        presets = dict(params.preset_temperatures)
        del presets[preset]
        self.async_update_thermal_params(
            zone_id, replace(params, preset_temperatures=presets), mode
        )
        return True

    # ------------------------------------------------------------------
    # Persisted pre-heat markers
    # ------------------------------------------------------------------

    @callback
    def async_set_preheat_marker(
        self, zone_id: str, day: str, marker: PreHeatMarker
    ) -> None:
        """Store the latest pre-heat band for one target slot on ``day``."""
        if day not in WEEKDAYS:
            raise ValueError(f"Invalid weekday {day!r}")
        zone = self.zones[zone_id]
        markers = {
            marker_day: dict(day_markers)
            for marker_day, day_markers in zone.preheat_markers.items()
        }
        markers.setdefault(day, {})[marker.target_slot_time] = marker
        self.zones[zone_id] = replace(zone, preheat_markers=markers)
        self.async_schedule_save()

    @callback
    def async_purge_expired(self, now: datetime) -> list[str]:
        """Drop history older than a rolling week; return the zones changed."""
        changed = []
        for zone_id, zone in self.zones.items():
            kept = zone.without_expired_history(now)
            if kept is not zone:
                self.zones[zone_id] = kept
                changed.append(zone_id)
        if changed:
            self.async_schedule_save()
        return changed

    # ------------------------------------------------------------------
    # Slot override tracking (skipped / rolled-back occurrences)
    # ------------------------------------------------------------------

    @callback
    def async_set_slot_override(self, zone_id: str, key: str, info: dict) -> None:
        """Record that a slot was skipped or rolled back.

        key  -- "day:HH:MM", e.g. "mon:08:30"
        info -- {"at": ISO timestamp, "restored_preset": str|None, "restored_temp": float|None}
        """
        zone = self.zones.get(zone_id)
        if zone is None:
            return
        zone.slot_overrides[key] = info
        self.async_schedule_save()

    @callback
    def async_clear_slot_override(self, zone_id: str, key: str) -> None:
        """Remove a slot override when the slot fires normally."""
        zone = self.zones.get(zone_id)
        if zone is None:
            return
        if key in zone.slot_overrides:
            del zone.slot_overrides[key]
            self.async_schedule_save()

    # ------------------------------------------------------------------
    # Holiday mode
    # ------------------------------------------------------------------

    @callback
    def async_set_holiday(
        self, until: datetime, set_at: datetime, source: str
    ) -> None:
        self.holiday = HolidayConfig(until=until, set_at=set_at, source=source)
        self.async_schedule_save()

    @callback
    def async_clear_holiday(self) -> None:
        if self.holiday is not None:
            self.holiday = None
            self.async_schedule_save()

    # ------------------------------------------------------------------
    # Shutdown timestamp (for restart recovery)
    # ------------------------------------------------------------------

    @callback
    def async_get_shutdown_time(self) -> str | None:
        ts = self.shutdown_time
        self.shutdown_time = None
        self.async_schedule_save()
        return ts

    async def async_set_shutdown_time(self, value: str, unapplied: list[str]) -> None:
        self.shutdown_time = value
        self.unapplied_zones = unapplied
        await self.async_save()


async def async_get_registry(hass: HomeAssistant) -> ScheduleStorage:
    """Return (or create) the ScheduleStorage instance bound to this hass."""
    task = hass.data.get(DATA_REGISTRY)
    if task is None:
        async def _load() -> ScheduleStorage:
            reg = ScheduleStorage(hass)
            await reg.async_load()
            return reg
        task = hass.data[DATA_REGISTRY] = hass.async_create_task(_load())
    return cast(ScheduleStorage, await task)
