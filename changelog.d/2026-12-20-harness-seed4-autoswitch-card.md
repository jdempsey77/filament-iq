### Added
- Harness scenario 23 (IN-1871 seed 4, print-ops #364): when the AMS runs out and switches to a backup spool by itself, the print card must show a neutral info notice ("Switched to the backup spool", naming the slot that ran out and the one now feeding), not "The printer reports a problem". Both spools are still charged correctly. Scenario 23b is the AMS HT variant: global slot 5 -> 6, which the printer names per unit ("AMS B Slot 1"); the card must say "Slot 5". Both are strict xfails until runner #2329's fix (superseding print-ops #364) merges. 23b fails at the closed #364 (it said "Slot 1 ran out").
- Harness events `printer_error` (the printer's error sensor) and `print_card` (print-ops' print card, as `/api/printer` builds it), and the `print_cards` expectation.

### Changed
- Harness scenario 22 (IN-1862) is no longer an xfail: print-ops #363 has merged and the scenario passes against print-ops main.
