"""IN-1827/IN-1828: one Bambu Studio USER filament preset per PRODUCT (brand + material + line) from Spoolman.

IN-1828: the preset is a full standalone ("root") preset, the shape of a user preset that Bambu Studio's AMS slot
dialog lists in LAN mode (inherits "", every key present, filament_vendor, compatible_printers, "<name> @BBL P1S",
its own "P"+7 hex filament_id). Values come from the Generic system preset's inherits chain, flattened, with the
Spoolman temps on top. Colour is per spool and never part of a preset. No guessing: a product with a missing or
disagreeing temp is skipped with a reason, and an existing preset name or filament id is never reused.
"""

import hashlib
import json
import os
import re
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "tools"))

import bambu_presets as bp  # noqa: E402


def _spool(sid, vendor, material, name, bed=60, nozzle=210, dia=1.75, archived=False):
    return {"id": sid, "archived": archived,
            "filament": {"id": sid * 10, "name": name, "material": material, "diameter": dia,
                         "vendor": {"name": vendor}, "settings_bed_temp": bed, "settings_extruder_temp": nozzle}}


# A fake Bambu Studio profiles folder: the Generic PLA / PETG inherits chains (invented values).
_PROFILES = {
    "fdm_filament_common": {"type": "filament", "name": "fdm_filament_common", "from": "system",
                            "instantiation": "false", "filament_density": ["1.24"], "fan_max_speed": ["100"],
                            "filament_vendor": ["Generic"], "compatible_printers": [],
                            "compatible_printers_condition": "", "nozzle_temperature": ["200"]},
    "fdm_filament_pla": {"type": "filament", "name": "fdm_filament_pla", "inherits": "fdm_filament_common",
                         "from": "system", "instantiation": "false", "filament_type": ["PLA"],
                         "textured_plate_temp": ["55"], "nozzle_temperature_range_low": ["190"]},
    "Generic PLA @base": {"type": "filament", "name": "Generic PLA @base", "inherits": "fdm_filament_pla",
                          "from": "system", "filament_id": "GFL99", "instantiation": "false",
                          "description": "generic", "filament_flow_ratio": ["0.98"]},
    "Generic PLA": {"type": "filament", "name": "Generic PLA", "inherits": "Generic PLA @base", "from": "system",
                    "setting_id": "GFSL99", "instantiation": "true",
                    "compatible_printers": ["Bambu Lab X1 0.4 nozzle", "Bambu Lab P1S 0.4 nozzle"],
                    "filament_start_gcode": ["; pla start"]},
    "fdm_filament_pet": {"type": "filament", "name": "fdm_filament_pet", "inherits": "fdm_filament_common",
                         "from": "system", "instantiation": "false", "filament_type": ["PETG"],
                         "fan_max_speed": ["40"]},
    "Generic PETG @base": {"type": "filament", "name": "Generic PETG @base", "inherits": "fdm_filament_pet",
                           "from": "system", "filament_id": "GFG99", "instantiation": "false"},
    "Generic PETG": {"type": "filament", "name": "Generic PETG", "inherits": "Generic PETG @base",
                     "from": "system", "setting_id": "GFSG99", "instantiation": "true",
                     "compatible_printers": ["Bambu Lab P1S 0.4 nozzle"]},
}


@pytest.fixture
def profiles(tmp_path):
    d = tmp_path / "profiles"
    d.mkdir()
    for name, data in _PROFILES.items():
        (d / f"{name}.json").write_text(json.dumps(data))
    return str(d)


def _pid(prefix):
    return "P" + hashlib.md5(prefix.encode()).hexdigest()[:7]


# ---- product_line: the filament name without its colour ----------------------------------------------------------
def test_line_drops_the_colour_words():
    assert bp.product_line("Overture", "PLA", "PLA Basic Light Gray") == "PLA Basic"
    assert bp.product_line("Overture", "PLA", "Matte PLA White") == "Matte PLA"
    assert bp.product_line("Inland", "PLA+", "PLA+ Pro Bone White") == "PLA+ Pro"
    assert bp.product_line("Overture", "PETG", "PETG Transparent Clear") == "PETG Transparent"
    assert bp.product_line("Numakers", "PLA+", "PLA+ Basic Magenta") == "PLA+ Basic"


