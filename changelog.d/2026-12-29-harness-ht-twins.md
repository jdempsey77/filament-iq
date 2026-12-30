### Added
- Harness scenarios 25c and 22b (IN-2047): the AMS HT twins of 25b and 22, on slot 5 (ams_128).
  - **25c:** an untyped spool that reads Empty with `exists: true` binds through the bot, and spool 140 ends at AMS128_Slot1.
  - **22b:** an HT that has sensed no spool (`exists: false`) is refused with the push-it-in reply, and nothing is written.
  - Together they guard the HT path that home-assistant-config#143 opened: since then an HT tray reports `exists`.

### Changed
- `_is_tray_empty`'s docstring and the empty-tray clear comment in `ams_rfid_reconcile.py` no longer say "slots 1–4 only". The code always applied to every slot.
