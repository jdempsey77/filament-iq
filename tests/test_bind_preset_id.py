"""IN-1828 part 2c: a non-RFID bind sets the tray to the spool's PRODUCT preset id (e.g. Pa702881) when Bambu Studio
has that preset (apps/filament_iq/studio_presets.json), so Studio's AMS sync shows the user preset, not Generic PLA.
Products without a known preset keep the generic id (GFL99), as before. The product name and id follow the preset
generator (tools/bambu_presets.py) exactly: one rule, in filament_iq.studio_preset."""

import json

import pytest

from filament_iq import studio_preset
from filament_iq.tray_profile import tray_profile
from test_ams_rfid_reconcile import FakeSpoolman, _EventTestReconcile, _spoolman_spool
from test_bind_sets_tray import NEW, TRAY, ZERO_TAG, _logged, _poll, _sets, _tray_now

FUEL = {"name": "PLA+/Pro Basic Yellow", "material": "PLA+/Pro", "vendor": {"name": "3D-Fuel"}, "color_hex": "C5C912"}
PRESET = dict(ZERO_TAG, type="PLA", color="#C5C912FF", name="3D-Fuel PLA+-Pro Basic @BBL P1S", filament_id="Pa702881")


@pytest.fixture(autouse=True)
def fresh_cache():
    studio_preset.known.cache_clear()
    yield
    studio_preset.known.cache_clear()


def _app(tray_attrs=NEW, filament=None):
    spool = _spoolman_spool(152, "PLA+/Pro", "C5C912", "3D-Fuel", 1000, "Shelf")
    spool["filament"].update(filament or FUEL)
    sm = {TRAY: {"state": "loaded", "attributes": dict(tray_attrs)},
          "input_boolean.filament_iq_print_active": "off",
          "input_text.ams_slot_1_spool_id": "152"}
    r = _EventTestReconcile(FakeSpoolman([spool], [{"id": 15200, "color_hex": "C5C912"}]), sm)
    r._print_active_entity = "input_boolean.filament_iq_print_active"
    r._alerts = []
    r.fiq_notify = lambda title, message, **kw: r._alerts.append((title, message, kw))
    return r


# ---- the product rule ----------------------------------------------------------------------------------------

@pytest.mark.parametrize("filament,product", [
    (FUEL, "3D-Fuel PLA+/Pro Basic"),
    ({"name": "3D-Fuel PLA+/Pro Basic", "material": "PLA+", "vendor": {"name": "3D-Fuel"}}, "3D-Fuel PLA+/Pro Basic"),
    ({"name": "PLA Basic Light Gray", "material": "PLA", "vendor": {"name": "Overture"}}, "Overture PLA Basic"),
    ({"name": "White", "material": "PLA", "vendor": {"name": "Sunlu"}}, "Sunlu PLA"),
    ({"name": "PLA", "material": "PLA", "vendor": None}, "PLA"),
])
def test_product_name_matches_the_generator(filament, product):
    assert studio_preset.product_name(filament) == product


def test_preset_id_is_studios_create_filament_rule():
    assert studio_preset.filament_id(studio_preset.preset_name("3D-Fuel PLA+/Pro Basic")) == "Pa702881"


def test_the_shipped_list_is_consistent():
    """Every entry in studio_presets.json is the id the generator gives that product, so the bind and Studio agree."""
    with open(studio_preset.KNOWN_FILE) as fh:
        shipped = json.load(fh)["products"]
    assert shipped, "the list ships with at least the proven 3D-Fuel preset"
    for product, pid in shipped.items():
        assert pid == studio_preset.filament_id(studio_preset.preset_name(product)), product
    assert studio_preset.known() == shipped


def _write(tmp_path, body):
    p = tmp_path / "studio_presets.json"
    p.write_text(body if isinstance(body, str) else json.dumps(body))
    return str(p)


def test_known_drops_entries_that_disagree_with_the_rule(tmp_path):
    path = _write(tmp_path, {"products": {"3D-Fuel PLA+/Pro Basic": "Pa702881", "Overture PLA Basic": "P0000000",
                                          "Bad": "GFL99", "Num": 5, "": "Pa702881"}})
    assert studio_preset.known(path) == {"3D-Fuel PLA+/Pro Basic": "Pa702881"}


@pytest.mark.parametrize("body", ["not json", "[]", '{"products": []}', "{}"])
def test_a_broken_list_means_no_presets(tmp_path, body):
    assert studio_preset.known(_write(tmp_path, body)) == {}


def test_a_missing_list_means_no_presets(tmp_path):
    assert studio_preset.known(str(tmp_path / "nope.json")) == {}


