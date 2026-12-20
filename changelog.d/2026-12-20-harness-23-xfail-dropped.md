### Changed
- Harness scenarios 23 and 23b (run-out auto-switch info card) are no longer xfails: print-ops #365 (runner #2329) has merged, and both pass against print-ops main 01ba94a.
- The print-ops world also sets PRINT_OPS_BOT_UNBIND_ENABLED=1 (the bot unbind switch from runner #2334), so a stray "off" in the environment cannot keep scenario 24 failing (gate follow-up on #192).
- Harness scenario 24 (bot swap: unbind, then bind) is no longer an xfail: print-ops #366 (runner #2334, IN-1869 part 1) has merged as 5e081fe, and 24 passes against it.
