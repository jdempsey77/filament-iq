## 2026-12-11 (IN-1697, apps wait for Home Assistant's state after an HA restart)

- `base.FilamentIQBase`: an app with a `printer_serial` (ams_print_usage_sync, ams_rfid_reconcile, ams_runout_tracker, filament_weight_tracker) starts only once the printer's `print_status` entity is in AppDaemon's state.
- Before, when AppDaemon's `get_states` timed out during an HA restart, the apps started on an empty state cache and wired everything blind. A print that started soon after was never tracked.
- While waiting, the app wires nothing, logs `HA_STATE_NOT_READY` once, then an ERROR every 10 tries (about 5 minutes), and tries `initialize()` again every 30 s. When the state is there it logs `HA_STATE_READY` and starts as before.
- Apps with no `printer_serial` (label printer, dropdown sync, RFID guard, profile lookup) never wait.
