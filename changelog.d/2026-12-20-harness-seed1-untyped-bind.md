### Added
- Harness scenario 25 (IN-1871 seed 1, IN-1864): a bind onto a loaded slot with no filament type set holds. The P1S reports such a tray as Empty, and Print Shop shows "?". The scenario proves filament-iq #185: it FAILS at 8ad045d (NONRFID_EMPTY_TRAY_CLEAR clears the bind) and PASSES at f54463b.
