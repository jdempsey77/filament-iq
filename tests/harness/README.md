# Consumption harness (IN-1494, IN-1804)

Proves what Filament IQ charges Spoolman for a whole print, end to end, so every consumption fix is shown
by a scenario and can't regress, and proves what it must NOT write (IN-1804). Run it with the rest of the suite:

```bash
python3 -m pytest tests/test_consumption_harness.py -v
```

## What runs, what is fake

The REAL apps run: `filament_iq.ams_print_usage_sync` (from `initialize()` on, every listener, the 3MF cache
read, the decision engine, the Spoolman writes, the deferred RFID reconcile) and `filament_iq.runout_tracker`, and,
in a scenario with `"reconcile": true`, `filament_iq.ams_rfid_reconcile` (slot binding, location moves, lot_nr) in
the same fake HA, Spoolman and clock. Only the edges are fake (`fiq_harness.py`):

| Fake | What it does |
|---|---|
| Home Assistant | States and attributes; `listen_state` callbacks fire in registration order (usage sync, the runout tracker, then reconcile); `run_in` / `run_every` timers on a controlled clock; `input_text` / `input_boolean` service calls land back in the state map; notifications are recorded. Template sensors from `ha-config/packages/filament_iq.yaml` are computed on read: `p1s_tray_N_fuel_gauge_remaining` (slots 1-6 only, as in the package) and `ams_slot_N_remaining_g`, plus `sensor.spoolman_spool_N`. |
| Spoolman | `urllib.request.urlopen` is patched. `GET /spool` (query ignored: every spool), `GET /spool/N`, `PUT /spool/N/use`, `PATCH /spool/N` (any field: remaining_weight, used_weight, location, lot_nr, archived, extra, ...), `PATCH /filament/N` (reconcile's colour sync). `remaining = initial - used`, no clamp at 0 (like Spoolman). Every write is recorded with the print it happened in, the app that made it, and, for a PATCH, each field's value before. |
| Clock | `time` and `datetime` inside the usage-sync and reconcile modules, AppDaemon's `self.datetime()`, and `time.time()` itself for the run (reconcile also imports `time` inside two functions). No sleeps; a 3-hour print runs in milliseconds. |
| 3MF | Written as `<cache>/1-<task>.slice_info.config` (mtime = the fake clock) and read by the app's own ha-bambulab cache path (`_try_cache_3mf` → `parse_slice_info_file`). |

Slots: 1-4 AMS 2 Pro, 5-7 AMS HT, 8 external, as in the live `apps.yaml`. App config mirrors the live one:
lifecycle phases 1-3 on, `min_consumption_g` 2, `max_consumption_g` 1000, reconcile on, no auto-archive (a
spool that runs out is set to location `Empty`, which is what "marked for archive" means today).

Reconcile (IN-1804) is **opt-in** per scenario (`"reconcile": true`). Its config mirrors the live block
(`apps.yaml.example` plus the live values): startup delay 60 s, debounce 3 s, safety poll 600 s,
`strict_mode_reregister` false, non-RFID support on, evidence log and last-mapping file inside `tmp_path`. A
spool a scenario loads is already bound, as reconcile leaves it: Spoolman location = the slot's canonical location
(`AMS1_Slot1` ... `AMS130_Slot1`, `External`), non-RFID lot_nr in reconcile's own lower-case `type|filament_id|hex`,
the slot's `expected_spool_id` / `status` / `tray_signature` helpers set. The clock runs 90 s before the timeline (20 s
without reconcile) so its startup pass runs first; on that bound state it writes nothing to Spoolman.

Why opt-in: run with reconcile, 17 of the 18 older scenarios give identical results and reconcile writes nothing to
Spoolman in any of them, but 06b (the ran-out tray keeps its tag) gets two more alerts ("RFID NEEDS_ACTION Slot 1",
"Slot 1 blocked": the tag on the empty tray belongs to a spool now in Empty). Opt-in keeps every older scenario
unchanged. New scenarios should set it.

Not driven: `ams_rfid_guard`, `spoolman_dropdown_sync`, `filament_weight_tracker`. Without `"reconcile": true` a
scenario binds its spools directly (`input_text.ams_slot_N_spool_id`) and nothing re-binds them.

