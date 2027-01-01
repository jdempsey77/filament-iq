"""IN-2092: one spool must not be bound to two loaded AMS slots.

A Bambu spool has two RFID tags (one per side) and one tray_uuid. When the spool is read in a new slot while the
old slot's tray still reports it loaded (never emptied), the RFID path bound the new slot too, and both slots showed
OK on the same spool with conflict=0. Now, when another loaded tray reads the same tray_uuid, the printer reports one
spool in two slots: the slot is a CONFLICT, nothing is written for it, and a conflict notice goes out. The trays
decide, not the helpers: a helper left stale by a swap is no conflict.
All tags, tray_uuids and ids below are invented.
"""
import pytest

from test_ams_rfid_reconcile import FakeSpoolman, TestableReconcile, _spool, _tray_entity

UUID = "0123456789ABCDEF0123456789ABCDEF"
TAG_A, TAG_B, TAG_C = "A1B2C3D400000100", "E5F6A7B800000100", "C0FFEE0000000100"
ARGS = {"printer_serial": "your_printer_serial", "spoolman_url": "http://192.0.2.1:7912", "enabled": True,
        "nonrfid_enabled_entity": "input_boolean.filament_iq_nonrfid_enabled"}
FILAMENTS = [{"id": 1, "name": "Bambu PLA Basic", "material": "PLA", "color_hex": "ff0000",
              "vendor": {"name": "Bambu Lab"}, "external_id": "bambu"}]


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
    return _spool(501, rfid_tag_uid=TAG_A, location="AMS1_Slot2", lot_nr=UUID, **k)


OTHER_UUID = "99999999999999999999999999999999"
NEW_UUID = "88888888888888888888888888888888"   # a tray_uuid no spool is enrolled under


def _conflict_in_slot_3(r):
    return (_last(r, "input_text.ams_slot_3_spool_id") in (None, "0", "502")
            and _last(r, "input_text.ams_slot_3_status") == "CONFLICT: SPOOL_IN_OTHER_SLOT"
            and r._last_summary["conflict"] >= 1)


@pytest.mark.parametrize("trays, helpers, spools", [
    # known binding: slot 3's tray_uuid is spool 501's lot_nr (the case seen on 2027-01-01)
    ({2: _tray(TAG_A), 3: _tray(TAG_B)}, {2: 501}, [_spool501()]),
    # expected autofix: slot 3 still expects its old spool
    ({2: _tray(TAG_A), 3: _tray(TAG_B)}, {2: 501, 3: 502}, [_spool501(), _spool(502, location="AMS1_Slot3")]),
    # shelf tiebreak: two spools share the lot and the one in slot 2 wins
    ({2: _tray(TAG_A), 3: _tray(TAG_B)}, {2: 501},
     [_spool501(remaining_weight=180), _spool(504, location="Shelf", lot_nr=UUID, remaining_weight=500)]),
])
@pytest.mark.parametrize("status_only", [False, True])   # True: the 10-minute safety poll holds it too
def test_every_rfid_bind_path_refuses_a_spool_loaded_in_another_slot(monkeypatch, trays, helpers, spools,
                                                                     status_only):
    told = []
    monkeypatch.setattr(TestableReconcile, "_notify_conflict", lambda self, *a: told.append(a))
    r, sm = _run(trays, helpers, spools, status_only)
    assert _conflict_in_slot_3(r)
    shown = [w.get("value") for w in r._helper_writes if w.get("entity_id") == "input_text.ams_slot_3_presentation_state"]
    assert shown[:1] == ["CONFLICT_SPOOL_IN_OTHER_SLOT"]   # (the fake keeps no writes, so its end sweep re-reads "")
    assert told and told[-1][0] == 3 and told[-1][3] == [501] and told[-1][4] == "SPOOL_IN_OTHER_SLOT (slot 2 reads it too)"
    assert not [p for p in sm.patches if p["path"].endswith("/501")]    # no location, lot_nr or any other write


def test_the_same_spool_read_in_a_second_loaded_slot_is_a_conflict_not_a_bind():
    r, sm = _run({2: _tray(TAG_A), 3: _tray(TAG_B)}, {2: 501}, [_spool501()])
    assert _last(r, "input_text.ams_slot_3_spool_id") in (None, "0")           # slot 3 not bound to 501
    assert str(_last(r, "input_text.ams_slot_3_status") or "").startswith("CONFLICT")
    assert [c for c in r._last_summary["conflicts_detected"] if c["slot"] == 3 and c["reason"] == "SPOOL_IN_OTHER_SLOT"]
    assert not [p for p in sm.patches if p["path"].endswith("/501") and "AMS1_Slot3" in str(p["payload"])]
    assert _last(r, "input_text.ams_slot_2_spool_id") in (None, "501")         # slot 2 keeps its binding


