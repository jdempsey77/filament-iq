## 2026-12-07 (IN-1572, a print the user stopped pushes Print Cancelled)

- `ams_print_usage_sync`: listens for ha-bambulab's `bambu_lab_event`. A user stop fires `type: event_print_canceled` (printer `print_error` 50348044). The print-result push for that print is then titled "Print Cancelled" instead of "Print Failed".
- HA's print status reads `failed` for a stop and a fault alike, so the title alone couldn't tell them apart.
- A stop seen with no print running, or during an earlier print, doesn't relabel a later real failure.
- Nothing else changes: when the push is sent, what is charged, and the Start path.
- A failed print's push (and only that one) is held for `CANCEL_WAIT_S` (20 s) and titled when it goes out. A stop event that HA delivers just after the `failed` status still makes it "Print Cancelled". Finished and cancelled prints push at once, as before.
