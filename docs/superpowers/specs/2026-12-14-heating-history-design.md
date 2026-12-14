# Own heating history (#35) — design

Status: approved 2026-12-14.

## Intent
The GlowStat heating card shows 14 weeks of boiler history, but reads it from the recorder, which keeps
10 days and can only be changed in `configuration.yaml`. The integration keeps its own log, with the
retention set in its options.

## Non-goals
No backfill from the recorder, no dashboard of its own, no export, no history of relays or presets.

## Approaches
| Way                                    | Trade-off                                             |
|----------------------------------------|-------------------------------------------------------|
| **HA `Store`, one file per day** (picked) | Built into HA; small writes; damage costs one day     |
| Own SQLite database                    | Better queries, but schema, migrations and threading  |
| HA long-term statistics                | Hourly only: no periods, no starts                    |

## What is recorded
- **Boiler:** on periods, from the state of the boiler switch.
- **Per zone:** heating periods (`hvac_action == heating`, so afterheat and limp mode count), and current
  and target temperature on change. A lost sensor is recorded as `null`.
- **Coverage:** when recording really happened, separately for the boiler and every zone. Times when the
  integration was not running, or the boiler switch / zone entity was unknown or unavailable, are not covered.
- Zones are stored by config entry id, so a renamed entity keeps its history.

## Storage
- `.storage/smartheatzones.history_<UTC date>`, one per day, so only today's file is rewritten.
- Saved at most every 5 minutes and when Home Assistant stops. After a crash, coverage and any running
  period end at the last save; nothing is invented.
- Days older than the retention are deleted at start and at midnight.
- A damaged day is kept aside by HA's `Store` and logged; that day reads as not covered. Read and write
  failures are logged and never stop the heating control.

## Setting
Common settings options: **History retention (days)**, default 90, 7 to 365. Hungarian and English.

## Read API
Websocket command `smartheatzones/history` with `start` and `end` (ISO 8601 with offset), for every
signed-in user, at most 32 days per request. Times in the answer are epoch milliseconds.

```json
{
  "schema": 1,
  "retention_days": 90,
  "boiler": {"coverage": [[s, e]], "periods": [[s, e], [s, e, true]]},
  "zones": [{"entity_id": "climate.x", "name": "X", "coverage": [[s, e]],
             "periods": [[s, e]], "samples": [[t, current, target]]}]
}
```

- A period keeps its real start even before `start`; a running one ends at the time of the answer.
- `true` as third element: the period continues an earlier one across a gap (restart), so it is not a new start.
- The first sample is the value in force at `start`.
- Only zones that exist now are returned.
- The overview entity gets `history_schema: 1`, so the card can choose its source without a failing call.

## Review focus
Restart while heating; hard power cut; change of the common settings (all zones reload); boiler switch
unavailable; retention lowered; a damaged day file.
