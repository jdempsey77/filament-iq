### Fixed
- A spool that runs out mid-print now ends at 0 g and Empty (IN-1888, live 12-19: spool 141 ran out and the printer switched to 146, but 141 kept 71.9 g).
  - When the segment order proves the run-out (the depleted tray's last segment closed before the backup's opened), the depleted spool is charged the larger of its time share and what Spoolman holds. The backup is charged its own time share.
  - Swap detection skips the two trays of a proved run-out split. After the run-out, the depleted tray's end reading is no gauge: live it read 132 g against a 60 g start, which was charged as a swap of only 60 g.
  - IN-1725's both-Empty case, an unproved split (overlapping segments) and a remaining-based split are unchanged, swap detection included (a real tag change there is still a swap).
- Harness scenario 06c replays the live print. It fails on main (141 charged 60 g, 72 g left) and passes with the fix (141 charged 132 g to 0, 146 charged 12.28 g).