## Scenario format (`scenarios/<id>.json`)

Plain JSON (no YAML dependency in CI). The `//` comments below are for explanation only.

```jsonc
{
 "id": "01_rfid_single_colour",           // = file name
 "title": "...", "notes": "what happens and why the expected numbers are right",
 "reconcile": true,                         // optional (default false): also run ams_rfid_reconcile
 "slots": [                                 // spools loaded before the first print
  {"slot": 1, "spool_id": 10, "rfid": true, "remain": 85,          // RFID: remain % (tray_weight 1000 default)
   "material": "PLA", "color": "FF0000", "filament_id": "GFA00", "filament_db_id": 101},
  {"slot": 3, "spool_id": 20, "rfid": false, "spoolman_remaining_g": 700, "material": "PLA", "color": "1A1A1A"},
  {"slot": 2, "spool_id": 99, "rfid": true, "remain": 42, "spoolman_remaining_g": 0}   // RFID with a Spoolman
                                                                                        // value that disagrees
 ],
 "timeline": [                              // t = seconds from the start; events run in t order
  {"t": 0, "event": "print_start", "task": "fake_task", "label": "57", "active_slot": 1,
   "threemf": [{"used_g": 41.0, "used_m": 13.7, "color": "FF0000", "material": "PLA", "filament_id": "GFA00"}]},
  {"t": 1200, "event": "rfid", "slot": 1, "remain": 83},
  {"t": 3600, "event": "end", "status": "finish"}
 ],
 "expect": {
  "charged": {"10": 40.0},                  // grams written via /use per spool, whole scenario ({} = nothing)
  "per_print": {"57": {"98": 111.4}},       // optional: grams per print label
  "remaining_g": {"10": 810.0},             // Spoolman remaining after everything (reconcile included)
  "emptied": [10], "not_emptied": [11],     // emptied = ~0 g and location Empty
  "methods": {"10": "rfid_delta"},          // a USAGE_PATCHED method the spool must have
  "alerts": ["spool depleted"],             // every alert sent must match one of these; each must be sent
  "alerts_allowed": ["disagree"],           // may be sent, not required (an alert matching neither list fails)
  "location": {"99": "AMS1_Slot1"},         // Spoolman location after everything
  "no_write": {"99": ["use", "remaining", "location", "archived"]},   // "should NOT write" (below)
  "owed": {"99": 11.07},                    // grams held on the spool's Disagree record (disagree.json, IN-1805)
  "disagree": [99],                         // exactly these spools have an open Disagree record
  "tolerance_g": 1.0
 },
 "xfail": {"reason": "what today's code gets wrong", "in": "IN-1493"}   // optional: strict xfail
}
```

Events: `print_start` (task name, gcode file, print weight, status prepare → running, active tray; optional
`slots` to load spools between prints), `active_slot`, `rfid` (tray remain %), `progress` (%), `runout`
(`slot`, optional `to`: the tray reads S3 below, Empty with `exists: false`, blank tag/uuid and colour
`#00000000`; `keep_tag` / `keep_filament_info` keep them; the active tray reads none, then `to`),
`offline` / `online` (print status and active tray unavailable, then back), `pause` / `resume`, `end`
(`status`: finish, failed, cancelled, ...), `idle`. IN-1804 adds:
- `remove` (`slot`): the spool is pulled out. The tray reads S3 (Empty, `exists: false`, blank tag/uuid, type and
  name `Empty`, int numbers); the active tray is not touched (unlike `runout`).
- `tray` (`slot`, `attributes`, optional `state`, `replace`): set any tray attributes directly (tag_uid, tray_uuid,
  empty, ...); `"replace": true` drops every other attribute (an `unavailable` sensor has none).
- `untyped` (`slot`, 1-7): a spool is in and no filament is set (a non-RFID spool never set, or a Bambu spool before
  its tag is read). The tray reads exactly what the live P1S reported on 12-31 (`UNTYPED_TRAY`, S1 below): state
  `Empty`, type and name `Empty`, `empty: true`, `exists: true`, `filament_id` / `tag_uid` / `tray_uuid` blank (not
  zeros), colour `#00000000`, remain -1. That is also an empty slot 20-60 s after it emptied: no attribute tells them
  apart. A seeded empty tray reads S3 (`exists: false`); a scenario may set `"empty_exists": true` for S1. All-zero tag ids are a non-RFID tray with a filament set, which print-ops tolerates;
  faking the untyped tray with them hid the 12-31 bind bug.
