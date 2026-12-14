"""The pure heating history model: observations in, day records and the API answer out."""
from custom_components.smartheatzones.history_log import HistoryLog, ZoneReading, day_start_ms, query

M = 60_000
DAY = "2026-12-14"
T = day_start_ms(DAY) + 3_600_000
ZONES = {"z1": ("climate.living", "Living")}


def reading(heating=False, current=19.0, target=21.0):
    return {"z1": ZoneReading("Living", heating, current, target)}


def run(steps):
    """Feed (time, boiler, zones) observations; return the log and every day it touched."""
    log, days = HistoryLog(), []
    for now, boiler, zones in steps:
        days += [data for _, data in log.observe(now, boiler, zones)]
    return log, days + [log.data]


def boiler_of(days, start=T - 120 * M, end=T + 2000 * M):
    return query(days, {}, start, end)["boiler"]


def test_periods_and_coverage():
    _, days = run([(T, False, {}), (T + M, True, {}), (T + 5 * M, False, {})])
    assert boiler_of(days) == {"coverage": [[T, T + 5 * M]], "periods": [[T + M, T + 5 * M]]}


def test_unknown_boiler_is_not_covered():
    _, days = run([(T, True, {}), (T + M, None, {}), (T + 3 * M, True, {})])
    assert boiler_of(days) == {
        "coverage": [[T, T + M], [T + 3 * M, T + 3 * M]],
        "periods": [[T, T + M], [T + 3 * M, T + 3 * M, True]],
    }


def test_long_silence_is_a_gap():
    _, days = run([(T, True, {}), (T + 30 * M, True, {})])
    assert boiler_of(days) == {
        "coverage": [[T, T], [T + 30 * M, T + 30 * M]],
        "periods": [[T, T], [T + 30 * M, T + 30 * M]],
    }


def test_clock_step_back_records_nothing():
    _, days = run([(T, True, {}), (T + 2 * M, True, {}), (T + M, True, {})])
    assert boiler_of(days) == {"coverage": [[T, T + 2 * M]], "periods": [[T, T + 2 * M]]}


def test_midnight_is_invisible():
    midnight = day_start_ms("2026-12-15")
    _, days = run([(midnight - M, True, reading(True)), (midnight + M, True, reading(True))])
    assert len(days) == 2
    answer = query(days, ZONES, midnight - 10 * M, midnight + 10 * M)
    assert answer["boiler"] == {"coverage": [[midnight - M, midnight + M]], "periods": [[midnight - M, midnight + M]]}
    assert answer["zones"][0]["periods"] == [[midnight - M, midnight + M]]


def test_reload_after_load_is_continued():
    first, _ = run([(T, True, {}), (T + M, True, {})])
    second = HistoryLog()
    second.load(DAY, first.data)
    second.observe(T + 3 * M, True, {})
    second.observe(T + 4 * M, False, {})
    second.observe(T + 5 * M, True, {})
    assert boiler_of([second.data])["periods"] == [
        [T, T + M], [T + 3 * M, T + 4 * M, True], [T + 5 * M, T + 5 * M]
    ]


def test_stored_day_is_merged_after_a_day_change():
    stored, _ = run([(T, True, reading(True)), (T + M, False, reading())])
    log = HistoryLog()
    log.observe(T + 100 * M, True, reading(True))
    log.merge(DAY, stored.data)
    log.observe(T + 101 * M, True, reading(True))
    answer = query([log.data], ZONES, T - M, T + 200 * M)
    assert answer["boiler"]["periods"] == [[T, T + M], [T + 100 * M, T + 101 * M]]
    assert answer["zones"][0]["coverage"] == [[T, T + M], [T + 100 * M, T + 101 * M]]


def test_samples_on_change_and_in_force_at_start():
    _, days = run([
        (T, None, reading()), (T + M, None, reading()), (T + 2 * M, None, reading(current=19.2)),
        (T + 3 * M, None, reading(current=None)),
    ])
    zone = query(days, ZONES, T + M, T + 10 * M)["zones"][0]
    assert zone["samples"] == [[T, 19.0, 21.0], [T + 2 * M, 19.2, 21.0], [T + 3 * M, None, 21.0]]
    assert query(days, ZONES, T + 60 * M, T + 70 * M)["zones"][0]["samples"] == []


def test_query_returns_real_start_and_only_known_zones():
    _, days = run([(T, True, reading(True)), (T + 5 * M, True, reading(True))])
    answer = query(days, {"z2": ("climate.attic", "Attic")}, T + M, T + 10 * M)
    assert answer["boiler"]["periods"] == [[T, T + 5 * M]]
    assert answer["zones"] == [
        {"entity_id": "climate.attic", "name": "Attic", "coverage": [], "periods": [], "samples": []}
    ]


def test_recording_goes_on_after_a_clock_step_back():
    _, days = run([(T + 60 * M, True, {}), (T, True, {}), (T + M, True, {})])
    assert boiler_of(days)["coverage"] == [[T, T + M], [T + 60 * M, T + 60 * M]]
