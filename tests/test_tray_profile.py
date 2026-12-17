"""IN-1826: the printer tray profile a non-RFID bind sets, from the Spoolman filament (material + colour).

Only Bambu's generic "...99" ids, so the tray stays on reconcile's generic path (is_generic_filament_id),
which keeps a manual bind. Anything not mapped with confidence is skipped with a reason: no tray write.
"""

import pytest

from filament_iq.tray_profile import tray_profile


@pytest.mark.parametrize("material, idx, typ, tmin, tmax", [
    ("PLA", "GFL99", "PLA", 190, 240),
    ("pla", "GFL99", "PLA", 190, 240),
    ("PLA+", "GFL99", "PLA", 190, 240),
    ("PLA+/Pro", "GFL99", "PLA", 190, 240),      # spool 152's material (IN-1825)
    ("PLA Matte", "GFL99", "PLA", 190, 240),
    ("PETG", "GFG99", "PETG", 220, 260),
    ("ABS", "GFB99", "ABS", 240, 270),
    ("TPU", "GFU99", "TPU", 200, 250),
    ("TPU 95A", "GFU99", "TPU", 200, 250),
    ("PA", "GFN99", "PA", 260, 290),
    ("PA6", "GFN99", "PA", 260, 290),
    ("Nylon", "GFN99", "PA", 260, 290),
    ("PC", "GFC99", "PC", 260, 290),
    ("PVA", "GFS99", "PVA", 190, 230),
])
def test_material_maps_to_a_generic_profile(material, idx, typ, tmin, tmax):
    prof, why = tray_profile(material, "c5c912")
    assert why == ""
    assert prof == {"tray_info_idx": idx, "tray_type": typ, "tray_color": "C5C912FF",
                    "nozzle_temp_min": tmin, "nozzle_temp_max": tmax}


def test_every_mapped_id_is_generic():
    from filament_iq.tray_profile import PROFILES
    assert all(p["tray_info_idx"].endswith("99") for p in PROFILES.values())


@pytest.mark.parametrize("material, reason", [
    ("", "no_material"),
    (None, "no_material"),
    ("ASA", "material_unmapped"),
    ("PCTG", "material_unmapped"),
    ("HIPS", "material_unmapped"),
    ("PLA-CF", "material_composite"),
    ("PETG-CF", "material_composite"),
    ("PA-GF", "material_composite"),
    ("PETG CF", "material_composite"),
    ("Silk PLA", "material_unmapped"),
    ("PLA/PETG", "material_ambiguous"),
])
def test_unmapped_material_is_skipped(material, reason):
    assert tray_profile(material, "ff0000") == (None, reason)


@pytest.mark.parametrize("color, multi, want", [
    ("c5c912", "", "C5C912FF"),
    ("#c5c912", "", "C5C912FF"),
    ("C5C912FF", "", "C5C912FF"),        # alpha given: kept opaque
    ("", "112233,445566", "112233FF"),   # multi-colour: the first
    (None, "#aabbcc", "AABBCCFF"),
])
def test_colour_forms(color, multi, want):
    prof, why = tray_profile("PLA", color, multi)
    assert why == "" and prof["tray_color"] == want


@pytest.mark.parametrize("color, multi", [("", ""), (None, None), ("zzzzzz", ""), ("12345", ""), ("", "nope")])
def test_bad_or_missing_colour_is_skipped(color, multi):
    assert tray_profile("PLA", color, multi) == (None, "no_color")
