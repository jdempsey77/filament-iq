### Added
- Harness scenario 22 (IN-1871 seed 6, IN-1862): a bot bind on a tray that still reads empty must say the printer still shows the slot as empty and to push the filament in until the AMS grabs it. A strict xfail until print-ops #363 merges; `prove.sh` shows it FAILS at print-ops 202b122 and PASSES at #363 (11b0a18).
- `prove.sh` print-ops mode: `PROVE_PRINT_OPS=<print-ops checkout>` makes both refs print-ops refs, so a print-ops fix is proven the same way as a filament-iq one.