- `restart` (optional `down_s`, default 30): AppDaemon restarts. Every app loses its listeners, timers and memory;
  `down_s` seconds pass with no app running; then each app is built again and `initialize()` runs, rehydrating from
  `data_dir` and HA's helpers. HA's states and Spoolman are untouched.

After the last event the clock runs `settle_s` (300) more seconds so the 60 s RFID reconcile fires.

### The print-path world (IN-1871)

IN-1871 grows the harness into the whole print path, so a print bug Jerry hits becomes a scenario first. Slice 1
(filament-iq only) adds:

- **Events reach the apps.** `listen_event` / `fire_event` go through one fake bus (`FakeHA.fire_event`, every
  event recorded in `ha.events`), so the bind/unbind requests, `FILAMENT_IQ_SLOT_ASSIGNED` and `homeassistant_started`
  run the real handlers. What an app publishes with `set_state` is recorded too (`ha.published`).
- **A fake printer** (`FakePrinter`). A non-RFID tray has no tag, so the printer shows the filament last SET on it
  and keeps showing it through a swap (IN-1848): `printer.last_set` per slot. `bambu_lab.set_filament` lands on the
  tray `printer_set_delay_s` (3) seconds later, as the printer's report does, so reconcile's read-back runs for real.
  It lands on a tray that holds a spool: `exists: true` (an untyped tray included), or without `exists`, not empty.
  Never on `exists: false`. Landed, the tray reads like the real one after a SET (S12 -> S13), over an RFID tray too:
  name `Generic <type>` for a `GF..99` preset (else the type), the preset in `filament_id`, `tag_uid` 16 zeros and
  `tray_uuid` 32 zeros, `empty: false`, attr `state` 3, `tray_weight` `"0"`, remain -3, then -1 9 s later.
- **AppDaemon's lost state cache.** `ha_restart` with `cache_lost: true` is the live 12-19 14:06 case: the apps see no
  entity (get_state None, entity_exists False, no state_changed callback) while HA's services still work. An AppDaemon
  `restart` loads the cache again.
- **Spools on the shelf**: top-level `spools` (in Spoolman, not loaded: `spool_id`, `material`, `color`,
  `spoolman_remaining_g`, `location`, `lot_nr`). A `slots` entry may set `lot_nr` (`""` = never enrolled). With
  reconcile on, the last print ended an hour before the timeline, so a bind isn't held by the 5 min settle.

New events:
- `load` (`slot`, optional `shows`): a non-RFID spool goes in. The tray reads loaded with the printer's `last_set`
  filament for the slot, or the attributes in `shows`.
- `bind` (`slot`, `spool_id`, optional `expected_spool_id`, `sync_color_hex`, `request_id`) / `unbind` (`slot`): what
  print-ops' slot bind fires (`FILAMENT_IQ_BIND_REQUEST` / `_UNBIND_REQUEST`). `expected_spool_id` defaults to the
  slot's helper, as the page shows it.
- `ha_restart` (optional `down_s` 60, `cache_lost`, `set`: `{entity: value}` HA comes back with, e.g. the reconciler
  status's `initial: initializing`): every app is stopped, then restarted after `down_s`, then `homeassistant_started`.

New expectations:
- `helpers`: `{"4": {"spool_id": "130", "status": "..."}}`, the slot's `input_text.ams_slot_N_*` values after.
- `tray`: `{"4": {"color": "#D02020FF"}}`, tray attributes after (case ignored).
- `bind_results`: every bind/unbind answer on `sensor.filament_iq_slot_bind_result`, in order, each a subset match
  (`{"action": "bind", "outcome": "ok"}`); the count must match too.
- `logs_present` / `logs_absent`: regexes over every app log line (DEBUG included).
- `reconciler_status_not`: words `input_text.filament_iq_reconciler_status` must not contain after.

### print-ops in the world (IN-1871 slice 2)

A scenario with `"print_ops": true` also runs the REAL print-ops code (its `ui/` modules) in the same world
(`printops_world.py`). Point `HARNESS_PRINT_OPS` at a print-ops checkout (or an exported tree with `ui/`), and use an
interpreter with print-ops' runtime deps (`requests`, `fastapi`; `vtk` isn't needed). Without them the scenario is
skipped, so filament-iq's own CI is unchanged until slice 3.

