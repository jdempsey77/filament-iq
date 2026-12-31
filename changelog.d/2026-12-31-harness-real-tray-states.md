### Changed
- The harness's trays now read the way HA's recorder really shows them (IN-2072). This comes from a read-only sweep covering 12-26 10:55 to 12-31 01:34. The README's new "Tray states" table (S1-S23) is the source of truth.
  - **Empty trays** have blank ids, type and name `Empty`, attr `state` 0 and int numbers. A seeded, removed or run-out tray reads S3 (`exists: false`). The untyped tray is S1, which matches an empty slot 20-60 s after it emptied.
  - **Typed trays** have string numbers, attr `state` 3 and the preset in `filament_id`. There is no `tray_info_idx` attribute. The external spool has attr `state` 8 and no `exists`.
- **After a SET the fake printer's tray reads like the real one**, even over an RFID tray:
  - `Generic <type>` for a `GF..99` preset;
  - `tag_uid` and `tray_uuid` all zeros;
  - `empty: false`, attr `state` 3, `tray_weight` `"0"`;
  - remain -3, then -1 9 s later.
- A non-RFID `slots` entry may set `tray_name`.

### Added
- Scenarios:
  - **27 (S11):** an RFID read with a `?` step.
  - **27b (S12/S13):** a bind's SET leaves Generic PLA with zero ids, and the bind holds. This one runs in filament-iq's own CI.
  - **27c (S14):** an empty HT tray with no `exists`.
  - **27d (S23):** a print from the external Generic TPU spool.
