## 2026-12-11 (IN-1698, a restart mid-print no longer reuses the previous print's job)

- `ams_print_usage_sync`: on an AppDaemon restart mid-print, the job-key helper's key is reused only when it was built for the task now printing (its task part, spaces as `_`, equals the live task name). The start-JSON helper's weights are reused under the same rule.
- On a mismatch it logs `REHYDRATE_JOB_KEY_MISMATCH helper=<old> live=<task>`, opens a new key from the live task the way a print start does, and rebuilds the start weights from the fuel gauges.
- Before: a helper left over from the previous print (the apps were blind when the new one started) gave the live print an already-written key, so its finish hit `DEDUP_SKIP` and no usage was recorded.
- A matching key, an empty helper, and an unreadable task name behave as before. Dedup is unchanged.