- HTTP: `requests.sessions.Session.request` is patched. print-ops' calls land on the fake HA's REST face
  (`/api/states`, `/api/states/<id>`, `/api/events/<e>`, `/api/services/<d>/<s>`, bearer token checked) or on the
  FakeSpoolman. An address outside the harness fails the test.
- Time: print-ops' sleeps advance the harness clock, so Filament IQ's timers run while print-ops waits for its answer,
  as they do live. Its monotonic clocks and "now" read the harness clock.
- Config: the env it reads (HA URL and token, entity prefix, data dir, a 0600 bot key file built at runtime, the bind
  kill switches) is set by the world.
- Event `bot_bind` (`slot`, `spool_id`): ops-bot's `POST /api/bot/slots/N/bind`, through `bot_bind.handle`.
  Expectation `bot_replies`: `[{"state": "refused", "why_has": "GFA00"}]` (each key must equal; `why_has` is a
  substring of `why`, case ignored).
- Event `bot_unbind` (`slot`, `expected_spool_id`): ops-bot's `POST /api/bot/slots/N/unbind` (IN-1869), through
  `bot_bind.handle_unbind` with the same headers as `bot_bind`. Its reply joins `bot_replies` in order. A print-ops
  without it answers `state: "missing"`, so the scenario fails on its checks.
- Event `printer_error` (`lines`, `on`, default true): the printer's `binary_sensor.<prefix>_print_error`, with
  ha-bambulab's numbered attributes (`1-Error`, ...). `"on": false` clears it.
- Event `print_card`: reads the Printer tab's print card the way `GET /api/printer` builds it
  (`printer.fetch_states()` + `printer.build_printer`, now = the harness clock). Expectation `print_cards`, one per
  read, in order: `{"kind": "info", "headline": "...", "lines_have": "...", "not_headline": "..."}` (each other key
  must equal; `lines_have` is a substring of the lines, `not_headline` must not be in the headline, case ignored) or
  `{"problem": null}` for no problem shown.
- A shelf spool may carry `external_id` (Spoolman's filament external_id; live it's the Bambu id, e.g. GFA00).
- Trays carry the attributes HA's Bambu sensor really has (`filament_id`, `exists`, ...). No invented ones: 21b exists
  because print-ops read `tray_info_idx`, which the real sensor doesn't have (fixed in print-ops#369). The forms are
  in "Tray states" below.

### The full chain in CI: `HARNESS_REQUIRE` (IN-1871 slice 3)

Without `HARNESS_PRINT_OPS` / `HARNESS_OPS_BOT`, a scenario that talks to print-ops or ops-bot is skipped. That is
right for filament-iq's own CI, but a full-chain job would then go green having proved nothing. So that job sets
`HARNESS_REQUIRE=print_ops,ops_bot`: if a named repo can't load (path unset, no `ui/` or `opsbot/`, or print-ops' deps
missing), `test_required_repos_are_present` fails the run. An unknown name fails too, so a typo can't require
nothing.

```bash
HARNESS_REQUIRE=print_ops,ops_bot HARNESS_PRINT_OPS=<print-ops tree> HARNESS_OPS_BOT=<ops-bot tree> \
    python -m pytest tests/test_consumption_harness.py
```

### Proving a scenario against real commits (`prove.sh`)

```bash
tests/harness/prove.sh 19_nonrfid_swap_leftover_tray 23b8818 a0f0958
```

It runs today's harness and scenario against the `apps/` of each ref (`git archive` into a new directory under
`$TMPDIR`; `FIQ_HARNESS_APPS` points the harness at it), with `--runxfail`. Exit 0 only when the pre-fix ref FAILS
and the fix ref PASSES; the pre-fix mismatches are printed, so the output shows what the bug looked like. Set
`PYTHON` for the interpreter, `PROVE_VERBOSE=1` for the fix run's mismatches too. Old app code must still take the
harness's app args: a ref from before an arg existed can give ERROR.

