"""IN-1864: a P1S sends no per-tray state, so ha-bambulab derives `empty` from the filament metadata. A spool put in
with no filament type set reads empty: true and state "Empty", and reconcile took it for an empty slot: it cleared a
bind on it at once (NONRFID_EMPTY_TRAY_CLEAR) and the bind's tray set skipped it (reason=tray_empty). Live 12-19,
slot 3: Empty from 08:40 until the type was set by hand at 08:49.

home-assistant-config's ha-bambulab patch exposes pybambu's `exists` (the AMS tray_exist_bits mask) on each tray
sensor. Rule: exists true = a spool is in the slot, whatever `empty` says; exists false = the slot is empty; no
`exists` (an unpatched ha-bambulab, or not reported yet) = as before: state "Empty" or empty: true."""

import pytest

import test_bind_sets_tray as bt
import test_nonrfid_leftover_tray as lt
from filament_iq.ams_rfid_reconcile import SLOT_BIND_EVENT, STATUS_UNBOUND_NO_TAG, UNBOUND_TRAY_EMPTY

# what the tray sensor shows for a loaded spool with no filament type (ha-bambulab: name/type blank, empty true)
UNTYPED = dict(bt.ZERO_TAG, type="", color="#00000000", name="", filament_id="", empty=True)


def test_the_rule():
    from filament_iq.ams_rfid_reconcile import tray_is_empty
    assert tray_is_empty("Empty", {"empty": True, "exists": True}) is False
    assert tray_is_empty("PLA", {"empty": False, "exists": False}) is True
    assert tray_is_empty("Empty", {"empty": True}) is True                      # no exists: as before
    assert tray_is_empty("PLA", {"empty": True}) is True
    assert tray_is_empty("PLA", {"empty": False}) is False
    assert tray_is_empty("Empty", {"empty": False, "exists": None}) is True     # not reported yet: as before
    assert tray_is_empty(None, {}) is False
    assert tray_is_empty("Empty", {"empty": True, "exists": "true"}) is True     # only a real bool decides
    assert tray_is_empty("PLA", {"empty": False, "exists": 0}) is False


def test_the_unbound_reason_takes_the_callers_emptiness():
    from filament_iq.ams_rfid_reconcile import _classify_unbound_reason
    assert _classify_unbound_reason({}, "", [], 0, tray_empty=False, tray_state_str="empty")[0] != UNBOUND_TRAY_EMPTY
    assert _classify_unbound_reason({}, "", [], 0, tray_empty=True, tray_state_str="valid")[0] == UNBOUND_TRAY_EMPTY


def test_an_rfid_spool_bound_in_a_loaded_untyped_slot_is_still_active_there():
    """Tier 2 skips a spool that is the bound spool of another loaded slot; untyped there is still loaded."""
    import test_ams_rfid_reconcile as h
    tag, slot, source_slot, blocker_slot, spool_id = "AABBCCDD00112233", 1, 2, 3, 9001
    spool = h._spool(spool_id, rfid_tag_uid=tag, location=h.CANONICAL_LOCATION_BY_SLOT[source_slot],
                     remaining_weight=500)
    sm = h._rfid_state_map(slot, tag, source_slot=source_slot, source_slot_state="empty")
    ent = h._tray_entity(blocker_slot)
    for k in (ent, f"{ent}::all"):
        sm[k] = {"attributes": dict(UNTYPED, exists=True), "state": "Empty"}
    sm[f"input_text.ams_slot_{blocker_slot}_spool_id"] = str(spool_id)
    r = h.TestableReconcile(h.FakeSpoolman([spool], []), sm, args=h._DEFAULT_ARGS)
    assert r._find_tier2_candidates(slot, tag, {}, {spool_id: spool}) == []
    assert any("TIER2_EXCLUDED" in m and f"other_slot={blocker_slot}" in m for m, _ in r._log_calls)


def test_a_loaded_untyped_tray_is_set_from_the_spool():
    r = bt._app(tray_attrs=dict(UNTYPED, exists=True), tray_state="Empty")
    r._on_slot_assigned("e", {"slot": 1, "spool_id": 152, "sync_color_hex": "auto"}, {})
    assert [c["tray_type"] for c in bt._sets(r)] == ["PLA"]
    assert not bt._logged(r, "reason=tray_empty")