def test_line_drops_a_repeated_brand_and_a_two_colour_suffix():
    assert bp.product_line("Sunlu", "PLA", "Sunlu PLA Matte Dual-Color Black+Red") == "PLA Matte Dual-Color"


def test_a_name_that_is_only_a_colour_falls_back_to_the_material():
    assert bp.product_line("Sunlu", "PLA", "White") == "PLA"


# ---- group: spools -> products ------------------------------------------------------------------------------------
def test_colours_of_one_product_group_together():
    spools = [_spool(1, "Overture", "PLA", "PLA Basic Blue"), _spool(2, "Overture", "PLA", "PLA Basic Light Gray"),
              _spool(3, "Overture", "PLA", "PLA Basic Light Gray"), _spool(4, "Overture", "PLA", "Matte PLA White")]
    products = bp.group_products(spools)
    assert sorted(products) == ["Overture Matte PLA", "Overture PLA Basic"]
    assert products["Overture PLA Basic"]["spools"] == 3


def test_archived_spools_are_ignored():
    products = bp.group_products([_spool(1, "Overture", "PLA", "PLA Basic Blue", archived=True)])
    assert products == {}


# ---- build: one product -> a preset or a skip reason --------------------------------------------------------------
def test_preset_is_a_full_standalone_preset(profiles):
    products = bp.group_products([_spool(1, "Overture", "PETG", "PETG Basic Red", bed=80, nozzle=230)])
    preset, why = bp.build_preset(products["Overture PETG Basic"], profiles)
    assert why == ""
    assert preset == {
        # flattened from Generic PETG -> @base -> fdm_filament_pet -> fdm_filament_common (the child wins)
        "fan_max_speed": ["40"],
        "filament_density": ["1.24"],
        "filament_type": ["PETG"],
        # ours: a root preset Studio's slot dialog and AMS sync can pick
        "compatible_printers": ["Bambu Lab P1S 0.4 nozzle"],
        "compatible_printers_condition": "",
        "filament_extruder_variant": ["Direct Drive Standard"],
        "filament_id": _pid("Overture PETG Basic"),
        "filament_settings_id": ["Overture PETG Basic @BBL P1S"],
        "filament_vendor": ["Overture"],
        "from": "User",
        "inherits": "",
        "name": "Overture PETG Basic @BBL P1S",
        "nozzle_temperature": ["230"],
        "nozzle_temperature_initial_layer": ["230"],
        "textured_plate_temp": ["80"],
        "textured_plate_temp_initial_layer": ["80"],
        "version": "2.9.0.93",
    }


def test_system_only_keys_are_not_copied(profiles):
    # type/setting_id/instantiation/description and the Generic GFL99 id belong to the system preset, not ours
    products = bp.group_products([_spool(1, "ANYCUBiC", "PLA+", "PLA+ Red", bed=55, nozzle=210)])
    preset, why = bp.build_preset(products["ANYCUBiC PLA+"], profiles)
    assert why == ""
    for key in ("type", "setting_id", "instantiation", "description", "base_id"):
        assert key not in preset
    assert preset["filament_id"] == _pid("ANYCUBiC PLA+") != "GFL99"


def test_pla_plus_gets_the_generic_pla_values(profiles):
    products = bp.group_products([_spool(1, "ANYCUBiC", "PLA+", "PLA+ Red", bed=55, nozzle=210)])
    preset, _ = bp.build_preset(products["ANYCUBiC PLA+"], profiles)
    assert preset["filament_flow_ratio"] == ["0.98"] and preset["filament_start_gcode"] == ["; pla start"]
    assert preset["filament_type"] == ["PLA"] and preset["nozzle_temperature_range_low"] == ["190"]
    assert preset["textured_plate_temp"] == ["55"] and preset["nozzle_temperature"] == ["210"]


