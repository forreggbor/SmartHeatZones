"""
SmartHeatZones - heating history model (no Home Assistant dependency).

HistoryLog turns observations of the boiler and the zones into one record per UTC day:
coverage (when something was recorded), heating periods and temperature samples. query()
merges day records into the answer of the history API. All times are epoch milliseconds.
"""

from copy import deepcopy
from datetime import datetime, timezone
from typing import NamedTuple, Optional

DAY_MS = 86_400_000
MAX_SILENCE_MS = 600_000  # a longer silence is a gap, never bridged
CONTINUED_GAP_MS = 600_000  # "on" on both sides of a gap this short is the same run


class ZoneReading(NamedTuple):
    """What a zone does at one moment."""

    name: str
    heating: bool
    current: Optional[float]
    target: Optional[float]


def utc_day(ms: int) -> str:
    """The UTC date of a time, as YYYY-MM-DD."""
    return datetime.fromtimestamp(ms / 1000, timezone.utc).strftime("%Y-%m-%d")


def day_start_ms(day: str) -> int:
    """UTC midnight at the start of a day."""
    return int(datetime.strptime(day, "%Y-%m-%d").replace(tzinfo=timezone.utc).timestamp() * 1000)


def _empty_day() -> dict:
    return {"boiler": {"cov": [], "on": []}, "zones": {}}


class _Open:
    """A track that was covered at the last observation."""

    def __init__(self):
        self.on = False
        self.sample: Optional[list] = None  # [current, target] of a zone


class HistoryLog:
    """Records observations into the record of the current UTC day."""

    def __init__(self):
        self.day: Optional[str] = None
        self.data: dict = _empty_day()
        self._open: dict[Optional[str], _Open] = {}  # None is the boiler, else the zone key
        self._last: Optional[int] = None

    def load(self, day: str, data: Optional[dict]) -> None:
        """Adopt the stored record of a day; nothing is open afterwards."""
        self.day = day
        self.data = deepcopy(data) if data else _empty_day()
        self._open = {}
        self._last = None

    def merge(self, day: str, stored: dict) -> None:
        """Add what was already stored for the current day; open intervals stay the last ones."""
        if day != self.day:
            return

        def combine(mine: dict, theirs: dict) -> None:
            for field in ("cov", "on", "t"):
                if field in mine or field in theirs:
                    mine[field] = deepcopy(theirs.get(field, [])) + mine.get(field, [])  # open ones stay last

        combine(self.data["boiler"], stored.get("boiler", {}))
        for key, theirs in stored.get("zones", {}).items():
            mine = self.data["zones"].setdefault(key, {"name": theirs.get("name", key), "cov": [], "on": [], "t": []})
            combine(mine, theirs)

    def observe(self, now: int, boiler: Optional[bool], zones: dict[str, ZoneReading]) -> list[tuple[str, dict]]:
        """
        Record the state at `now`; None as the boiler or a missing zone is "not recorded".

        Returns the finished days (at most one, at a UTC day change).
        """
        finished: list[tuple[str, dict]] = []
        # After a long silence or a clock step back nothing is bridged: recording starts over from here
        if self._last is not None and not 0 <= now - self._last <= MAX_SILENCE_MS:
            self._open = {}

        day = utc_day(now)
        if day != self.day:
            if self.day is not None:
                if self._open:
                    self._extend(day_start_ms(self.day) + DAY_MS)
                finished.append((self.day, self.data))
            self.day = day
            self.data = _empty_day()
            self._carry_over(day_start_ms(day), zones)

        self._extend(now)
        self._apply(now, None, None if boiler is None else (boiler, None, None))
        for key in [key for key in self._open if key is not None and key not in zones]:
            del self._open[key]
        for key, zone in zones.items():
            self._apply(now, key, (zone.heating, [zone.current, zone.target], zone.name))
        self._last = now
        return finished

    def _track(self, key: Optional[str]) -> dict:
        return self.data["boiler"] if key is None else self.data["zones"][key]

    def _extend(self, now: int) -> None:
        """What was open lasts until `now`."""
        for key, state in self._open.items():
            track = self._track(key)
            track["cov"][-1][1] = now
            if state.on:
                track["on"][-1][1] = now

    def _carry_over(self, midnight: int, zones: dict[str, ZoneReading]) -> None:
        """Start the new day with everything that was open at midnight."""
        for key, state in self._open.items():
            if key is None:
                track = self.data["boiler"]
            else:
                name = zones[key].name if key in zones else key
                track = self.data["zones"][key] = {"name": name, "cov": [], "on": [], "t": [[midnight, *state.sample]]}
            track["cov"].append([midnight, midnight])
            if state.on:
                track["on"].append([midnight, midnight])

    def _apply(self, now: int, key: Optional[str], reading: Optional[tuple]) -> None:
        """Take over the new state of one track; None closes it."""
        if reading is None:
            self._open.pop(key, None)
            return
        on, sample, name = reading
        if key is not None:
            track = self.data["zones"].setdefault(key, {"name": name, "cov": [], "on": [], "t": []})
            track["name"] = name
        track = self._track(key)
        state = self._open.get(key)
        opened = state is None
        if opened:
            state = self._open[key] = _Open()
            track["cov"].append([now, now])
        if on and not state.on:
            track["on"].append([now, now])
        state.on = on
        if key is not None and (opened or sample != state.sample):
            track["t"].append([now, *sample])
            state.sample = sample


def _joined(intervals: list) -> list:
    """Sorted intervals with the touching and overlapping ones joined."""
    result: list = []
    for start, end in sorted(intervals):
        if result and start <= result[-1][1]:
            result[-1][1] = max(result[-1][1], end)
        else:
            result.append([start, end])
    return result


def _track_answer(tracks: list[dict], start: int, end: int) -> tuple[list, list]:
    """Coverage and periods of one track that touch [start, end], with their real bounds."""
    coverage = _joined([i for track in tracks for i in track.get("cov", [])])
    periods = _joined([i for track in tracks for i in track.get("on", [])])
    stopped = {interval[1] for interval in coverage}
    marked = []
    previous_end = None
    for first, last in periods:
        continued = previous_end in stopped and 0 < first - previous_end <= CONTINUED_GAP_MS
        previous_end = last
        if last >= start and first <= end:
            marked.append([first, last, True] if continued else [first, last])
    return [i for i in coverage if i[1] >= start and i[0] <= end], marked


def query(days: list[dict], zones: dict[str, tuple[str, str]], start: int, end: int) -> dict:
    """
    The history answer for [start, end] from day records (oldest first).

    zones maps a zone key to its current (entity_id, name); only those zones are returned.
    """
    boiler_cov, boiler_periods = _track_answer([day["boiler"] for day in days], start, end)
    answer = []
    for key, (entity_id, name) in zones.items():
        tracks = [day["zones"][key] for day in days if key in day["zones"]]
        coverage, periods = _track_answer(tracks, start, end)
        samples = sorted((s for track in tracks for s in track["t"]), key=lambda s: s[0])
        inside = [s for s in samples if start < s[0] <= end]
        before = [s for s in samples if s[0] <= start]
        # The value in force at `start` counts only if it was recorded without a gap until then
        if before and any(first <= before[-1][0] and start <= last for first, last in coverage):
            inside.insert(0, before[-1])
        answer.append(
            {"entity_id": entity_id, "name": name, "coverage": coverage, "periods": periods, "samples": inside}
        )
    return {
        "boiler": {"coverage": boiler_cov, "periods": boiler_periods},
        "zones": sorted(answer, key=lambda zone: zone["name"]),
    }
