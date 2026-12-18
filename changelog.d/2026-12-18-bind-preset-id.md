### Changed
- A non-RFID bind sets the tray to the spool's product preset id (e.g. `Pa702881` for "3D-Fuel PLA+/Pro Basic") when Bambu Studio has that user preset, so Studio's AMS sync picks the product's preset instead of Generic PLA (IN-1828). Studio's presets are listed in `apps/filament_iq/studio_presets.json`; any product not listed keeps the generic `...99` id, as before. The type, nozzle range and every skip are unchanged.
- The product name, preset name and id rule now lives in `apps/filament_iq/studio_preset.py`, and `tools/bambu_presets.py` imports it. The bind and the generator can't drift apart; the generator's output is byte-identical.

### Fixed
- "Already set" for a product with a Studio preset now means the tray shows that preset's id. A tray on Generic PLA in the right colour is moved to the product preset; before, same type and colour counted as set.
- The read-back after a set compares filament ids without case. Studio writes preset ids in lower-case hex (`Pa702881`), and the tray's id was upper-cased before comparing, so a preset-id set would never have confirmed.
