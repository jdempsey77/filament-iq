### Changed
- Harness scenarios 23 and 23b (run-out auto-switch info card) are no longer xfails: print-ops #365 (runner #2329) has merged, and both pass against print-ops main 01ba94a.
- The print-ops world also sets PRINT_OPS_BOT_UNBIND_ENABLED=1 (the bot unbind switch from runner #2334), so a stray "off" in the environment cannot keep scenario 24 failing (gate follow-up on #192).