A fix in print-ops (a `print_ops` scenario): set `PROVE_PRINT_OPS` to a print-ops checkout, and both refs are
print-ops refs. Each ref's `ui/` is exported and given to the harness as `HARNESS_PRINT_OPS`; filament-iq's `apps/` are
this checkout's for both runs. `PYTHON` must have print-ops' deps (requests, fastapi).

```bash
PROVE_PRINT_OPS=~/code/platform/print-ops PYTHON=<venv>/bin/python \
    tests/harness/prove.sh 22_bot_bind_empty_tray_reply 202b122 11b0a18
```

**Rule (IN-1871): every print bug Jerry hits becomes a scenario first. A fix PR carries `prove.sh` output: FAIL at
the commit before it, PASS with it.** A bug not fixed yet keeps its scenario as a strict `xfail` with its IN id.

## "Should NOT write" (`expect.no_write`, IN-1804)

`no_write` maps a spool to the writes it must never receive, across the whole scenario (startup and settle
included):

| Kind | Fails on |
|---|---|
| `use` | a `PUT /use` of any non-zero grams |
| `remaining` | a `PATCH` that changes `remaining_weight` or `used_weight` (a zeroing, a reset from the gauge) |
| `location` | a `PATCH` that changes `location` (re-writing the same value is not a change) |
| `archived` | a `PATCH` that archives it |
| `lot_nr` | a `PATCH` that changes `lot_nr` |
| `any` | any of these, or any other changing `PATCH` |

A failure names the write, its time, print and app, e.g. `spool 99: forbidden write at t=204 (print 140, app
ams_print_usage_sync): PATCH remaining_weight: 340.0 -> 420.0`. `location` checks the final value; `not_emptied`
fails on location Empty or archived.

**Rule (IN-1804): a Filament IQ PR that touches a destructive write needs a harness scenario with a noisy or
placeholder input and a "should NOT write" assertion.** A destructive write is a zeroing, a large remaining change, a
move to Empty, or an archive. The noisy or placeholder input is what could trigger it wrongly: a gauge jump on the
same tag, an empty tray's zero tag/uuid, a wrong 0 in Spoolman, a restart. Scenarios 14-18 are the IN-1800 set.

"Alerts" are pushes and bell entries. The routine end-of-print summary push (Print Complete / Failed /
Cancelled) is not counted.

## Wrong answers

When today's code gets a scenario wrong, the scenario keeps its correct expectation and carries an `xfail`
block with the reason and an IN id. It runs as `xfail(strict=True)`: the fix that makes it pass fails the suite
until the block is removed, so the fix PR proves itself. `pytest --runxfail` shows what each one gets today.
The xfail scenarios are the open to-do list: 14, 15b, 16 and 17 (IN-1804) are Phase 2's write policy.

## Tray states (the source of truth, IN-2072)

What the P1S really reported, from a read-only sweep of HA's recorder. **The window is only 12-26 10:55 to 12-31
01:34** (the recorder keeps 5 days): older behaviour, other firmware and an `unavailable` tray sensor were never seen.
Re-sweep when the printer, its firmware or ha-bambulab changes. Ids are masked: `blank` = `""`, `zeros` = 16 / 32
`0`s, `real` = a real tag (fake ones in scenarios). `fiq_harness.real_empty_tray` / `real_typed_tray` build these.

