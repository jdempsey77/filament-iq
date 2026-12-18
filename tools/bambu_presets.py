#!/usr/bin/env python3
"""Bambu Studio USER filament presets, one per PRODUCT (brand + material + line), from Spoolman (IN-1827).

Every roll of a product then slices with that product's temps. Colour is per spool and never part of a preset.

Format (IN-1828): a full standalone ("root") user preset, the shape Bambu Studio's AMS slot dialog lists in LAN mode
and its AMS sync can match: "inherits": "", every key present, "<name> @BBL P1S", filament_vendor,
compatible_printers, and its own filament_id ("P" + 7 hex, as Studio's "Create filament" makes it). A preset that
inherits a system preset can't be picked there: Studio gives it the parent's id (GFL99/GFG99).
The values are the Generic system preset's, flattened from its inherits chain in Bambu Studio's own profiles folder
(--bbl-profiles, e.g. BambuStudio.app/Contents/Resources/profiles/BBL/filament); on top, the Textured PEI plate temps
(initial + other layers) from Spoolman's `settings_bed_temp` and the nozzle temps (initial + other) from
`settings_extruder_temp`.

No guessing: a product is skipped (with a reason) when a temp is missing, its colours disagree, the material has no
Generic base here, the diameter isn't 1.75 mm, or it's a Bambu Lab product (Studio has system presets for those).
A name or filament id that already exists (in --existing-dir or the output folder) is never reused.

    python3 tools/bambu_presets.py --spoolman-url http://YOUR_SPOOLMAN_IP:7912 --bbl-profiles DIR --list
    python3 tools/bambu_presets.py --spoolman-url http://YOUR_SPOOLMAN_IP:7912 --out DIR \\
        --bbl-profiles DIR --product "Overture PLA Basic" [--product ...] [--existing-dir DIR ...]

Bambu Studio: File > Import > Import Configs..., pick the written .json files.
"""

import argparse
import hashlib
import json
import os
import re
import sys
import urllib.request

STUDIO_VERSION = "2.9.0.93"          # the version the reference export carried
EXTRUDER_VARIANT = "Direct Drive Standard"
DIAMETER = 1.75
PRINTER = "Bambu Lab P1S 0.4 nozzle"
NAME_SUFFIX = " @BBL P1S"
# The system preset's own identity: never copied into a user preset.
_SYSTEM_ONLY = ("type", "name", "inherits", "from", "setting_id", "instantiation", "description", "filament_id",
                "base_id", "compatible_printers", "compatible_printers_condition")

# Generic system preset per material family; whole-word match on the Spoolman material.
_BASES = (
    (re.compile(r"\bPLA\b", re.I), "Generic PLA"),
    (re.compile(r"\bPETG\b", re.I), "Generic PETG"),
    (re.compile(r"\bABS\b", re.I), "Generic ABS"),
    (re.compile(r"\bTPU\b", re.I), "Generic TPU"),
)
_NOT_GENERIC = re.compile(r"\b(CF|GF|SILK)\b", re.I)    # composites and silk have their own bases: don't guess

# Colour words a filament name ends with ("PLA Basic Light Gray" -> "PLA Basic"). An unknown colour word keeps the
# product separate (never merged by mistake); only products named with --product are written.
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


def group_products(spools):
    """Spoolman spools -> {"<Brand> <Line>": {name, vendor, material, beds, nozzles, diameters, spools}}."""
    products = {}
    for s in spools:
        if s.get("archived"):
            continue
        f = s.get("filament") or {}
        vendor = str((f.get("vendor") or {}).get("name") or "").strip()
        material = str(f.get("material") or "").strip()
        name = f"{vendor} {product_line(vendor, material, f.get('name'))}".strip()
        p = products.setdefault(name, {"name": name, "vendor": vendor, "material": material, "beds": set(),
                                       "nozzles": set(), "diameters": set(), "spools": 0})
        p["beds"].add(f.get("settings_bed_temp"))
        p["nozzles"].add(f.get("settings_extruder_temp"))
        p["diameters"].add(f.get("diameter"))
        p["spools"] += 1
    return products


def _base(material, line=""):
    if _NOT_GENERIC.search(f"{material or ''} {line or ''}"):
        return ""
    found = {base for rx, base in _BASES if rx.search(material or "")}
    return found.pop() if len(found) == 1 else ""


def flatten(profiles_dir, name, _seen=()):
    """A system preset with its inherits chain resolved (the child's keys win), or None if a link is missing."""
    if name in _seen or len(_seen) > 20:
        return None
    try:
        with open(os.path.join(profiles_dir, name + ".json")) as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return None
    parent = data.get("inherits")
    if not parent:
        return data
    base = flatten(profiles_dir, parent, _seen + (name,))
    return None if base is None else {**base, **data}


def preset_name(product_name):
    """Studio names the preset's file after it and turns "/" into "-" itself."""
    return re.sub(r"[/\\:]", "-", product_name)


