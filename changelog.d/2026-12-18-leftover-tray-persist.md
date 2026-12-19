### Fixed
- The non-RFID leftover-tray memory (IN-1848) survives an AppDaemon restart (IN-1851). It is kept in `<data dir>/leftover_tray.json` (the app's `data_dir`, else the add-on's data folder, as the notification registry), written atomically on every change. Before, a restart forgot it, and an unbound slot on an unchanged leftover tray could auto-bind the spool that left it again. A missing or unreadable file means no leftover (logged `NONRFID_LEFTOVER_FILE_UNREADABLE`).
- The unbind request's docstring no longer says the next reconcile may bind the spool again.

### Tests
- Every test's default data dir is its own temp dir (`tests/conftest.py`), so no test writes `/addon_configs/...`.