@pytest.mark.parametrize("attrs,state", [(dict(UNTYPED, exists=False), "Empty"), (dict(UNTYPED), "Empty"),
                                         (dict(bt.OLD, exists=False), "loaded")],
                         ids=["ams_says_empty", "no_exists_attribute", "ams_says_empty_with_old_filament"])
def test_an_empty_slot_is_never_set(attrs, state):
    r = bt._app(tray_attrs=attrs, tray_state=state)
    r._on_slot_assigned("e", {"slot": 1, "spool_id": 152, "sync_color_hex": "auto"}, {})
    assert bt._sets(r) == []
    assert bt._logged(r, "SET_TRAY_SKIPPED slot=1 spool_id=152 reason=tray_empty")


def _bind_130_on(tray_attrs):
    """152 leaves the slot; a spool goes in reading `tray_attrs`; Jerry binds 130. Returns the app after the bind's
    own writes and three more reconcile passes, and the spool_id writes since the bind."""
    r = lt._bound_then_empty()
    lt._tray(r, tray_attrs, state="Empty")
    lt._settle(r)
    mark = len(r._helper_writes)
    r._on_bind_request(SLOT_BIND_EVENT, {"request_id": "req-1864", "slot": lt.SLOT, "spool_id": 130,
                                         "expected_spool_id": 0}, {})
    lt._apply(r, mark)
    lt._settle(r)
    return r, lt._vals(r._helper_writes[mark:], "spool_id")


def test_a_bind_on_a_loaded_untyped_tray_is_kept():
    r, spool_ids = _bind_130_on(dict(UNTYPED, exists=True))
    assert spool_ids[:1] == ["130"] and "0" not in spool_ids
    assert lt._helper(r, "spool_id") == "130"
    assert not any("NONRFID_EMPTY_TRAY_CLEAR" in m for m, _ in r._log_calls[-40:])


@pytest.mark.parametrize("attrs", [dict(UNTYPED, exists=False), dict(UNTYPED)], ids=["ams_says_empty", "no_exists"])
def test_a_bind_on_an_empty_slot_is_still_cleared(attrs):
    r, spool_ids = _bind_130_on(attrs)
    assert spool_ids[:1] == ["130"] and spool_ids[-1:] == ["0"]
    assert lt._helper(r, "spool_id") == "0"
    assert lt._helper(r, "unbound_reason") == UNBOUND_TRAY_EMPTY


def test_an_unbound_loaded_untyped_tray_asks_for_a_bind_not_empty():
    r = lt._bound_then_empty()
    lt._tray(r, dict(UNTYPED, exists=True), state="Empty")
    _, statuses = lt._settle(r)
    assert lt._helper(r, "spool_id") == "0"
    assert lt._helper(r, "unbound_reason") != UNBOUND_TRAY_EMPTY
    assert statuses and STATUS_UNBOUND_NO_TAG not in statuses and lt._helper(r, "status") != STATUS_UNBOUND_NO_TAG


@pytest.mark.parametrize("attrs,active", [(dict(UNTYPED, exists=True), True), (dict(UNTYPED, exists=False), False),
                                          (dict(UNTYPED), False)],
                         ids=["loaded_untyped", "ams_says_empty", "no_exists"])
def test_a_spool_bound_in_a_loaded_untyped_slot_is_active_there(attrs, active):
    """The previous-occupant move, the matcher and the unenrolled list skip a spool bound in another loaded slot."""
    import test_ams_rfid_reconcile as h
    sm = {f"input_text.ams_slot_{s}_spool_id": "0" for s in range(1, 7)}
    ent = h._tray_entity(3)
    for k in (ent, f"{ent}::all"):
        sm[k] = {"attributes": dict(attrs), "state": "Empty"}
    sm["input_text.ams_slot_3_spool_id"] = "128"
    r = h.TestableReconcile(h.FakeSpoolman([], []), sm, args=h._DEFAULT_ARGS)
    assert r._is_spool_active_in_other_slot(128, 1) is active
