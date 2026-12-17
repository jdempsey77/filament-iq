#!/usr/bin/env python3
"""Bambu Studio USER filament presets, one per PRODUCT (brand + material + line), from Spoolman (IN-1827).

Every roll of a product then slices with that product's temps. Colour is per spool and never part of a preset.

Format: a user preset exported from Bambu Studio 2.9 ("from": "User", "inherits" a Generic system preset, string
lists for the values). Each preset sets the Textured PEI plate temps (initial + other layers) from Spoolman's
`settings_bed_temp` and the nozzle temps (initial + other) from `settings_extruder_temp`; the rest is the base's.

No guessing: a product is skipped (with a reason) when a temp is missing, its colours disagree, the material has no
Generic base here, the diameter isn't 1.75 mm, or it's a Bambu Lab product (Studio has system presets for those).
A name that already exists (in --existing-dir or the output folder) is never overwritten.

    python3 tools/bambu_presets.py --spoolman-url http://YOUR_SPOOLMAN_IP:7912 --list
    python3 tools/bambu_presets.py --spoolman-url http://YOUR_SPOOLMAN_IP:7912 --out DIR \\
        --product "Overture PLA Basic" [--product ...] [--existing-dir DIR ...]

Bambu Studio: File > Import > Import Configs..., pick the written .json files.
"""

import argparse
import json
import os
import re
import sys
import urllib.request

STUDIO_VERSION = "2.9.0.93"          # the version the reference export carried
EXTRUDER_VARIANT = "Direct Drive Standard"
DIAMETER = 1.75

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


def build_preset(product):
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
    bed, nozzle = str(int(next(iter(product["beds"])))), str(int(next(iter(product["nozzles"]))))
    name = product["name"]
    return {
        "filament_extruder_variant": [EXTRUDER_VARIANT],
        "filament_settings_id": [name],
        "from": "User",
        "inherits": base,
        "name": name,
        "nozzle_temperature": [nozzle],
        "nozzle_temperature_initial_layer": [nozzle],
        "textured_plate_temp": [bed],
        "textured_plate_temp_initial_layer": [bed],
        "version": STUDIO_VERSION,
    }, ""


def file_name(name):
    return re.sub(r"[/\\:]", "-", name) + ".json"


def _existing_names(dirs):
    names = set()
    for d in dirs:
        for fn in os.listdir(d):
            if not fn.endswith(".json"):
                continue
            names.add(fn[:-5])
            try:
                with open(os.path.join(d, fn)) as fh:
                    names.add(str(json.load(fh).get("name") or ""))
            except (OSError, ValueError):
                pass
    return names


def generate(spools, approved, out_dir, existing_dirs=()):
    """Write the approved products' presets to out_dir. Returns {"written": [...], "skipped": {name: reason}}."""
    products = group_products(spools)
    os.makedirs(out_dir, exist_ok=True)
    existing = _existing_names(list(existing_dirs) + [out_dir])
    written, skipped = [], {}
    for name in approved:
        if name not in products:
            skipped[name] = "no_such_product"
            continue
        preset, why = build_preset(products[name])
        if why:
            skipped[name] = why
            continue
        if name in existing or file_name(name)[:-5] in existing:
            skipped[name] = "preset_exists"
            continue
        path = os.path.join(out_dir, file_name(name))
        with open(path, "x") as fh:          # "x": never overwrite, even in a race
            json.dump(preset, fh, indent=4, sort_keys=True)
            fh.write("\n")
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
    a = ap.parse_args(argv)
    spools = _fetch_spools(a.spoolman_url)
    if a.list:
        for name, p in sorted(group_products(spools).items()):
            _, why = build_preset(p)
            print(f"{name} | spools={p['spools']} | bed={sorted(p['beds'], key=str)} | "
                  f"nozzle={sorted(p['nozzles'], key=str)} | {why or 'ok'}")
        return 0
    if not a.out or not a.product:
        ap.error("--out and at least one --product are needed (or --list)")
    report = generate(spools, a.product, a.out, a.existing_dir)
    for name in report["written"]:
        print(f"WROTE {name}")
    for name, why in report["skipped"].items():
        print(f"SKIPPED {name}: {why}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
