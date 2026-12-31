### Fixed
- The harness's untyped tray is now the live one (P1 12-31). A loaded tray with no filament set reads exactly what the P1S reported: state `Empty`, type and name `Empty`, `empty: true`, `exists: true`, blank `filament_id`, `tag_uid` and `tray_uuid`, colour `#00000000`, remain -1 (new event `untyped`, slots 1-7).
  - **Why:** scenarios 25, 25b and 25c faked it with type `""` and all-zero tag ids. print-ops reads zeros as a non-RFID tray with a filament set and goes easy on it, so the bot's "slot 3 tray and spool differ. Tray: #000000 Empty." refusal never showed in the harness.
  - 25, 25b and 25c now use the live tray. 25b and 25c fail on print-ops before #377, with that message.
- The fake printer's SET lands on a loaded untyped tray (`exists: true`, `empty: true`), as the real printer does: the tray takes the type and colour sent and reads `empty: false`. It still never lands on `exists: false`.
- print-ops' `bot_bind` reads the harness clock, not the real one (its rfid-pending wait and "empty since" time).

### Added
- Scenario 26: "bind spool 113 to slot 3" on the live untyped tray, from ops-bot through print-ops and Filament IQ's bind to `bambu_lab.set_filament`; slot 3 then shows the spool.
- Scenario 26b: inside Filament IQ's 20 s rfid-pending window the bot says "still reading slot 3's tag"; after it, the same sentence binds.
- Scenario 26c: a Bambu spool reads untyped, the bot says to wait, then the tag is read and reconcile enrolls it with no tray SET.
- Scenario 26d: a tray that reads `unavailable` (printer offline) refuses the bot's bind, and nothing is written.
- The tray event takes `"replace": true` to drop every other attribute.
