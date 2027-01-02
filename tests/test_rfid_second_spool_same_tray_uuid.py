"""IN-2092: a new spool that shares another loaded spool's tray_uuid is a second spool, not that spool.

Two real Bambu spools can share one tray_uuid (the same batch). On 2027-01-01 a full spool went into slot 3 with a new
tag and the tray_uuid of the spool already loaded in slot 2; the RFID path bound slot 3 to slot 2's spool, and when
that spool ran out both slots were blocked. The tag tells the two apart: when the spool's own tag is loaded in another
slot right now (that slot's helper is the spool and its tray reads the same tray_uuid under a different tag), this slot
is left unbound for enroll and nothing is written to the spool. The same tag in both slots is one chip read twice and
is left as it was. All tags, tray_uuids and ids below are invented.
"""
import pytest

from apps.filament_iq.slot_presentation import NEEDS_BIND_NEW_RFID, classify_slot_presentation
from test_ams_rfid_reconcile import FakeSpoolman, TestableReconcile, _spool, _tray_entity

UUID = "0123456789ABCDEF0123456789ABCDEF"
TAG_A, TAG_B = "A1B2C3D400000100", "E5F6A7B800000100"
ARGS = {"printer_serial": "your_printer_serial", "spoolman_url": "http://192.0.2.1:7912", "enabled": True,
        "nonrfid_enabled_entity": "input_boolean.filament_iq_nonrfid_enabled"}
FILAMENTS = [{"id": 1, "name": "Bambu PLA Basic", "material": "PLA", "color_hex": "ff0000",
              "vendor": {"name": "Bambu Lab"}, "external_id": "bambu"}]
SECOND = "UNBOUND_SECOND_SPOOL_SAME_TRAY_UUID"


def _tray(tag, uuid=UUID):
    return {"state": "valid", "attributes": {"tag_uid": tag, "tray_uuid": uuid, "type": "PLA", "color": "ff0000",
                                             "name": "Bambu PLA Basic", "filament_id": "bambu", "tray_weight": 1000,
                                             "remain": 50}}


def _run(trays, helpers, spools, status_only=False):
    """trays: {slot: tray state}; helpers: {slot: spool id}. Returns (reconcile, spoolman)."""
    state = {"input_boolean.filament_iq_nonrfid_enabled": "on"}
    for slot in range(1, 7):
        ent = _tray_entity(slot)
        tray = trays.get(slot, {"state": "empty", "attributes": {"tag_uid": "", "tray_uuid": "", "type": "Empty"}})
        state[ent], state[f"{ent}::all"] = tray, tray
        for k, v in tray["attributes"].items():
            state[f"{ent}::{k}"] = v
        sid = str(helpers.get(slot, 0))
        state[f"input_text.ams_slot_{slot}_spool_id"] = sid
        state[f"input_text.ams_slot_{slot}_expected_spool_id"] = sid
        state[f"input_text.ams_slot_{slot}_tray_signature"] = UUID if helpers.get(slot) else ""
        state[f"input_text.ams_slot_{slot}_presentation_state"] = ""
    sm = FakeSpoolman(spools, FILAMENTS)
    r = TestableReconcile(sm, state, args=ARGS)
    r._active_run = {"reason": "test", "writes": [], "decisions": [], "no_write_paths": [], "conflicts": [],
                     "unknown_tags": [], "auto_registers": []}
    r._run_reconcile("safety_poll" if status_only else "test", status_only=status_only)
    return r, sm


def _last(r, entity):
    vals = [w.get("value") for w in r._helper_writes if w.get("entity_id") == entity]
    return vals[-1] if vals else None


def _spool501(**k):
    return _spool(501, location="AMS1_Slot2", lot_nr=UUID, **k)


def _left_for_enroll(r, sm):
    return (_last(r, "input_text.ams_slot_3_spool_id") in (None, "0")
            and _last(r, "input_text.ams_slot_3_unbound_reason") == SECOND
            and _last(r, "input_text.ams_slot_3_status") == "NEEDS_MANUAL_BIND"
            and not [p for p in sm.patches if p["path"].endswith("/501")]
            and _last(r, "input_text.ams_slot_2_spool_id") in (None, "501"))


