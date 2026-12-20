### Added
- Harness: print-ops in the world (IN-1871 slice 2, part 1). With `"print_ops": true` and `HARNESS_PRINT_OPS` set, the real print-ops bot bind runs in-process against the fake HA's REST face and the fake Spoolman, on the harness clock (`tests/harness/printops_world.py`). There is a new `bot_bind` event and a `bot_replies` expectation, and shelf spools can carry an `external_id`. When print-ops isn't available the scenario is skipped. No app code changed.
- Two bugs the harness found that nobody had reported, each a strict xfail until its fix:
  - 21: a new RFID tag is auto-enrolled into an unenrolled spool of a different Bambu filament (material + colour match only), with no alert (IN-1876).
  - 21b: print-ops' bot bind filament-id check reads `tray_info_idx`, which HA's tray sensor doesn't have, so it never fires (IN-1877).
  - A trial fix (not shipped) makes each one pass.
