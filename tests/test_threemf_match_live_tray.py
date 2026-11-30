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
