### Fixed
- `fiq_notify` never raises (IN-2056).
  - **A push HA refuses** (a notify service it doesn't have) is one `FIQ_NOTIFY_PUSH_FAILED` warning, and so is a failed `notify_jerry` helper.
  - **A bell entry that fails** is one `FIQ_NOTIFY_BELL_FAILED` warning, and the push is still tried.
  - **Why:** on 12-29 a tray-set give-up's push raised `ServiceException` out of its scheduler callback. The slot was never reconciled, and the traceback failed every Home Assistant deploy's AppDaemon ready check until AppDaemon restarted.
- **No push to the docs' placeholder.** An unset `notify_service`, or `mobile_app_YOUR_DEVICE`, now means no push and one `FIQ_NOTIFY_NO_SERVICE` warning per app ("set notify_service for this app in apps.yaml"). Before, `ams_rfid_reconcile` and `ams_print_usage_sync` defaulted to that placeholder and called it.

- **`fiq_notify` says whether it sent.** It returns True only when everything asked went out (the bell, and the push when `push=True`). When paused, with no service, or when HA refuses, it returns False.
  - The "Weigh spool" push (disagree ledger) is marked pushed only when it went out, so a refused one goes at the next check. Before, a refusal raised and skipped the mark; without a return value it would have been marked anyway.
  - `USAGE_NO_SLOTS_NOTIFY` and `USAGE_NO_EVIDENCE_NOTIFY` are logged only when the push went out, else `…_FAILED … not sent`.

### Changed
- Tests use `mobile_app_test_phone` where they need a configured service. Three tests that checked an app's own "notify failed" line now check `fiq_notify`'s.
