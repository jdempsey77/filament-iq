### Changed
- Reconcile treats a Bambu Studio user-preset filament id ("P" + 7 hex, e.g. `Pa702881`) like Bambu's generic `...99` ids: it names a product profile, not a spool (IN-1828). Many spools share one product, just as they share `GFL99`.
- A non-RFID spool's lot_nr is now matched on type and colour when its filament id is generic or a user preset (`lot_identity_key`). A spool enrolled as `pla|gfl99|c5c912` still matches once its tray carries its product's preset id. Specific Bambu ids and RFID tag UUIDs match exactly, as before.

### Fixed (before the bind starts sending preset ids)
- An unbound non-RFID tray on a preset id no longer takes another same-colour spool off the shelf. On main it moved the spool that was in the slot to Shelf and enrolled the other one; now it keeps the slot's own spool by location.
- A bound spool enrolled under `GFL99` is no longer seen as a "swap" when its tray switches to the product preset id. On main this unbound the slot.