def test_a_spool_moved_from_an_emptied_slot_still_binds():
    r, _ = _run({3: _tray(TAG_B)}, {2: 501}, [_spool501()])                    # slot 2's tray reports empty
    assert _last(r, "input_text.ams_slot_3_spool_id") == "501"
    assert not str(_last(r, "input_text.ams_slot_3_status") or "").startswith("CONFLICT")


def test_a_different_spool_in_the_other_slot_is_no_conflict():
    other = _spool(503, rfid_tag_uid=TAG_C, location="AMS1_Slot2", lot_nr="FEDCBA9876543210FEDCBA9876543210")
    r, _ = _run({2: _tray(TAG_C, "FEDCBA9876543210FEDCBA9876543210"), 3: _tray(TAG_B)}, {2: 503},
                [_spool501(), other])
    assert _last(r, "input_text.ams_slot_3_spool_id") == "501"


def test_two_slots_already_bound_to_one_spool_both_report_the_conflict_and_nothing_is_written():
    r, sm = _run({2: _tray(TAG_A), 3: _tray(TAG_B)}, {2: 501, 3: 501}, [_spool501()])   # the live state on 01-01
    for slot in (2, 3):
        assert _last(r, f"input_text.ams_slot_{slot}_status") == "CONFLICT: SPOOL_IN_OTHER_SLOT"
        assert _last(r, f"input_text.ams_slot_{slot}_spool_id") in (None, "501")      # neither binding is rewritten
    assert not [p for p in sm.patches if p["path"].endswith("/501")]


def test_spools_swapped_with_stale_helpers_bind_where_the_trays_say_no_conflict():
    # slot 2's helper still says 501, but its tray now reads spool 503; slot 3 reads 501 (a swap during a print)
    other = _spool(503, rfid_tag_uid=TAG_C, location="AMS1_Slot3", lot_nr=OTHER_UUID)
    r, _ = _run({2: _tray(TAG_C, OTHER_UUID), 3: _tray(TAG_B)}, {2: 501, 3: 503}, [_spool501(), other])
    assert _last(r, "input_text.ams_slot_2_spool_id") == "503" and _last(r, "input_text.ams_slot_3_spool_id") == "501"
    assert r._last_summary["conflict"] == 0


def test_unbinding_the_stale_slot_does_not_rebind_it_while_both_trays_read_the_spool():
    # both helpers cleared by hand, the printer still reads the spool in both: neither slot takes it
    r, sm = _run({2: _tray(TAG_A), 3: _tray(TAG_B)}, {}, [_spool501()])
    for slot in (2, 3):
        assert _last(r, f"input_text.ams_slot_{slot}_status") == "CONFLICT: SPOOL_IN_OTHER_SLOT"
        assert _last(r, f"input_text.ams_slot_{slot}_spool_id") in (None, "0")
    assert not [p for p in sm.patches if p["path"].endswith("/501")]


def test_signature_fallback_refuses_when_the_stale_slot_is_the_higher_one():
    # the spool moved 3 -> 2 (slot 3 still reads it), and it is enrolled only by its type|filament|colour signature
    spool = _spool(501, location="AMS1_Slot3", lot_nr="pla|bambu|ff0000")
    r, sm = _run({2: _tray(TAG_A, NEW_UUID), 3: _tray(TAG_B, NEW_UUID)}, {3: 501}, [spool])
    assert _last(r, "input_text.ams_slot_2_status") == "CONFLICT: SPOOL_IN_OTHER_SLOT"
    assert _last(r, "input_text.ams_slot_2_spool_id") in (None, "0")
    assert not [p for p in sm.patches if p["path"].endswith("/501")]       # no lot_nr enrolment either


def test_an_empty_tray_still_carrying_the_old_tray_uuid_is_no_conflict():
    emptied = {"state": "empty", "attributes": dict(_tray(TAG_A)["attributes"], type="Empty")}   # stale attributes
    r, _ = _run({2: emptied, 3: _tray(TAG_B)}, {2: 501}, [_spool501()])
    assert _last(r, "input_text.ams_slot_3_spool_id") == "501" and r._last_summary["conflict"] == 0
