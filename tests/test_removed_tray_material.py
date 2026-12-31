"""IN-2072: a tray the P1S reports after a spool is pulled out reads type "Empty" (and name "Empty", empty true, blank
ids), never a blank type. _build_slot_data read that placeholder as the slot's material, so the bound spool's
Spoolman material never stood in, the 3MF filament could not match the slot, and the pulled spool was charged its
whole remaining (3mf_depleted) and marked Empty (harness 15c / 15d). The placeholder type is dropped like the
#00000000 colour (IN-1497), so a removed tray takes the same Spoolman fallback a blank type does.

Run: python3 -m pytest tests/test_removed_tray_material.py -v
"""
import pytest

from filament_iq.threemf_parser import match_filaments_to_slots
from test_ams_print_usage_sync import _TestableUsageSync

SPOOL = 11


def _app(tray_state, type_, empty, color="#00000000", spoolman_material="PLA", spoolman_color="FFFFFF"):
    app = _TestableUsageSync(state_map={"input_text.ams_slot_1_spool_id": str(SPOOL)})
    entity = app._tray_entity_by_slot[1]
    sensor = f"{app.spoolman_sensor_prefix}{SPOOL}"
    app._state_map.update({
        entity: tray_state,
        f"{entity}::type": type_,
        f"{entity}::empty": empty,
        f"{entity}::color": color,
        f"{entity}::tag_uid": "",
        f"{sensor}::material": spoolman_material,
        f"{sensor}::color_hex": spoolman_color,
    })
    return app


@pytest.mark.parametrize("type_", ["Empty", "empty", " EMPTY "])
def test_a_removed_tray_takes_the_bound_spools_spoolman_material(type_):
    data = _app("Empty", type_, True)._build_slot_data()
    assert data[1]["material"] == "pla"
    assert data[1]["color_hex"] == "ffffff"
    assert data[1]["empty"] is True


def test_a_blank_type_on_an_empty_tray_still_takes_spoolman():
    assert _app("Empty", "", True)._build_slot_data()[1]["material"] == "pla"


def test_a_real_type_an_empty_tray_still_reports_is_kept():
    assert _app("Empty", "PETG", True)._build_slot_data()[1]["material"] == "petg"


def test_a_loaded_tray_keeps_its_own_type():
    data = _app("Bambu PLA Basic", "PLA", False, color="FFFFFFFF", spoolman_material="PETG")._build_slot_data()
    assert data[1]["material"] == "pla"


def test_empty_is_never_read_as_a_material_even_on_a_tray_that_reads_loaded():
    """Never seen on the P1S, but "Empty" names no material whatever the tray's other attributes say."""
    data = _app("Bambu PLA Basic", "Empty", False, color="FFFFFFFF")._build_slot_data()
    assert data[1]["material"] == "pla"


def test_the_removed_spools_slicer_grams_match_its_slot_not_the_live_one():
    """15c in small: the 3MF's white filament lands on the pulled spool's slot, blue on the live one."""
    app = _app("Empty", "Empty", True)
    slot1 = app._build_slot_data()[1]
    slots = {1: slot1, 3: {"color_hex": "0000ff", "material": "pla", "spool_id": 12, "lot_nr_color": "",
                           "empty": False}}
    fil = [{"index": 0, "used_g": 10.0, "color_hex": "ffffff", "material": "pla"},
           {"index": 1, "used_g": 20.0, "color_hex": "0000ff", "material": "pla"}]
    matches, unmatched = match_filaments_to_slots(fil, slots, trays_used={1, 3})
    assert sorted((m["slot"], m["used_g"]) for m in matches) == [(1, 10.0), (3, 20.0)]
    assert not unmatched
