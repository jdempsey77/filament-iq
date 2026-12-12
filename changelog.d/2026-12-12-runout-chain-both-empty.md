## 2026-12-12 (IN-1725, a runout + swap mid-print charges both spools when both trays read Empty)

- `ams_print_usage_sync`: the IN-1405 runout chain matcher, when both trays read Empty at the finish, now tells the depleted spool from the finishing one by the order of their last active segments (the depleted tray's last segment closed before the finishing tray's last one opened). The depleted spool is charged its remaining grams (`runout_split_depleted`) and the finishing spool the rest of the 3MF weight (`runout_split`).
- A finishing spool that reads Empty is no longer charged its whole remaining: a runout-split share is its own share (IN-1575, Empty alone is not depletion).
- Overlapping, missing or both-open segments still fail closed: `RUNOUT_CHAIN_SKIP reason=both_empty_order_unclear`, nothing written. One Empty + one loaded is unchanged.
- Before: print 69 (710 g across two spools) wrote 0 g to both (`SPOOLMAN_CONTRADICTS_EMPTY`).
- Fix round 1: the "depleted by segment order" decision is now returned for one finish and passed to the splitter, not kept on the instance, so it can never carry into a later print. A zero-length segment (end == start) now counts as order unclear.