@pytest.mark.parametrize("helpers, spools", [
    ({2: 501}, [_spool501()]),                                                          # known binding (01-01)
    ({2: 501, 3: 502}, [_spool501(), _spool(502, location="AMS1_Slot3")]),              # expected autofix
])
@pytest.mark.parametrize("status_only", [False, True])   # True: the safety poll holds it too
def test_a_new_tag_on_a_tray_uuid_whose_spool_is_loaded_elsewhere_is_left_for_enroll(helpers, spools, status_only):
    r, sm = _run({2: _tray(TAG_A), 3: _tray(TAG_B)}, helpers, spools, status_only)
    assert _left_for_enroll(r, sm)
    shown = [w.get("value") for w in r._helper_writes if w.get("entity_id") == "input_text.ams_slot_3_presentation_state"]
    assert shown[:1] == [NEEDS_BIND_NEW_RFID]
    assert r._last_summary["conflict"] == 0


def test_the_spool_in_the_other_slot_is_passed_over_for_the_other_spool_of_the_batch():
    spools = [_spool501(remaining_weight=180), _spool(504, location="Shelf", lot_nr=UUID, remaining_weight=500)]
    r, sm = _run({2: _tray(TAG_A), 3: _tray(TAG_B)}, {2: 501}, spools)
    assert _last(r, "input_text.ams_slot_3_spool_id") == "504"
    assert not [p for p in sm.patches if p["path"].endswith("/501")]


def test_the_same_tag_in_two_slots_is_one_chip_and_binds_as_before():
    r, _ = _run({2: _tray(TAG_A), 3: _tray(TAG_A)}, {2: 501}, [_spool501()])
    assert _last(r, "input_text.ams_slot_3_unbound_reason") != SECOND
    assert _last(r, "input_text.ams_slot_3_spool_id") == "501"


def test_the_other_side_of_a_spool_moved_from_an_emptied_slot_still_binds():
    r, _ = _run({3: _tray(TAG_B)}, {2: 501}, [_spool501()])
    assert _last(r, "input_text.ams_slot_3_spool_id") == "501"


def test_a_slot_already_holding_the_spool_keeps_it():
    r, _ = _run({2: _tray(TAG_A), 3: _tray(TAG_B)}, {2: 501, 3: 501}, [_spool501()])
    assert _last(r, "input_text.ams_slot_3_unbound_reason") != SECOND
    assert _last(r, "input_text.ams_slot_3_spool_id") in (None, "501")


def test_another_slot_reading_the_tray_uuid_without_holding_the_spool_changes_nothing():
    r, _ = _run({2: _tray(TAG_A), 3: _tray(TAG_B)}, {}, [_spool501()])
    assert _last(r, "input_text.ams_slot_3_unbound_reason") != SECOND


def test_the_reason_shows_as_a_new_rfid_spool_to_enroll():
    assert classify_slot_presentation(SECOND, "NEEDS_MANUAL_BIND") == NEEDS_BIND_NEW_RFID


def test_a_stale_helper_on_a_slot_now_reading_another_spool_does_not_block_the_move():
    other = _spool(503, location="Shelf", lot_nr="FEDCBA9876543210FEDCBA9876543210")
    r, _ = _run({2: _tray("C0FFEE0000000100", "FEDCBA9876543210FEDCBA9876543210"), 3: _tray(TAG_B)}, {2: 501},
                [_spool501(), other])
    assert _last(r, "input_text.ams_slot_3_unbound_reason") != SECOND
    assert _last(r, "input_text.ams_slot_3_spool_id") == "501"


def test_an_emptied_tray_still_carrying_the_old_tag_does_not_block_the_move():
    emptied = {"state": "empty", "attributes": dict(_tray(TAG_A)["attributes"], type="Empty")}   # stale attributes
    r, _ = _run({2: emptied, 3: _tray(TAG_B)}, {2: 501}, [_spool501()])
    assert _last(r, "input_text.ams_slot_3_unbound_reason") != SECOND
    assert _last(r, "input_text.ams_slot_3_spool_id") == "501"
