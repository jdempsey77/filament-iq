## 2026-12-11 (IN-1688, the printer serial helper survives an HA restart)

- `ha-config/packages/filament_iq.yaml`: `filament_iq_last_printer_serial` has no `initial:` any more, so HA restores it on restart. Before, every HA restart blanked it (IN-1687).
- Same for the per-slot `status`, `tray_signature`, `expected_color_hex` and `rfid_pending_until` helpers. The app reads them back as state; they already survived an AppDaemon restart.
- `ams_rfid_reconcile`: when HA comes back (`plugin_started` or `homeassistant_started`), a blank persisted serial is refilled from the config. A set, `unknown` or `unavailable` value is left alone, and nothing is quarantined there. A real printer swap is still the startup path's job.