def filament_id(prefix):
    """Studio's "Create filament" id: "P" + the first 7 hex of md5(the name before " @")."""
    return "P" + hashlib.md5(prefix.encode()).hexdigest()[:7]


def build_preset(product, profiles_dir):
    """One product -> (preset dict, "") or (None, reason)."""
    if product["vendor"].lower() == "bambu lab":
        return None, "bambu_system_preset"
    base = _base(product["material"], product["name"])
    if not base:
        return None, "material_unmapped"
    if product["diameters"] != {DIAMETER}:
        return None, "not_1.75mm"
    if None in product["beds"] or None in product["nozzles"]:
        return None, "missing_temps"
    if len(product["beds"]) != 1 or len(product["nozzles"]) != 1:
        return None, "temps_differ"
    values = flatten(profiles_dir, base)
    if values is None:
        return None, "base_profile_missing"
    bed, nozzle = str(int(next(iter(product["beds"])))), str(int(next(iter(product["nozzles"]))))
    prefix = preset_name(product["name"])
    name = prefix + NAME_SUFFIX
    preset = {k: v for k, v in values.items() if k not in _SYSTEM_ONLY}
    preset.update({
        "compatible_printers": [PRINTER],
        "compatible_printers_condition": "",
        "filament_extruder_variant": [EXTRUDER_VARIANT],
        "filament_id": filament_id(prefix),
        "filament_settings_id": [name],
        "filament_vendor": [product["vendor"]],
        "from": "User",
        "inherits": "",
        "name": name,
        "nozzle_temperature": [nozzle],
        "nozzle_temperature_initial_layer": [nozzle],
        "textured_plate_temp": [bed],
        "textured_plate_temp_initial_layer": [bed],
        "version": STUDIO_VERSION,
    })
    return preset, ""


def file_name(name):
    return preset_name(name) + ".json"


def _existing(dirs):
    """(names, filament ids) of the presets already in dirs."""
    names, ids = set(), set()
    for d in dirs:
        for fn in os.listdir(d):
            if not fn.endswith(".json"):
                continue
            names.add(fn[:-5])
            try:
                with open(os.path.join(d, fn)) as fh:
                    data = json.load(fh)
            except (OSError, ValueError):
                continue
            if isinstance(data, dict):
                names.add(str(data.get("name") or ""))
                ids.add(str(data.get("filament_id") or ""))
    return names, ids - {"", "null"}


def generate(spools, approved, out_dir, existing_dirs=(), profiles_dir=""):
    """Write the approved products' presets to out_dir. Returns {"written": [...], "skipped": {name: reason}}."""
    products = group_products(spools)
    os.makedirs(out_dir, exist_ok=True)
    existing, ids = _existing(list(existing_dirs) + [out_dir])
    written, skipped = [], {}
    for name in approved:
        if name not in products:
            skipped[name] = "no_such_product"
            continue
        preset, why = build_preset(products[name], profiles_dir)
        if why:
            skipped[name] = why
            continue
        if preset["name"] in existing or file_name(preset["name"])[:-5] in existing:
            skipped[name] = "preset_exists"
            continue
        if preset["filament_id"] in ids:
            skipped[name] = "filament_id_clash"
            continue
        path = os.path.join(out_dir, file_name(preset["name"]))
        with open(path, "x") as fh:          # "x": never overwrite, even in a race
            json.dump(preset, fh, indent=4, sort_keys=True)
            fh.write("\n")
        ids.add(preset["filament_id"])
        written.append(name)
    return {"written": written, "skipped": skipped}


def _fetch_spools(url):
    with urllib.request.urlopen(url.rstrip("/") + "/api/v1/spool?limit=1000", timeout=20) as r:
        data = json.load(r)
    return data.get("items", []) if isinstance(data, dict) else data


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--spoolman-url", required=True)
    ap.add_argument("--list", action="store_true", help="print every product with its temps and verdict, write nothing")
    ap.add_argument("--product", action="append", default=[], help="an approved product name (repeat)")
    ap.add_argument("--out", help="folder the presets are written to")
    ap.add_argument("--existing-dir", action="append", default=[], help="exported presets that must not be replaced")
    ap.add_argument("--bbl-profiles", required=True,
                    help="Bambu Studio's profiles/BBL/filament folder (the Generic chains)")
    a = ap.parse_args(argv)
    spools = _fetch_spools(a.spoolman_url)
    if a.list:
        for name, p in sorted(group_products(spools).items()):
            _, why = build_preset(p, a.bbl_profiles)
            print(f"{name} | spools={p['spools']} | bed={sorted(p['beds'], key=str)} | "
                  f"nozzle={sorted(p['nozzles'], key=str)} | {why or 'ok'}")
        return 0
    if not a.out or not a.product:
        ap.error("--out and at least one --product are needed (or --list)")
    report = generate(spools, a.product, a.out, a.existing_dir, a.bbl_profiles)
    for name in report["written"]:
        print(f"WROTE {name}")
    for name, why in report["skipped"].items():
        print(f"SKIPPED {name}: {why}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