def test_preset_id_for_a_known_and_an_unknown_product(tmp_path):
    path = _write(tmp_path, {"products": {"3D-Fuel PLA+/Pro Basic": "Pa702881"}})
    assert studio_preset.preset_id_for(FUEL, path) == "Pa702881"
    other = {"name": "PLA Basic Black", "material": "PLA", "vendor": {"name": "Overture"}}
    assert studio_preset.preset_id_for(other, path) == ""
    assert studio_preset.preset_id_for(None, path) == ""


# ---- tray_profile with a preset id ------------------------------------------------------------------------------

def test_tray_profile_uses_the_preset_id():
    fields, why = tray_profile("PLA+/Pro", "C5C912", "", preset_id="Pa702881")
    assert why == "" and fields == {"tray_info_idx": "Pa702881", "tray_type": "PLA", "tray_color": "C5C912FF",
                                    "nozzle_temp_min": 190, "nozzle_temp_max": 240}


@pytest.mark.parametrize("material,why", [("PLA-CF", "material_composite"), ("Silk PLA", "material_unmapped"),
                                          ("", "no_material")])
def test_a_preset_id_never_overrides_a_skip(material, why):
    assert tray_profile(material, "C5C912", "", preset_id="Pa702881") == (None, why)


@pytest.mark.parametrize("bad", ["GFL99", "P123", "Pz702881", "pa702881 ", None])
def test_tray_profile_ignores_a_malformed_preset_id(bad):
    fields, _ = tray_profile("PLA", "C5C912", "", preset_id=bad)
    assert fields["tray_info_idx"] == "GFL99"


# ---- the bind ---------------------------------------------------------------------------------------------------

def test_bind_of_a_known_product_sets_its_preset_id():
    r = _app()                                        # tray shows Generic PLA (GFL99) in the spool's colour
    r._on_slot_assigned("e", {"slot": 1, "spool_id": 152, "sync_color_hex": "auto"}, {})
    assert [c["tray_info_idx"] for c in _sets(r)] == ["Pa702881"]
    _tray_now(r, PRESET)
    _poll(r)
    assert _logged(r, "SET_TRAY_CONFIRMED slot=1 spool_id=152")


def test_a_generic_tray_of_a_known_product_is_not_already_set():
    """Same type and colour used to mean already set; with a known preset only the preset id does."""
    r = _app(tray_attrs=NEW)
    r._on_slot_assigned("e", {"slot": 1, "spool_id": 152, "sync_color_hex": "auto"}, {})
    assert _sets(r) and not _logged(r, "reason=already_set")


def test_a_tray_already_on_the_preset_finishes_at_once():
    r = _app(tray_attrs=PRESET)
    r._on_slot_assigned("e", {"slot": 1, "spool_id": 152, "sync_color_hex": "auto"}, {})
    assert _sets(r) == [] and _logged(r, "SET_TRAY_SKIPPED slot=1 spool_id=152 reason=already_set")


def test_unknown_product_keeps_the_generic_id():
    # Insignia PLA Matte: no temps in Spoolman, so no preset was made or imported
    other = {"name": "PLA Matte Yellow", "material": "PLA", "vendor": {"name": "Insignia"}, "color_hex": "C5C912"}
    r = _app(tray_attrs=dict(NEW, color="#FFFFFFFF"), filament=other)
    r._on_slot_assigned("e", {"slot": 1, "spool_id": 152, "sync_color_hex": "auto"}, {})
    assert [c["tray_info_idx"] for c in _sets(r)] == ["GFL99"]


# ---- the imported set (IN-1828: 3D-Fuel 12-17, the other 11 on 12-18, "There are 11 configs imported") ----------

IMPORTED = {
    "3D-Fuel PLA+/Pro Basic": "Pa702881", "ANYCUBiC PLA+": "P37fb761", "Inland PLA+ Pro": "P0d0c633",
    "Insignia PLA Basic": "Pdb89ca7", "Marswork PLA Basic": "P9cea1cd", "Numakers PLA+ Basic": "P3f26338",
    "Overture Matte PLA": "P366931c", "Overture PETG Basic": "Pf61f0ac", "Overture PETG Transparent": "P00dc07c",
    "Overture PLA Basic": "Pfe2cb59", "Sunlu PLA": "Pce65eeb", "Sunlu PLA Matte Dual-Color": "P858e7f2",
}


def test_the_list_is_every_imported_preset():
    assert studio_preset.known() == IMPORTED


def test_bind_of_an_overture_petg_spool_sets_its_preset():
    petg = {"name": "PETG Basic Black", "material": "PETG", "vendor": {"name": "Overture"}, "color_hex": "C5C912"}
    r = _app(tray_attrs=dict(NEW, type="PETG", filament_id="GFG99"), filament=petg)
    r._on_slot_assigned("e", {"slot": 1, "spool_id": 152, "sync_color_hex": "auto"}, {})
    assert [(c["tray_info_idx"], c["tray_type"]) for c in _sets(r)] == [("Pf61f0ac", "PETG")]
