"""
SmartHeatZones - No-rise guard (no Home Assistant imports)

A zone that heats while its controlling temperature does not rise is controlled by a reading that
cannot see the heating (a backup sensor elsewhere, a frozen value). RiseGuard detects that,
resolve_rise_window() reads the window length from the settings.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta
from typing import Optional

from .const import (
    CONF_RISE_WINDOW,
    CONF_RISE_WINDOW_RADIATOR,
    CONF_RISE_WINDOW_UNDERFLOOR,
    DEFAULT_RISE_WINDOW_RADIATOR,
    DEFAULT_RISE_WINDOW_UNDERFLOOR,
    HEATING_MODE_UNDERFLOOR,
    LOG_PREFIX,
    MAX_RISE_WINDOW,
    RISE_STEP,
    SENSOR_SOURCE_BACKUP,
    SENSOR_SOURCE_NONE,
)

_LOGGER = logging.getLogger(__name__)

_TOLERANCE = 1e-6  # 21.2 - 21.0 is slightly less than 0.2 as a float


def resolve_rise_window(common: dict, zone: dict, heating_mode: str, zone_name: str) -> Optional[timedelta]:
    """
    Window of a zone: zone value, else the common value of its heating mode, else the default.

    None when the guard is switched off (0). A value that is not a number in range is logged and skipped.
    """
    if heating_mode == HEATING_MODE_UNDERFLOOR:
        common_key, default = CONF_RISE_WINDOW_UNDERFLOOR, DEFAULT_RISE_WINDOW_UNDERFLOOR
    else:
        common_key, default = CONF_RISE_WINDOW_RADIATOR, DEFAULT_RISE_WINDOW_RADIATOR

    minutes = float(default)
    for settings, key in ((zone, CONF_RISE_WINDOW), (common, common_key)):
        raw = settings.get(key)
        if raw is None:
            continue
        try:
            value = float(raw)
            if not 0 <= value <= MAX_RISE_WINDOW:
                raise ValueError("out of range")
        except (ValueError, TypeError):
            _LOGGER.warning("%s [%s] Invalid no-rise window %s=%r - ignored", LOG_PREFIX, zone_name, key, raw)
            continue
        minutes = value
        break
    return timedelta(minutes=minutes) if minutes else None


class RiseGuard:
    """Watches one zone: trips when a full window of heating brings no rise of RISE_STEP."""

    def __init__(self, window: Optional[timedelta]) -> None:
        self.window = window
        self.tripped: Optional[tuple[str, float]] = None  # (sensor source, value at the trip)
        self._since: Optional[datetime] = None  # start of the running window
        self._source: Optional[str] = None
        self._lowest = 0.0

    def observe(self, heating: bool, source: str, value: Optional[float], now: datetime) -> bool:
        """Feed the current state; True only at the moment the guard trips."""
        if self.window is None or self.tripped:
            return False
        if not heating or value is None or source == SENSOR_SOURCE_NONE:
            self.restart()
            return False
        if self._since is None or source != self._source or value - self._lowest >= RISE_STEP - _TOLERANCE:
            self._since, self._source, self._lowest = now, source, value
            return False
        self._lowest = min(self._lowest, value)
        if now - self._since < self.window:
            return False
        self.tripped = (source, value)
        return True

    def recovered(self, primary_value: Optional[float]) -> bool:
        """
        Whether a trip is over, given the current value of the zone's own sensor (None = not usable).

        Tripped on the backup: the own sensor is back. Tripped on the own sensor: its value has changed.
        """
        if self.tripped is None or primary_value is None:
            return False
        source, value = self.tripped
        return source == SENSOR_SOURCE_BACKUP or abs(primary_value - value) >= RISE_STEP - _TOLERANCE

    def restart(self) -> None:
        """Drop the running window (heating stopped); a trip stays."""
        self._since = None

    def reset(self) -> None:
        """Forget the window and the trip."""
        self.tripped = None
        self.restart()
