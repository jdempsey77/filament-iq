### Added
- Harness scenario 25b (seed 1 through print-ops, live 12-19 23:44): the bot binds spool 140 onto a loaded slot with no filament type set (state Empty, empty: true, exists: true). print-ops main refuses "The printer still shows slot 2 as empty", word for word as live. An xfail until print-ops' fix (runner #2344) ships.
