### Fixed
- `fiq_notify` never raises (IN-2056).
  - **A push HA refuses** (a notify service it doesn't have) is one `FIQ_NOTIFY_PUSH_FAILED` warning, and so is a failed `notify_jerry` helper.
  - **A bell entry that fails** is one `FIQ_NOTIFY_BELL_FAILED` warning, and the push is still tried.
  - **Why:** on 12-29 a tray-set give-up's push raised `ServiceException` out of its scheduler callback. The slot was never reconciled, and the traceback failed every Home Assistant deploy's AppDaemon ready check until AppDaemon restarted.
- **No push to the docs' placeholder.** An unset `notify_service`, or `mobile_app_YOUR_DEVICE`, now means no push and one `FIQ_NOTIFY_NO_SERVICE` warning per app ("set notify_service for this app in apps.yaml"). Before, `ams_rfid_reconcile` and `ams_print_usage_sync` defaulted to that placeholder and called it.

- **`fiq_notify` says whether it sent.** It returns True only when everything asked went out (the bell, and the push when `push=True`). When paused, with no service, or when HA refuses, it returns False.
  - The "Weigh spool" push (disagree ledger) is marked pushed only when it went out, so a refused one goes at the next check. Before, a refusal raised and skipped the mark; without a return value it would have been marked anyway.
  - `USAGE_NO_SLOTS_NOTIFY` and `USAGE_NO_EVIDENCE_NOTIFY` are logged only when the push went out, else `…_FAILED … not sent`.
- **"Slot N blocked" pushes once per chip.** A depleted spool's RFID chip left in a slot no longer pushes on every 600 s safety poll, day and night, now that pushes are delivered.
  - It pushes once for that chip in that slot, counted only when the push went out.
  - Any other outcome for the slot (taken out, rebound, another chip) lets the next one push.
  - A tray that reads unavailable or unknown (a printer or connection drop) keeps the record, so the same chip doesn't push again when the printer comes back.
  - An AppDaemon restart pushes once more.
- **"Tray not set" pushes once per slot, spool and cause.** A tray the printer won't set (today slot 5, the AMS HT) gave up on every bind and pushed each time.
  - The same give-up again now updates the bell and pushes nothing, until a tray set confirms on that slot.
  - Another spool or another cause pushes.
  - A push that didn't go is tried at the next give-up.

### Changed
- Tests use `mobile_app_test_phone` where they need a configured service. Three tests that checked an app's own "notify failed" line now check `fiq_notify`'s.