Attribute facts:
- No `tray_info_idx` attribute; the preset id is in `filament_id` (`tray_info_idx` is only the SET service's parameter).
- The HA state is the `name`. Attr `state` is an int: 0 empty, 3 loaded (AMS and HT), 8 external spool.
- Empty trays have int `bed_temp` / `dry_temp` / `dry_time` / `tray_weight` / nozzle temps, all 0; typed trays have
  them as strings (`"0"`, `"1000"`, `"190"`); `k_value` is a float.
- `remain` is -1 for untagged trays and often tagged ones, briefly -2 / -3 / -5 (S6, S8, S12).
- `exists` is a bool on the AMS 2 Pro, and on the HT since the 12-29 15:39 HA restart (None before); the external spool
  has none.

| id | kind | HA state | type | empty | exists | unknown | attr state | tag_uid | tray_uuid | filament_id | remain | scenario |
|---|---|---|---|---|---|---|---|---|---|---|---|---|
| S1 | AMS2Pro | Empty | Empty | True | True | False | 0 | blank | blank | blank | -1 | 25-26c (untyped) |
| S2 | AMS2Pro | PLA | PLA | False | True | False | 3 | zeros | zeros | GF:GFSNL02 | -1 | `load` (preset replay) |
| S3 | AMS2Pro | Empty | Empty | True | False | False | 0 | blank | blank | blank | -1 | seed, `remove`, `runout`, 22 |
| S4 | AMS2Pro | Bambu PLA Basic | PLA | False | True | False | 3 | real | real | GF:GFA00 | >=0 | 01, 21c, 26c |
| S5 | AMS2Pro | PLA | PLA | False | True | False | 3 | zeros | zeros | user:P… | -1 | non-RFID `slots`, 19 |
| S6 | AMS2Pro | PLA | PLA | False | True | False | 3 | real | real | GF:GFA10 | <-1 | not modelled (RFID read lost to a SET) |
| S7 | AMS2Pro | Bambu PLA Basic | PLA | False | True | False | 3 | real | real | GF:GFA00 | -1 | 27 (right after the read) |
| S8 | AMS2Pro | Bambu PLA Basic | PLA | False | True | False | 3 | real | real | GF:GFA00 | <-1 | not modelled (near-empty swing) |
| S9 | AMS2Pro | PLA | PLA | False | True | False | 3 | real | real | GF:GFA10 | -1 | not modelled |
| S10 | AMS2Pro | PLA | PLA | False | True | False | 3 | real | real | GF:GFA10 | >=0 | RFID `slots` |
| S11 | AMS2Pro | ? | ? | False | True | True | 3 | zeros | zeros | blank | -1 | 27 |
| S12 | AMS2Pro | Generic PLA | PLA | False | True | False | 3 | zeros | zeros | GF:GFL99 | <-1 | 26, 27b (after a SET) |
| S13 | AMS2Pro | Generic PLA | PLA | False | True | False | 3 | zeros | zeros | GF:GFL99 | -1 | 26, 27b |
| S14 | HT | Empty | Empty | True | None | False | 0 | blank | blank | blank | -1 | 27c |
| S15 | HT | Bambu PLA Matte | PLA | False | None | False | 3 | real | real | GF:GFA01 | >=0 | not modelled |
| S16 | HT | PLA | PLA | False | None | False | 3 | zeros | zeros | user:P… | >=0 | not modelled |
| S17 | HT | PLA | PLA | False | None | False | 3 | zeros | zeros | user:P… | -1 | not modelled |
| S18 | HT | PLA | PLA | False | True | False | 3 | zeros | zeros | user:P… | -1 | builder only, no scenario |
| S19 | HT | Generic PETG | PETG | False | True | False | 3 | zeros | zeros | GF:GFG99 | -1 | builder only, no scenario |
| S20 | HT | PETG | PETG | False | True | False | 3 | real | real | GF:GFG03 | >=0 | 23b |
| S21 | HT | Empty | Empty | True | False | False | 0 | blank | blank | blank | -1 | 22b |
| S22 | HT | Empty | Empty | True | True | False | 0 | blank | blank | blank | -1 | 25c |
| S23 | ext | Generic TPU | TPU | False | None | False | 8 | zeros | zeros | GF:GFU99 | -1 | 27d |

Seen transitions the harness does not model yet: S3 -> S1 (an emptied slot's `exists` flips back to true 20-60 s
later), a ghost of the slot's last preset for 2-4 s on insert, the S7/S8 remain swing before a run-out, and an HT SET
that may not take (12-29: no change followed either call). Never seen: zeros on an Empty tray, blank ids on a typed
tray, a typed tray with type `""`, a tray sensor `unavailable` / `unknown` (26d is a guess).

Fake data only: placeholder serial, `192.0.2.x` URLs, made-up spool ids and task names.
