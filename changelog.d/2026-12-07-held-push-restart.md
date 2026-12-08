## 2026-12-07 (IN-1573, a held failed-print push survives an AppDaemon restart)

- `ams_print_usage_sync`: while a failed print's push is held for a late stop event (IN-1572), it is also kept in `held_push.json` next to `active_print.json`. A stop event marks it there too.
- When the app starts, a push still in that file goes out once, titled as it would have been (Cancelled if a stop was seen, else Failed). The file is removed after any send.
- Writing the file is best effort: if it fails, the push is still sent from memory when the hold ends.
