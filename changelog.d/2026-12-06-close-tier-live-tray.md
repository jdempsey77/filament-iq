## 2026-12-06 (IN-1535, close-colour tier prefers live trays)

- `threemf_parser.match_filaments_to_slots`: in the close-colour tier, a live tray now outranks an Empty (run-out) tray even when the Empty tray's colour is nearer the 3MF colour. Distance only ranks trays of the same liveness.
- An Empty tray is chosen in that tier only when no live tray is within the close tier.
- Exact-colour tiers were already live-first and are unchanged.
- New harness scenario `07d_runout_empty_tray_nearer_colour`; it failed on main (the Empty spool was charged the whole print).