def test_filament_id_is_studio_style_stable_and_per_product(profiles):
    # Studio's "Create filament" id: "P" + the first 7 hex of md5(the name before " @")
    products = bp.group_products([_spool(1, "Overture", "PLA", "PLA Basic Blue"),
                                  _spool(2, "Overture", "PLA", "Matte PLA White")])
    a, _ = bp.build_preset(products["Overture PLA Basic"], profiles)
    b, _ = bp.build_preset(products["Overture Matte PLA"], profiles)
    assert re.fullmatch(r"P[0-9a-f]{7}", a["filament_id"])
    assert a["filament_id"] == bp.build_preset(products["Overture PLA Basic"], profiles)[0]["filament_id"]
    assert a["filament_id"] != b["filament_id"]


def test_a_missing_base_profile_is_skipped(profiles):
    os.remove(os.path.join(profiles, "fdm_filament_pet.json"))
    products = bp.group_products([_spool(1, "Overture", "PETG", "PETG Basic Red", bed=80, nozzle=230)])
    assert bp.build_preset(products["Overture PETG Basic"], profiles) == (None, "base_profile_missing")


def test_an_inherits_loop_is_skipped(profiles):
    with open(os.path.join(profiles, "fdm_filament_common.json"), "w") as fh:
        json.dump({"name": "fdm_filament_common", "inherits": "Generic PETG"}, fh)
    products = bp.group_products([_spool(1, "Overture", "PETG", "PETG Basic Red", bed=80, nozzle=230)])
    assert bp.build_preset(products["Overture PETG Basic"], profiles) == (None, "base_profile_missing")


def test_missing_temp_is_skipped_not_guessed(profiles):
    products = bp.group_products([_spool(1, "Sunlu", "PLA", "PLA Meta Ice Blue", bed=None, nozzle=None)])
    assert bp.build_preset(products["Sunlu PLA Meta"], profiles) == (None, "missing_temps")


def test_colours_with_different_temps_are_skipped(profiles):
    products = bp.group_products([_spool(1, "Bambu-ish", "PLA", "PLA Basic Black", bed=60, nozzle=220),
                                  _spool(2, "Bambu-ish", "PLA", "PLA Basic Blue", bed=40, nozzle=220)])
    assert bp.build_preset(products["Bambu-ish PLA Basic"], profiles) == (None, "temps_differ")


def test_unmapped_material_is_skipped(profiles):
    products = bp.group_products([_spool(1, "Acme", "PA-CF", "PA-CF Black")])
    assert bp.build_preset(products["Acme PA-CF"], profiles) == (None, "material_unmapped")


def test_other_diameters_are_skipped(profiles):
    products = bp.group_products([_spool(1, "Acme", "PLA", "PLA Basic Black", dia=2.85)])
    assert bp.build_preset(products["Acme PLA Basic"], profiles) == (None, "not_1.75mm")


def test_bambu_lab_products_are_skipped(profiles):
    # Bambu Studio has system presets for them
    products = bp.group_products([_spool(1, "Bambu Lab", "PLA", "PLA Basic Black", bed=60, nozzle=220)])
    assert bp.build_preset(products["Bambu Lab PLA Basic"], profiles) == (None, "bambu_system_preset")


def test_silk_in_the_name_is_not_given_a_plain_base(profiles):
    # Spoolman material "PLA+" but the line is Silk: Bambu has its own silk base, so don't guess Generic PLA
    products = bp.group_products([_spool(1, "Sunlu", "PLA+", "Silk PLA+ Light Gold", bed=60, nozzle=215)])
    assert bp.build_preset(products["Sunlu Silk PLA+"], profiles) == (None, "material_unmapped")


# ---- write: never overwrite, never reuse an id --------------------------------------------------------------------
def test_write_refuses_an_existing_name(tmp_path, profiles):
    existing = tmp_path / "existing"
    existing.mkdir()
    (existing / "mine.json").write_text(json.dumps({"name": "Overture PLA Basic @BBL P1S", "from": "User"}))
    out = tmp_path / "out"
    spools = [_spool(1, "Overture", "PLA", "PLA Basic Blue"), _spool(2, "Inland", "PLA+", "PLA+ Pro Bone White")]
    report = bp.generate(spools, ["Overture PLA Basic", "Inland PLA+ Pro"], str(out), [str(existing)], profiles)
    assert report["written"] == ["Inland PLA+ Pro"]
    assert report["skipped"] == {"Overture PLA Basic": "preset_exists"}
    assert sorted(os.listdir(out)) == ["Inland PLA+ Pro @BBL P1S.json"]


