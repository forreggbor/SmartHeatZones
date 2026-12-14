# No-rise guard — design (#34)

## Intent

A zone must not heat without limit when the temperature it is controlled by cannot see the heating.
Seen on 2026-12-14: the primary sensor went silent, the zone ran on a backup sensor on another floor,
the boiler ran for 5 h 50 min and the room reached 27.7 °C (overheat limit 25 °C).

Non-goals: finding out why a sensor went to sleep, learning room heating rates, watching limp mode.

## Approaches

| Approach                                | Trade-off                                                     |
|-----------------------------------------|---------------------------------------------------------------|
| A. No-rise guard (**chosen**)           | Catches any blind sensor; needs a sensible time window        |
| B. No backup sensor, straight to limp   | No code; always heats blind after a sensor loss               |
| C. Cap on continuous heating time       | Simple; reacts late and can cut legitimate heating            |

## Behaviour

- **Watched:** a zone that is heating on a reading, from the primary or the backup sensor.
- **Trip:** the reading has not risen at least 0.2 °C above the lowest value seen since the window
  started, for the whole window. Every rise of 0.2 °C starts a new window.
- **Window restarts** when heating stops or the sensor source changes.
- **Window length:** radiator 90 min, underfloor 150 min by default. Both are settings, following the
  limp mode pattern: common values per heating mode, optional override per zone (empty inherits).
  0 switches the guard off.
- **On trip:** the zone runs the existing limp mode (its on/period profile and outdoor cut-off),
  sends one persistent notification and the existing fail-safe event, and shows
  `sensor_fault: no_temperature_rise`.
- **A primary that goes silent after a trip:** the zone stays in limp mode and does not use the backup.
- **Release, tripped on the backup:** the primary sensor reports again.
- **Release, tripped on the primary:** its value differs by at least 0.2 °C from the value at the trip.
- **Manual release:** switching the zone off and on again.

## Measured basis

Live recorder, 2026-12-04 to 2026-12-14 (the recorder keeps 10 days), longest stretch without a
0.2 °C rise per heating session, the incident excluded:

| Zone                  | Sessions | Median | 90th percentile | Maximum |
|-----------------------|----------|--------|-----------------|---------|
| Upstairs (radiator)   | 31       | 12 min | 20 min          | 80 min  |
| Ground (underfloor)   | 21       | 43 min | 58 min          | 80 min  |

The upstairs maximum is a single session (2026-12-10 08:30); the next longest was 22 min.
Colder weather than in this period can make both zones slower.

## Limits

- The state is kept in memory. After a restart or reload the zone can heat for one more window.
- If the backup sensor's own room is warming for another reason (for example that floor is heating
  at the same time), the backup rises and the guard does not trip.
- On the primary sensor a slow room on a very cold day can trip falsely. The zone then heats less
  until the reading changes, and the user is notified.

## Left to the builder

Code structure, names, translation texts (hu, en), reason codes of the overview, tests.
