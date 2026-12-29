"""Thermal model for the learning thermostat.

Estimates how many minutes before a scheduled target time the PID thermostat
should be set so the room reaches the target temperature on time.

Model
-----
    rate(outside) = base_heat_rate × max(0.3, 1 − loss_factor × (REF_OUTSIDE_TEMP − outside))
    lead_minutes  = (target − current) / rate × 60 × PREHEAT_SAFETY_FACTOR

Two parameters are learned per zone:

* ``base_heat_rate`` (°C/hr) — the heat-up rate at the reference outside
  temperature.  Updated after every accepted heat-up event by an exponential
  moving average of the observed rate normalised to reference conditions.
  The weight of a new event is ``max(THERMAL_EMA_ALPHA, 1 / (n + 1))`` so the
  model converges quickly while the history is short.
* ``loss_factor`` (1/°C) — how much a colder outside reduces the rate.  Only a
  spread of outside temperatures can identify it, so it is re-fitted by a
  recency-weighted least-squares regression over the recent history whenever
  that history spans enough outside temperatures, and left unchanged
  otherwise.

The 0.3 floor keeps predictions finite on very cold days before the loss
factor has been learned.  The safety factor replaces the former "shortfall
correction": a fit is unbiased, so without a margin roughly half of all
arrivals would be late.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING

import homeassistant.util.dt as dt_util

from .const import (
    DEFAULT_MAX_LEAD_MINUTES,
    DEFAULT_MIN_LEAD_MINUTES,
    FALLBACK_PRESETS,
    PRESET_NONE,
    PREHEAT_SAFETY_FACTOR,
    REF_OUTSIDE_TEMP,
    THERMAL_EMA_ALPHA,
)

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant
    from .store import ScheduleStorage, ZoneThermalParams

_LOGGER = logging.getLogger(__name__)

# Learning guards
MIN_LEARN_DELTA = 0.5          # °C: smaller rises are dominated by 0.1 °C sensor quantisation
MIN_LEARN_MINUTES = 5.0        # min: shorter events carry no useful rate information
MIN_OBSERVED_RATE = 0.02       # °C/hr: below this it is not a real heat-up
MAX_OBSERVED_RATE = 10.0       # °C/hr: above this it is a glitch / external heat source
BASE_RATE_MIN = 0.05
BASE_RATE_MAX = 5.0
LOSS_FACTOR_MIN = 0.005
LOSS_FACTOR_MAX = 0.1
RATE_ADJUSTMENT_FLOOR = 0.3

# Loss-factor fit
FIT_WINDOW = 20                # most recent events considered
FIT_MIN_EVENTS = 5             # events (with outside temp) needed before fitting
FIT_MIN_OUTSIDE_SPREAD = 2.0   # °C weighted std-dev of outside temp needed to identify the slope
FIT_WEIGHT_DECAY = 0.9         # per-event age weight: the 20th most recent event weighs 0.12


@dataclass(frozen=True)
class LearningResult:
    """Outcome returned to callers so logging never claims a rejected sample."""

    accepted: bool
    reason: str
    observed_rate: float | None = None


class ThermalModel:
    """Estimates and learns per-zone heat-up lead times."""

    def __init__(self, hass: "HomeAssistant", store: "ScheduleStorage") -> None:
        self.hass = hass
        self.store = store
        # Cache of observed preset→temperature mappings per zone, built up as
        # presets are activated and the resulting target temperature is read back
        # from the climate entity.  Keyed by (zone_id, preset_name).
        self._preset_temp_cache: dict[tuple[str, str], float] = {}

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def estimate_lead_minutes(
        self,
        zone_id: str,
        current_temp: float,
        target_temp: float,
        outside_temp: float | None = None,
        max_minutes: int | None = DEFAULT_MAX_LEAD_MINUTES,
    ) -> int:
        """Return how many minutes before scheduled time to start heating.

        Returns 0 if the room is already at or above target.  Normal
        scheduling uses DEFAULT_MAX_LEAD_MINUTES; ``max_minutes=None`` leaves
        the estimate uncapped for a Holiday mode return, where the return
        datetime itself bounds how early heat starts.
        """
        if current_temp >= target_temp:
            return 0

        zone = self.store.async_get_zone(zone_id)
        if zone is None:
            return DEFAULT_MIN_LEAD_MINUTES

        params = zone.thermal
        effective_outside = outside_temp if outside_temp is not None else REF_OUTSIDE_TEMP
        adjusted_rate = adjusted_heat_rate(params, effective_outside)
        delta = target_temp - current_temp
        lead = (delta / adjusted_rate) * 60.0 * PREHEAT_SAFETY_FACTOR

        lead = max(DEFAULT_MIN_LEAD_MINUTES, lead)
        if max_minutes is not None:
            lead = min(max_minutes, lead)
        result = int(round(lead))
        _LOGGER.debug(
            "Zone %s: lead estimate = %d min (Δ%.1f°C, rate=%.3f°C/hr, outside=%.1f°C)",
            zone_id, result, delta, adjusted_rate, effective_outside,
        )
        return result

    def get_outside_temp(self, zone_id: str) -> float | None:
        """Read current outside temperature from the configured sensor entity."""
        zone = self.store.async_get_zone(zone_id)
        if zone is None or not zone.outside_temp_entity:
            return None
        state = self.hass.states.get(zone.outside_temp_entity)
        if state is None:
            return None
        try:
            return float(state.state)
        except (ValueError, TypeError):
            return None

    def get_current_temp(self, zone_id: str) -> float | None:
        """Read current room temperature from the climate entity."""
        zone = self.store.async_get_zone(zone_id)
        if zone is None:
            return None
        state = self.hass.states.get(zone.climate_entity)
        if state is None:
            return None
        current = state.attributes.get("current_temperature")
        try:
            return float(current) if current is not None else None
        except (ValueError, TypeError):
            return None

    def record_heat_event(
        self,
        zone_id: str,
        start_temp: float,
        target_temp: float,
        outside_temp: float | None,
        minutes_to_reach: float,
        completed: bool = True,
    ) -> LearningResult:
        """Record an observed heat-up and update the model parameters."""
        from .store import HeatUpEvent

        zone = self.store.async_get_zone(zone_id)
        if zone is None:
            return LearningResult(False, f"zone {zone_id!r} was not found")

        # Validate BEFORE persisting, so junk events never enter the history
        # (they would otherwise also inflate n_events and shrink alpha).
        observed_rate, rejection_reason = self._validate_event(
            start_temp, target_temp, minutes_to_reach
        )
        if observed_rate is None:
            _LOGGER.info(
                "Zone %s: heat event rejected: %s "
                "(start=%s, reached=%s, %s min, completed=%s)",
                zone_id, rejection_reason, start_temp, target_temp,
                minutes_to_reach, completed,
            )
            return LearningResult(False, rejection_reason)

        event = HeatUpEvent(
            timestamp=dt_util.utcnow().isoformat(),
            start_temp=start_temp,
            target_temp=target_temp,
            outside_temp=outside_temp,
            minutes_to_reach=minutes_to_reach,
            completed=completed,
        )
        self.store.async_append_heat_event(zone_id, event)

        zone = self.store.async_get_zone(zone_id)
        if zone is None:
            return LearningResult(False, "zone disappeared while saving the event")
        params = zone.thermal
        n_events = len(params.history)

        # 1. Slope: re-fit only when the recent history can identify it.
        fitted_loss = self._fit_loss_factor(params.history)
        new_loss = params.loss_factor if fitted_loss is None else fitted_loss

        # 2. Level: EMA of the observation normalised to reference conditions
        #    with the (possibly updated) slope.  Early observations weigh more
        #    so the model converges in days rather than weeks.
        alpha = max(THERMAL_EMA_ALPHA, 1.0 / (n_events + 1))
        effective_outside = outside_temp if outside_temp is not None else REF_OUTSIDE_TEMP
        normalised_rate = observed_rate / _rate_adjustment(new_loss, effective_outside)
        new_rate = alpha * normalised_rate + (1.0 - alpha) * params.base_heat_rate
        new_rate = min(BASE_RATE_MAX, max(BASE_RATE_MIN, new_rate))

        self.store.async_update_thermal_params(
            zone_id,
            replace(params, base_heat_rate=new_rate, loss_factor=new_loss),
        )
        _LOGGER.info(
            "Zone %s thermal model updated: rate %.3f→%.3f C/hr, loss %.4f→%.4f%s "
            "(observed %.3f C/hr, alpha=%.2f, %d events)",
            zone_id, params.base_heat_rate, new_rate, params.loss_factor, new_loss,
            "" if fitted_loss is None else " (re-fitted)",
            observed_rate, alpha, n_events,
        )
        return LearningResult(True, "accepted", observed_rate)

    @classmethod
    def _validate_event(
        cls,
        start_temp: float | None,
        reached_temp: float | None,
        minutes_to_reach: float | None,
    ) -> tuple[float | None, str]:
        """Validate a learning sample and return (rate, reason)."""
        try:
            delta = float(reached_temp) - float(start_temp)
            minutes = float(minutes_to_reach)
        except (TypeError, ValueError):
            return None, "temperatures and elapsed minutes must be numeric"
        if delta < MIN_LEARN_DELTA:
            return None, (
                f"temperature rise {delta:.3f}°C is below the "
                f"{MIN_LEARN_DELTA:.1f}°C minimum"
            )
        if minutes < MIN_LEARN_MINUTES:
            return None, (
                f"elapsed time {minutes:.2f} min is below the "
                f"{MIN_LEARN_MINUTES:.1f} min minimum"
            )
        rate = delta / minutes * 60.0
        if not MIN_OBSERVED_RATE <= rate <= MAX_OBSERVED_RATE:
            return None, (
                f"observed rate {rate:.3f}°C/hr is outside "
                f"{MIN_OBSERVED_RATE:.2f}–{MAX_OBSERVED_RATE:.1f}°C/hr"
            )
        return rate, "accepted"

    @classmethod
    def _fit_loss_factor(cls, history) -> float | None:
        """Recency-weighted least squares of  rate = b − k·x,  x = REF − outside.

        Returns ``k / b`` (the loss factor), or None when there are too few
        events or too little spread in outside temperature for the slope to
        be identifiable.
        """
        samples: list[tuple[float, float]] = []
        for event in list(history)[-FIT_WINDOW:]:
            if event.outside_temp is None:
                continue
            rate, _ = cls._validate_event(
                event.start_temp, event.target_temp, event.minutes_to_reach
            )
            if rate is None:
                continue
            samples.append((REF_OUTSIDE_TEMP - float(event.outside_temp), rate))

        n = len(samples)
        if n < FIT_MIN_EVENTS:
            return None
        weights = [FIT_WEIGHT_DECAY ** (n - 1 - i) for i in range(n)]
        total = sum(weights)
        x_mean = sum(w * x for w, (x, _) in zip(weights, samples)) / total
        y_mean = sum(w * y for w, (_, y) in zip(weights, samples)) / total
        sxx = sum(w * (x - x_mean) ** 2 for w, (x, _) in zip(weights, samples))
        if (sxx / total) ** 0.5 < FIT_MIN_OUTSIDE_SPREAD:
            return None
        sxy = sum(w * (x - x_mean) * (y - y_mean) for w, (x, y) in zip(weights, samples))
        k = -sxy / sxx
        b = y_mean + k * x_mean
        if b <= 0:
            return None
        return min(LOSS_FACTOR_MAX, max(LOSS_FACTOR_MIN, k / b))

    # ------------------------------------------------------------------
    # Preset temperature resolution
    # ------------------------------------------------------------------

    def preset_modes(self, zone_id: str) -> list[str]:
        """Return the presets the zone's climate entity supports."""
        zone = self.store.async_get_zone(zone_id)
        state = self.hass.states.get(zone.climate_entity) if zone else None
        modes = state.attributes.get("preset_modes") if state else None
        if not modes:
            return list(FALLBACK_PRESETS)
        return [mode for mode in modes if mode != PRESET_NONE]

    def validate_preset(self, zone_id: str, preset: str | None) -> None:
        """Raise ValueError if the climate entity would refuse ``preset``."""
        modes = self.preset_modes(zone_id)
        if preset is not None and preset not in modes:
            raise ValueError(
                f"Preset {preset!r} is not supported by the thermostat of zone "
                f"{zone_id!r} (available: {', '.join(modes) or 'none'})"
            )

    def update_preset_cache(self, zone_id: str) -> None:
        """Refresh the runtime cache from stored preset_temperatures and the
        live climate entity state."""
        zone = self.store.async_get_zone(zone_id)
        if zone is None:
            return

        # 1. Persisted preset→temp mappings (learned from previous runs)
        temps = dict(zone.thermal.preset_temperatures)

        state = self.hass.states.get(zone.climate_entity)
        if state is not None:
            attrs = state.attributes

            # 2. The active preset's target temperature
            preset = attrs.get("preset_mode")
            target = attrs.get("temperature")
            if preset and preset != PRESET_NONE and target is not None:
                temps[preset] = target

            # 3. {preset}_temp attributes, where the entity has them.  They win
            #    over the active target, which may have been adjusted by hand.
            for name in self.preset_modes(zone_id):
                value = attrs.get(f"{name}_temp", attrs.get(f"{name}_temperature"))
                if value is not None:
                    temps[name] = value

        for name, value in temps.items():
            try:
                self._preset_temp_cache[(zone_id, name)] = float(value)
            except (ValueError, TypeError):
                pass

    def learn_preset_temp(self, zone_id: str) -> None:
        """Read the climate entity's current preset/temperature and persist
        the mapping so it survives restarts."""
        zone = self.store.async_get_zone(zone_id)
        if zone is None:
            return
        state = self.hass.states.get(zone.climate_entity)
        if state is None:
            return
        preset = state.attributes.get("preset_mode")
        target = state.attributes.get("temperature")
        if not preset or preset == "none" or target is None:
            return
        try:
            temp = float(target)
        except (ValueError, TypeError):
            return

        self._preset_temp_cache[(zone_id, preset)] = temp

        if zone.thermal.preset_temperatures.get(preset) != temp:
            self.store.async_set_preset_temperature(zone_id, preset, temp)
            _LOGGER.info(
                "Zone %s: learned preset '%s' = %.1f°C (persisted)",
                zone_id, preset, temp,
            )

    def resolve_preset_temp(self, zone_id: str, preset: str) -> float | None:
        """Return the target temperature for a preset, or None if unknown."""
        return self._preset_temp_cache.get((zone_id, preset))

    def set_preset_temperature(
        self, zone_id: str, preset: str, temperature: float
    ) -> None:
        """Persist and immediately activate a user-supplied preset mapping."""
        self.store.async_set_preset_temperature(zone_id, preset, temperature)
        self._preset_temp_cache[(zone_id, preset)] = float(temperature)

    def remove_preset_temperature(self, zone_id: str, preset: str) -> bool:
        """Remove a persisted mapping and its runtime cache entry."""
        removed = self.store.async_remove_preset_temperature(zone_id, preset)
        self._preset_temp_cache.pop((zone_id, preset), None)
        return removed

    def get_preset_cache(self, zone_id: str) -> dict[str, float]:
        """Return all known preset→temp mappings for a zone."""
        return {k[1]: v for k, v in self._preset_temp_cache.items() if k[0] == zone_id}


# ----------------------------------------------------------------------
# Model functions (module level so sensors need not reach into the class)
# ----------------------------------------------------------------------

def _rate_adjustment(loss_factor: float, outside_temp: float) -> float:
    return max(RATE_ADJUSTMENT_FLOOR, 1.0 - loss_factor * (REF_OUTSIDE_TEMP - outside_temp))


def adjusted_heat_rate(params: "ZoneThermalParams", outside_temp: float | None) -> float:
    """Heat-up rate (°C/hr) adjusted for the given outside temperature."""
    outside = outside_temp if outside_temp is not None else REF_OUTSIDE_TEMP
    return params.base_heat_rate * _rate_adjustment(params.loss_factor, outside)