def test_the_old_inherits_preset_does_not_block_the_new_one(tmp_path, profiles):
    # IN-1827's "Overture PLA Basic" (inherits Generic PLA) stays; the root preset has its own name
    existing = tmp_path / "existing"
    existing.mkdir()
    (existing / "Overture PLA Basic.json").write_text(json.dumps({"name": "Overture PLA Basic", "inherits": "x"}))
    report = bp.generate([_spool(1, "Overture", "PLA", "PLA Basic Blue")], ["Overture PLA Basic"],
                         str(tmp_path / "out"), [str(existing)], profiles)
    assert report["written"] == ["Overture PLA Basic"]


def test_an_existing_filament_id_is_not_reused(tmp_path, profiles):
    existing = tmp_path / "existing"
    existing.mkdir()
    (existing / "other.json").write_text(json.dumps({"name": "Something Else @BBL P1S",
                                                     "filament_id": _pid("Overture PLA Basic")}))
    report = bp.generate([_spool(1, "Overture", "PLA", "PLA Basic Blue")], ["Overture PLA Basic"],
                         str(tmp_path / "out"), [str(existing)], profiles)
    assert report == {"written": [], "skipped": {"Overture PLA Basic": "filament_id_clash"}}


def test_only_approved_products_are_written(tmp_path, profiles):
    spools = [_spool(1, "Overture", "PLA", "PLA Basic Blue"), _spool(2, "Inland", "PLA+", "PLA+ Pro Bone White")]
    out = tmp_path / "out"
    report = bp.generate(spools, ["Inland PLA+ Pro"], str(out), profiles_dir=profiles)
    assert report["written"] == ["Inland PLA+ Pro"]
    assert os.listdir(out) == ["Inland PLA+ Pro @BBL P1S.json"]


def test_an_approved_name_that_matches_no_product_is_reported(tmp_path, profiles):
    out = tmp_path / "out"
    report = bp.generate([_spool(1, "Overture", "PLA", "PLA Basic Blue")], ["Overture PLA Silk"], str(out),
                         profiles_dir=profiles)
    assert report["skipped"] == {"Overture PLA Silk": "no_such_product"} and os.listdir(out) == []


def test_a_file_already_in_the_output_folder_is_not_overwritten(tmp_path, profiles):
    out = tmp_path / "out"
    out.mkdir()
    (out / "Inland PLA+ Pro @BBL P1S.json").write_text("{}")
    report = bp.generate([_spool(2, "Inland", "PLA+", "PLA+ Pro Bone White")], ["Inland PLA+ Pro"], str(out),
                         profiles_dir=profiles)
    assert report["skipped"] == {"Inland PLA+ Pro": "preset_exists"}
    assert (out / "Inland PLA+ Pro @BBL P1S.json").read_text() == "{}"


def test_a_slash_in_the_name_becomes_a_dash(tmp_path, profiles):
    # Studio names a preset's file after it and turns "/" into "-" itself ("Create filament")
    out = tmp_path / "out"
    spools = [_spool(1, "3D-Fuel", "PLA+/Pro", "PLA+/Pro Basic LulzBot Green", bed=65, nozzle=220)]
    report = bp.generate(spools, ["3D-Fuel PLA+/Pro Basic"], str(out), profiles_dir=profiles)
    assert report["written"] == ["3D-Fuel PLA+/Pro Basic"]
    assert os.listdir(out) == ["3D-Fuel PLA+-Pro Basic @BBL P1S.json"]
    data = json.loads((out / "3D-Fuel PLA+-Pro Basic @BBL P1S.json").read_text())
    assert data["name"] == "3D-Fuel PLA+-Pro Basic @BBL P1S" and data["inherits"] == ""
    assert data["filament_id"] == _pid("3D-Fuel PLA+-Pro Basic")
