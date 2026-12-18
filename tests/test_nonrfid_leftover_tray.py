"""IN-1848: a non-RFID tray keeps the filament last set on it when the spool is swapped (the P1S can't see a spool
without a tag). So after the slot goes empty or is unbound, the tray still shows the OLD spool's type, id and colour:
that is leftover, not evidence. Live 12-18, slot 4: spool 152 out (to Shelf), red spool 130 in, tray still
pla|Pa702881|c5c912 -> reconcile bound 152 again from the Shelf (17:58), and again 4 s after Jerry's unbind (18:00).

Rule: while the tray still shows the signature of the spool that just left the slot, nothing is auto-matched or
enrolled; the slot asks for a manual bind. A tray that changes (the bind sets it, IN-1826) matches as before."""

import datetime

import pytest

import test_ams_rfid_reconcile as h
from filament_iq.ams_rfid_reconcile import (SLOT_UNBIND_EVENT, STATUS_NEEDS_MANUAL_BIND, STATUS_OK_NONRFID,
                                            UNBOUND_NONRFID_LEFTOVER_TRAY)

SLOT = 4
PRINT_ACTIVE = "input_boolean.filament_iq_print_active"
YELLOW = h._nonrfid_attrs_standalone(name="PLA", filament_id="Pa702881", tray_type="PLA", color="c5c912")
RED = h._nonrfid_attrs_standalone(name="PLA", filament_id="Pa702881", tray_type="PLA", color="d02020")


def _spools(loc152="AMS1_Slot4"):
    return [
        h._spool(152, location=loc152, color_hex="c5c912", vendor_name="3D-Fuel", name="3D-Fuel PLA+/Pro Basic",
                 lot_nr="pla|pa702881|c5c912"),
        h._spool(130, location="Shelf", color_hex="d02020", vendor_name="3D-Fuel", name="3D-Fuel PLA+/Pro Basic"),
    ]


def _app(attrs, helper, spools=None, state="valid", status=""):
    sm = h._nonrfid_state_map_standalone(SLOT, dict(attrs, _state=state), helper_spool_id=helper,
                                         expected_spool_id=helper, status=status)
    sm[PRINT_ACTIVE] = {"state": "off", "attributes": {},
                        "last_changed": (datetime.datetime.now(datetime.timezone.utc)
                                         - datetime.timedelta(hours=1)).isoformat()}
    sm["input_boolean.filament_iq_enabled"] = "on"
    r = h.TestableReconcile(h.FakeSpoolman(spools or _spools(), []), sm, args=h._DEFAULT_ARGS)
    r._print_active_entity = PRINT_ACTIVE
    r.fire_event = lambda *a, **k: None
    r.set_state = lambda *a, **k: None
    return r


def _tray(r, attrs, state="valid", helper=None):
    ent = h._tray_entity(SLOT)
    for k in (ent, f"{ent}::all"):
        r._state_map[k] = {"attributes": dict(attrs, _state=state), "state": state}
    if helper is not None:
        r._state_map[f"input_text.ams_slot_{SLOT}_spool_id"] = str(helper)
        r._state_map[f"input_text.ams_slot_{SLOT}_expected_spool_id"] = str(helper)


def _writes(r, suffix, since=0):
    return [w.get("value") for w in r._helper_writes[since:] if w.get("entity_id") == f"input_text.ams_slot_{SLOT}_{suffix}"]


def _lot_patches(r, sid):
    return [p for p in r._spoolman.patches if p["path"] == f"/api/v1/spool/{sid}" and "lot_nr" in (p["payload"] or {})]


def test_empty_then_loaded_with_the_old_tray_signature_binds_nothing():
    r = _app(YELLOW, helper=152, state="empty")
    r._run_reconcile("test")                                   # 152 out: helpers 0, 152 to Shelf
    assert _writes(r, "spool_id")[-1:] == ["0"]
    mark, patches = len(r._helper_writes), len(r._spoolman.patches)
    _tray(r, YELLOW, helper=0)                                 # 130 (red) in; the tray still reads 152's yellow
    r._run_reconcile("test")
    assert "152" not in _writes(r, "spool_id", mark)
    assert _writes(r, "status", mark)[-1:] == [STATUS_NEEDS_MANUAL_BIND]
    assert _writes(r, "unbound_reason", mark)[-1:] == [UNBOUND_NONRFID_LEFTOVER_TRAY]
    assert r._spoolman.patches[patches:] == []                 # no enroll, no location move


