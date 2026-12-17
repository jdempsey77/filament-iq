"""IN-1827: one Bambu Studio USER filament preset per PRODUCT (brand + material + line) from Spoolman.

Format follows a real user preset exported from Bambu Studio 2.9 (a hand-made "3D-Fuel PLA+": inherits Generic PLA,
sets textured_plate_temp + _initial_layer). Colour is per spool and never part of a preset. No guessing: a product
with a missing or disagreeing temp is skipped with a reason, and an existing preset name is never overwritten.
"""

import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "tools"))

import bambu_presets as bp  # noqa: E402


def _spool(sid, vendor, material, name, bed=60, nozzle=210, dia=1.75, archived=False):
    return {"id": sid, "archived": archived,
            "filament": {"id": sid * 10, "name": name, "material": material, "diameter": dia,
                         "vendor": {"name": vendor}, "settings_bed_temp": bed, "settings_extruder_temp": nozzle}}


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
def test_preset_matches_the_bambu_studio_user_format():
    products = bp.group_products([_spool(1, "Overture", "PETG", "PETG Basic Red", bed=80, nozzle=230)])
    preset, why = bp.build_preset(products["Overture PETG Basic"])
    assert why == ""
    assert preset == {
        "filament_extruder_variant": ["Direct Drive Standard"],
        "filament_settings_id": ["Overture PETG Basic"],
        "from": "User",
        "inherits": "Generic PETG",
        "name": "Overture PETG Basic",
        "nozzle_temperature": ["230"],
        "nozzle_temperature_initial_layer": ["230"],
        "textured_plate_temp": ["80"],
        "textured_plate_temp_initial_layer": ["80"],
        "version": "2.9.0.93",
    }


def test_pla_plus_inherits_generic_pla():
    products = bp.group_products([_spool(1, "ANYCUBiC", "PLA+", "PLA+ Red", bed=55, nozzle=210)])
    preset, why = bp.build_preset(products["ANYCUBiC PLA+"])
    assert why == "" and preset["inherits"] == "Generic PLA"


def test_missing_temp_is_skipped_not_guessed():
    products = bp.group_products([_spool(1, "Sunlu", "PLA", "PLA Meta Ice Blue", bed=None, nozzle=None)])
    assert bp.build_preset(products["Sunlu PLA Meta"]) == (None, "missing_temps")


def test_colours_with_different_temps_are_skipped():
    products = bp.group_products([_spool(1, "Bambu-ish", "PLA", "PLA Basic Black", bed=60, nozzle=220),
                                  _spool(2, "Bambu-ish", "PLA", "PLA Basic Blue", bed=40, nozzle=220)])
    assert bp.build_preset(products["Bambu-ish PLA Basic"]) == (None, "temps_differ")


def test_unmapped_material_is_skipped():
    products = bp.group_products([_spool(1, "Acme", "PA-CF", "PA-CF Black")])
    assert bp.build_preset(products["Acme PA-CF"]) == (None, "material_unmapped")


def test_other_diameters_are_skipped():
    products = bp.group_products([_spool(1, "Acme", "PLA", "PLA Basic Black", dia=2.85)])
    assert bp.build_preset(products["Acme PLA Basic"]) == (None, "not_1.75mm")


def test_bambu_lab_products_are_skipped():
    # Bambu Studio has system presets for them
    products = bp.group_products([_spool(1, "Bambu Lab", "PLA", "PLA Basic Black", bed=60, nozzle=220)])
    assert bp.build_preset(products["Bambu Lab PLA Basic"]) == (None, "bambu_system_preset")


# ---- write: never overwrite ---------------------------------------------------------------------------------------
def test_write_refuses_an_existing_name(tmp_path):
    existing = tmp_path / "existing"
    existing.mkdir()
    (existing / "mine.json").write_text(json.dumps({"name": "Overture PLA Basic", "from": "User"}))
    out = tmp_path / "out"
    spools = [_spool(1, "Overture", "PLA", "PLA Basic Blue"), _spool(2, "Inland", "PLA+", "PLA+ Pro Bone White")]
    report = bp.generate(spools, ["Overture PLA Basic", "Inland PLA+ Pro"], str(out), existing_dirs=[str(existing)])
    assert report["written"] == ["Inland PLA+ Pro"]
    assert report["skipped"] == {"Overture PLA Basic": "preset_exists"}
    assert sorted(os.listdir(out)) == ["Inland PLA+ Pro.json"]


def test_only_approved_products_are_written(tmp_path):
    spools = [_spool(1, "Overture", "PLA", "PLA Basic Blue"), _spool(2, "Inland", "PLA+", "PLA+ Pro Bone White")]
    report = bp.generate(spools, ["Inland PLA+ Pro"], str(tmp_path))
    assert report["written"] == ["Inland PLA+ Pro"]
    assert os.listdir(tmp_path) == ["Inland PLA+ Pro.json"]


def test_an_approved_name_that_matches_no_product_is_reported(tmp_path):
    report = bp.generate([_spool(1, "Overture", "PLA", "PLA Basic Blue")], ["Overture PLA Silk"], str(tmp_path))
    assert report["skipped"] == {"Overture PLA Silk": "no_such_product"} and os.listdir(tmp_path) == []


def test_a_file_already_in_the_output_folder_is_not_overwritten(tmp_path):
    (tmp_path / "Inland PLA+ Pro.json").write_text("{}")
    report = bp.generate([_spool(2, "Inland", "PLA+", "PLA+ Pro Bone White")], ["Inland PLA+ Pro"], str(tmp_path))
    assert report["skipped"] == {"Inland PLA+ Pro": "preset_exists"}
    assert (tmp_path / "Inland PLA+ Pro.json").read_text() == "{}"


def test_a_slash_in_the_name_is_safe_in_the_file_name(tmp_path):
    spools = [_spool(1, "3D-Fuel", "PLA+/Pro", "PLA+/Pro Basic LulzBot Green", bed=65, nozzle=220)]
    report = bp.generate(spools, ["3D-Fuel PLA+/Pro Basic"], str(tmp_path))
    assert report["written"] == ["3D-Fuel PLA+/Pro Basic"]
    assert os.listdir(tmp_path) == ["3D-Fuel PLA+-Pro Basic.json"]
    data = json.loads((tmp_path / "3D-Fuel PLA+-Pro Basic.json").read_text())
    assert data["name"] == "3D-Fuel PLA+/Pro Basic" and data["inherits"] == "Generic PLA"


def test_silk_in_the_name_is_not_given_a_plain_base():
    # Spoolman material "PLA+" but the line is Silk: Bambu has its own silk base, so don't guess Generic PLA
    products = bp.group_products([_spool(1, "Sunlu", "PLA+", "Silk PLA+ Light Gold", bed=60, nozzle=215)])
    assert bp.build_preset(products["Sunlu Silk PLA+"]) == (None, "material_unmapped")
