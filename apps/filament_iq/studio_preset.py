"""
studio_preset.py: which Bambu Studio user preset a Spoolman filament's PRODUCT has (IN-1828 part 2c).

One rule for both sides: tools/bambu_presets.py names and ids the presets it writes with these functions, and a
non-RFID bind (tray_profile) sets the tray to the same id, so Studio's AMS sync picks that preset.

A product is "<vendor> <filament name without its colour words>" ("3D-Fuel PLA+/Pro Basic"). Its preset is named
after it ("/" -> "-", as Studio does) plus " @BBL P1S", and its id is Studio's "Create filament" id: "P" + the first
7 hex of md5(the name before " @"), e.g. "Pa702881".

The bind sends a product's id only when studio_presets.json lists that product, meaning the preset was imported into
Studio (written back by the import task). Any other product keeps the generic id. An entry whose id isn't the rule's
id for its product is dropped, so a bad edit can't send a wrong id. Pure: no HA, no Spoolman.
"""

import functools
import hashlib
import json
import os
import re

KNOWN_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "studio_presets.json")
NAME_SUFFIX = " @BBL P1S"
PRESET_ID = re.compile(r"P[0-9a-f]{7}")         # exactly as Studio writes it

# Colour words a filament name ends with ("PLA Basic Light Gray" -> "PLA Basic"). An unknown colour word keeps the
# product separate: never merged by mistake.
_COLOUR_WORDS = {
    "black", "white", "gray", "grey", "silver", "gold", "red", "blue", "green", "yellow", "orange", "purple",
    "magenta", "pink", "brown", "cyan", "beige", "clear", "light", "dark", "space", "bone", "vivid", "ice",
    "forest", "jade", "mistletoe", "sunflower", "hawaii", "latte", "lulzbot", "natural", "transparent-clear",
}


def _is_colour(word):
    parts = word.lower().split("+")         # "Black+Red": a two-colour suffix
    return all(p in _COLOUR_WORDS for p in parts if p)


def product_line(vendor, material, name):
    """The filament name without its trailing colour words (and without a repeated brand); the material if nothing's
    left."""
    words = str(name or "").split()
    if words and vendor and words[0].lower() == str(vendor).lower():
        words = words[1:]
    while words and _is_colour(words[-1]):
        words.pop()
    return " ".join(words) or str(material or "").strip()


def product_name(filament):
    """A Spoolman filament dict -> its product name ("<vendor> <line>")."""
    f = filament if isinstance(filament, dict) else {}
    vendor = str((f.get("vendor") or {}).get("name") or "").strip() if isinstance(f.get("vendor"), dict) else ""
    material = str(f.get("material") or "").strip()
    return f"{vendor} {product_line(vendor, material, f.get('name'))}".strip()


def preset_name(product):
    """Studio names the preset's file after it and turns "/" into "-" itself."""
    return re.sub(r"[/\\:]", "-", product)


def filament_id(prefix):
    """Studio's "Create filament" id: "P" + the first 7 hex of md5(the name before " @")."""
    return "P" + hashlib.md5(prefix.encode()).hexdigest()[:7]


@functools.lru_cache(maxsize=4)
def known(path=KNOWN_FILE):
    """{product: preset id} of the presets imported into Studio; {} when the list is missing or unreadable."""
    try:
        with open(path) as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return {}
    products = data.get("products") if isinstance(data, dict) else None
    if not isinstance(products, dict):
        return {}
    return {p: i for p, i in products.items()
            if isinstance(p, str) and p and isinstance(i, str) and PRESET_ID.fullmatch(i)
            and i == filament_id(preset_name(p))}


def preset_id_for(filament, path=KNOWN_FILE):
    """The filament's product preset id when Studio has it, else ""."""
    if not isinstance(filament, dict):
        return ""
    return known(path).get(product_name(filament), "")