def test_an_unbind_is_not_undone_by_the_leftover_tray():
    r = _app(YELLOW, helper=152, status=STATUS_OK_NONRFID)
    r._on_unbind_request(SLOT_UNBIND_EVENT, {"request_id": "req-1", "slot": SLOT, "expected_spool_id": 152}, {})
    assert _writes(r, "spool_id")[-1:] == ["0"]
    mark = len(r._helper_writes)
    _tray(r, YELLOW, helper=0)
    r._run_reconcile("test")
    assert "152" not in _writes(r, "spool_id", mark)
    assert _writes(r, "status", mark)[-1:] == [STATUS_NEEDS_MANUAL_BIND]
    assert _lot_patches(r, 152) == []


def test_a_changed_tray_matches_again():
    r = _app(YELLOW, helper=152, state="empty")
    r._run_reconcile("test")
    _tray(r, YELLOW, helper=0)
    r._run_reconcile("test")                                   # leftover: manual bind asked
    mark = len(r._helper_writes)
    _tray(r, RED, helper=0)                                    # the tray now shows 130's red
    r._run_reconcile("test")
    assert _writes(r, "spool_id", mark)[-1:] == ["130"]


def test_without_a_spool_leaving_the_slot_auto_match_is_unchanged():
    """A fresh start (no empty, no unbind seen): the yellow tray still finds 152 by location, as before."""
    r = _app(YELLOW, helper=0)
    r._run_reconcile("test")
    assert _writes(r, "spool_id")[-1:] == ["152"]


def test_a_manual_bind_on_the_leftover_tray_is_kept():
    """Jerry binds 130 while the tray still reads yellow (the tray set skipped or not read back yet): 130 stays."""
    r = _app(YELLOW, helper=152, state="empty")
    r._run_reconcile("test")
    _tray(r, YELLOW, helper=0)
    r._run_reconcile("test")
    r._on_slot_assigned("e", {"slot": SLOT, "spool_id": 130, "sync_color_hex": ""}, {})
    mark = len(r._helper_writes)
    _tray(r, YELLOW, helper=130)
    r._run_reconcile("test")
    assert "152" not in _writes(r, "spool_id", mark)
    assert set(_writes(r, "spool_id", mark)) <= {"130"}



def _settle(r, runs=3):
    """Run reconcile like HA would, each pass reading back what the last wrote."""
    out = []
    for _ in range(runs):
        mark = len(r._helper_writes)
        r._run_reconcile("test")
        for w in r._helper_writes[mark:]:
            if w["entity_id"].startswith(f"input_text.ams_slot_{SLOT}_"):
                r._state_map[w["entity_id"]] = w["value"]
        out += r._helper_writes[mark:]
    return [w.get("value") for w in out if w.get("entity_id") == f"input_text.ams_slot_{SLOT}_spool_id"], \
        [w.get("value") for w in out if w.get("entity_id") == f"input_text.ams_slot_{SLOT}_status"]


@pytest.mark.parametrize("fid", ["Pa702881", "GFL05"])     # a product preset id, and a specific Bambu id (enrollable)
def test_a_bound_slot_is_never_reset_by_the_leftover(fid):
    """chat's #183 review: 130 is bound (in the slot, helper 130) while the tray still reads 152's yellow, and the
    fingerprint differs from the stored one, so reconcile re-matches with 130 bound (here expected_spool_id isn't
    130, so the bound invariant doesn't short-cut it). The bind must stay: never 0 / NEEDS_MANUAL_BIND."""
    spools = _spools(loc152="AMS1_Slot4")
    spools[0]["lot_nr"] = f"pla|{fid.lower()}|c5c912"
    yellow = dict(YELLOW, filament_id=fid)
    r = _app(yellow, helper=152, state="empty", spools=spools)
    r._run_reconcile("test")                                   # 152 out: leftover remembered
    r._spoolman.spools[130]["location"] = "AMS1_Slot4"         # what a bind of 130 does
    _tray(r, yellow, helper=130)
    r._state_map[f"input_text.ams_slot_{SLOT}_expected_spool_id"] = "0"
    r._state_map[f"input_text.ams_slot_{SLOT}_tray_signature"] = "stored before the swap"
    spool_ids, statuses = _settle(r)
    assert "0" not in spool_ids and "152" not in spool_ids
    assert STATUS_NEEDS_MANUAL_BIND not in statuses
    assert _lot_patches(r, 130) == []                          # 130 is never enrolled under 152's yellow
    assert _lot_patches(r, 152) == []

