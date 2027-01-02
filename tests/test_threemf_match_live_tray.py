"""IN-1497: after a run-out and auto-switch, two trays hold the same filament. The 3MF match must land on the live
tray (the runout split then charges the empty one its share), never on the tray that ran out."""

from filament_iq.threemf_parser import match_filaments_to_slots

FIL = [{"index": 0, "used_g": 100.0, "color_hex": "000000", "material": "PLA"}]


def _slot(spool_id, color="000000", empty=False):
    return {"color_hex": color, "material": "PLA", "spool_id": spool_id, "lot_nr_color": "", "empty": empty}


def test_an_exact_colour_match_goes_to_the_live_tray_not_the_one_that_ran_out():
    matches, unmatched = match_filaments_to_slots(FIL, {3: _slot(20, empty=True), 4: _slot(21)}, trays_used={3, 4})
    assert [(m["slot"], m["spool_id"]) for m in matches] == [(4, 21)] and not unmatched


def test_a_close_colour_match_goes_to_the_live_tray_too():
    slots = {3: _slot(20, "0A0A0A", empty=True), 4: _slot(21, "0A0A0A")}
    matches, _ = match_filaments_to_slots(FIL, slots, trays_used={3, 4})
    assert [m["slot"] for m in matches] == [4]


def test_with_no_run_out_the_lower_slot_still_wins_a_tie():
    matches, _ = match_filaments_to_slots(FIL, {3: _slot(20), 4: _slot(21)}, trays_used={3, 4})
    assert [m["slot"] for m in matches] == [3]


# IN-2096: the tray that ran out matches the 3MF exactly, the live twin only closely. Liveness still wins (IN-1535).
def test_a_live_close_tray_beats_an_exact_colour_on_the_tray_that_ran_out():
    slots = {3: _slot(20, "000000", empty=True), 4: _slot(21, "0A0A0A")}
    matches, _ = match_filaments_to_slots(FIL, slots, trays_used={3, 4})
    assert [(m["slot"], m["method"].split("(")[0]) for m in matches] == [(4, "close_color_material")]


def test_the_tray_that_ran_out_still_matches_exactly_when_no_live_tray_is_close():
    slots = {3: _slot(20, "000000", empty=True), 4: _slot(21, "FFFFFF")}
    matches, _ = match_filaments_to_slots(FIL, slots, trays_used={3, 4})
    assert [(m["slot"], m["method"]) for m in matches] == [(3, "exact_color_material")]


def test_a_live_close_tray_of_another_material_doesnt_count():
    slots = {3: _slot(20, "000000", empty=True), 4: dict(_slot(21, "0A0A0A"), material="PETG")}
    matches, _ = match_filaments_to_slots(FIL, slots, trays_used={3, 4})
    assert [(m["slot"], m["method"]) for m in matches] == [(3, "exact_color_material")]


def test_a_live_close_tray_already_taken_by_another_filament_doesnt_count():
    fils = [{"index": 0, "used_g": 40.0, "color_hex": "0A0A0A", "material": "PLA"}, FIL[0] | {"index": 1}]
    slots = {3: _slot(20, "000000", empty=True), 4: _slot(21, "0A0A0A")}
    matches, _ = match_filaments_to_slots(fils, slots, trays_used={3, 4})
    assert [(m["filament_index"], m["slot"], m["method"]) for m in matches] == [
        (0, 4, "exact_color_material"), (1, 3, "exact_color_material")]


def test_a_live_exact_tray_still_beats_a_live_close_one():
    slots = {3: _slot(20, "0A0A0A"), 4: _slot(21, "000000")}
    matches, _ = match_filaments_to_slots(FIL, slots, trays_used={3, 4})
    assert [(m["slot"], m["method"]) for m in matches] == [(4, "exact_color_material")]


def test_a_live_tray_that_is_another_filament_s_exact_match_doesnt_count_either_order():
    a = {"index": 0, "used_g": 60.0, "color_hex": "000000", "material": "PLA"}
    b = {"index": 1, "used_g": 40.0, "color_hex": "0A0A0A", "material": "PLA"}
    slots = {3: _slot(20, "000000", empty=True), 4: _slot(21, "0A0A0A")}
    for fils in ([a, b], [b, a]):
        matches, _ = match_filaments_to_slots(fils, slots, trays_used={3, 4})
        assert sorted((m["filament_index"], m["slot"], m["method"]) for m in matches) == [
            (0, 3, "exact_color_material"), (1, 4, "exact_color_material")]


def test_with_trays_used_unknown_the_tray_that_ran_out_keeps_its_exact_match():
    """After a restart trays_used is None: a live close tray may be one the print never used, so it can't take over."""
    slots = {3: _slot(20, "000000", empty=True), 4: _slot(21, "0A0A0A")}
    matches, _ = match_filaments_to_slots(FIL, slots, trays_used=None)
    assert [(m["slot"], m["method"]) for m in matches] == [(3, "exact_color_material")]


def test_a_filament_the_print_didnt_use_doesnt_hold_a_live_tray_back():
    fils = [FIL[0], {"index": 1, "used_g": 0.0, "color_hex": "0A0A0A", "material": "PLA"}]
    slots = {3: _slot(20, "000000", empty=True), 4: _slot(21, "0A0A0A")}
    matches, _ = match_filaments_to_slots(fils, slots, trays_used={3, 4})
    assert [(m["filament_index"], m["slot"]) for m in matches] == [(0, 4)]
