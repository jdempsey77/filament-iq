### Fixed
- A non-RFID slot no longer binds the spool that just left it (IN-1848). The printer keeps a non-RFID tray's last set filament through a swap, so after the tray went empty or the slot was unbound, the tray still showed the old spool's type, id and colour, and reconcile bound that spool again, even from the Shelf, and enrolled it. Live 12-18, slot 4: spool 152 out and red 130 in, then 152 re-bound at 17:58, and again 4 s after an unbind at 18:00.
- Now, while the tray still matches the spool that left (`lot_sigs_match`), nothing is auto-matched or enrolled. The slot shows NEEDS_MANUAL_BIND with unbound reason `NONRFID_LEFTOVER_TRAY`. A tray that changes (a bind sets it, IN-1826) matches as before, and a manual bind is kept.

### Changed
- An unbind of a non-RFID slot now sticks while the tray is unchanged: reconcile no longer binds the same spool back on its own. Bind again to put it back.
- A bound non-RFID slot on a leftover tray keeps its bind (chat review of #183). If the slot is bound (a fresh manual bind while the tray still shows the old spool) and reconcile re-matches, it no longer resets the slot to 0, swaps it, or enrols the bound spool under the old spool's signature (`NONRFID_LEFTOVER_TRAY_KEEP_BOUND`).
