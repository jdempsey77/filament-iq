"""
tray_profile.py: the printer tray profile a non-RFID bind sets (IN-1826).

When a non-RFID spool is bound to a slot, the printer's tray is set from the Spoolman filament through
HA's bambu_lab.set_filament, so Bambu Studio and the printer screen show the spool that is really loaded.

Pure: no HA, no Spoolman. tray_profile(material, color_hex, multi_color_hexes, preset_id="") returns
(set_filament fields, "") or (None, reason). A reason means: write nothing to the printer.

The id is the product's Bambu Studio user preset id ("P" + 7 hex, studio_preset.preset_id_for) when Studio has
that preset (IN-1828 part 2c), else Bambu's generic "...99" id. Both keep the tray on reconcile's generic path
(is_generic_filament_id), which keeps a manual bind. The preset id never changes the type, the nozzle range or a
skip: a material not mapped with confidence (ASA, silk, carbon/glass-fibre blends, PCTG, HIPS, ...) is skipped
rather than guessed.
"""

import re

from .studio_preset import PRESET_ID

# family -> set_filament fields (Bambu Studio's generic profiles and their nozzle ranges)
PROFILES = {
    "PLA": {"tray_info_idx": "GFL99", "tray_type": "PLA", "nozzle_temp_min": 190, "nozzle_temp_max": 240},
    "PETG": {"tray_info_idx": "GFG99", "tray_type": "PETG", "nozzle_temp_min": 220, "nozzle_temp_max": 260},
    "ABS": {"tray_info_idx": "GFB99", "tray_type": "ABS", "nozzle_temp_min": 240, "nozzle_temp_max": 270},
    "TPU": {"tray_info_idx": "GFU99", "tray_type": "TPU", "nozzle_temp_min": 200, "nozzle_temp_max": 250},
    "PA": {"tray_info_idx": "GFN99", "tray_type": "PA", "nozzle_temp_min": 260, "nozzle_temp_max": 290},
    "PC": {"tray_info_idx": "GFC99", "tray_type": "PC", "nozzle_temp_min": 260, "nozzle_temp_max": 290},
    "PVA": {"tray_info_idx": "GFS99", "tray_type": "PVA", "nozzle_temp_min": 190, "nozzle_temp_max": 230},
}

# a whole word in the upper-cased material -> family ("PLA+/Pro" has the word PLA; "PCTG" has no word PC)
_FAMILY_WORDS = (
    (re.compile(r"\bPLA\b"), "PLA"),
    (re.compile(r"\bPETG\b"), "PETG"),
    (re.compile(r"\bABS\b"), "ABS"),
    (re.compile(r"\bTPU\b"), "TPU"),
    (re.compile(r"\b(PA\d*|NYLON)\b"), "PA"),
    (re.compile(r"\bPC\b"), "PC"),
    (re.compile(r"\bPVA\b"), "PVA"),
)
_COMPOSITE = re.compile(r"\b(CF|GF)\b")         # PLA-CF, PETG CF, PA-GF: abrasive blends, own profiles
_NOT_GENERIC = re.compile(r"\bSILK\b")          # silk PLA prints hotter: its own profile, not generic PLA
_HEX6 = re.compile(r"[0-9A-F]{6}")


def _color(color_hex, multi_color_hexes) -> str:
    """RRGGBBFF from color_hex, else the first of multi_color_hexes; '' when neither is a colour."""
    for raw in (color_hex, str(multi_color_hexes or "").split(",")[0]):
        s = str(raw or "").strip().lstrip("#").upper()
        if len(s) in (6, 8) and _HEX6.fullmatch(s[:6]) and (len(s) == 6 or re.fullmatch(r"[0-9A-F]{2}", s[6:])):
            return s[:6] + "FF"
    return ""


def tray_profile(material, color_hex, multi_color_hexes="", preset_id=""):
    """(fields for bambu_lab.set_filament minus entity_id, "") or (None, reason). preset_id: the product's Studio
    preset id, used in place of the generic id when it has Studio's exact form; anything else is ignored."""
    s = str(material or "").strip().upper()
    if not s:
        return None, "no_material"
    if _COMPOSITE.search(s):
        return None, "material_composite"
    if _NOT_GENERIC.search(s):
        return None, "material_unmapped"
    families = {fam for rx, fam in _FAMILY_WORDS if rx.search(s)}
    if len(families) > 1:
        return None, "material_ambiguous"
    if not families:
        return None, "material_unmapped"
    color = _color(color_hex, multi_color_hexes)
    if not color:
        return None, "no_color"
    fields = dict(PROFILES[families.pop()], tray_color=color)
    if isinstance(preset_id, str) and PRESET_ID.fullmatch(preset_id):
        fields["tray_info_idx"] = preset_id
    return fields, ""
