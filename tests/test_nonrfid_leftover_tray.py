"""IN-1848: a non-RFID tray keeps the filament last set on it when the spool is swapped (the P1S can't see a spool
without a tag). So after the slot goes empty or is unbound, the tray still shows the OLD spool's type, id and colour:
that is leftover, not evidence. Live 12-18, slot 4: spool 152 (unenrolled) out to Shelf, red spool 130 in, tray still
pla|Pa702881|c5c912 -> NONRFID_UNENROLLED_MATCH 152 from the Shelf (17:58), and NONRFID_AUTO_MATCH 152 4 s after
Jerry's unbind (18:00).

Rule: while the tray signature is the one the slot had when its last spool left, nothing is auto-matched or enrolled
on an unbound slot (it asks for a bind), and a bound slot keeps its bind. A tray that changes matches as before.
Every test starts from a real bound pass, so the slot's stored tray signature is the one the code itself wrote."""

import datetime

import pytest

import test_ams_rfid_reconcile as h
from filament_iq.ams_rfid_reconcile import (SLOT_BIND_EVENT, SLOT_UNBIND_EVENT, STATUS_NEEDS_MANUAL_BIND,
                                            UNBOUND_NONRFID_LEFTOVER_TRAY)

SLOT = 4
PRINT_ACTIVE = "input_boolean.filament_iq_print_active"
YELLOW = h._nonrfid_attrs_standalone(name="PLA", filament_id="Pa702881", tray_type="PLA", color="c5c912")
RED = h._nonrfid_attrs_standalone(name="PLA", filament_id="Pa702881", tray_type="PLA", color="d02020")
LOT_152 = pytest.mark.parametrize("lot152", ["", "pla|pa702881|c5c912"], ids=["unenrolled_live", "enrolled"])


def _spools(lot152="", loc152="AMS1_Slot4"):
    return [
        h._spool(152, location=loc152, color_hex="c5c912", vendor_name="3D-Fuel", name="3D-Fuel PLA+/Pro Basic",
                 lot_nr=lot152),
        h._spool(130, location="Shelf", color_hex="d02020", vendor_name="3D-Fuel", name="3D-Fuel PLA+/Pro Basic"),
    ]


def _app(attrs, spools):
    sm = h._nonrfid_state_map_standalone(SLOT, dict(attrs), helper_spool_id=152, expected_spool_id=152)
    sm[PRINT_ACTIVE] = {"state": "off", "attributes": {},
                        "last_changed": (datetime.datetime.now(datetime.timezone.utc)
                                         - datetime.timedelta(hours=1)).isoformat()}
    sm["input_boolean.filament_iq_enabled"] = "on"
    r = h.TestableReconcile(h.FakeSpoolman(spools, []), sm, args=h._DEFAULT_ARGS)
    r._print_active_entity = PRINT_ACTIVE
    r.fire_event = lambda *a, **k: None
    r.set_state = lambda *a, **k: None
    return r


def _tray(r, attrs, state="valid"):
    ent = h._tray_entity(SLOT)
    for k in (ent, f"{ent}::all"):
        r._state_map[k] = {"attributes": dict(attrs, _state=state), "state": state}


def _apply(r, mark):
    """Make the helper writes since `mark` visible to the next read, as HA would."""
    new = r._helper_writes[mark:]
    for w in new:
        if w["entity_id"].startswith(f"input_text.ams_slot_{SLOT}_"):
            r._state_map[w["entity_id"]] = w["value"]
    return new


def _vals(writes, suffix):
    return [w.get("value") for w in writes if w.get("entity_id") == f"input_text.ams_slot_{SLOT}_{suffix}"]


def _settle(r, runs=3):
    """Reconcile like HA: each pass reads back what the last one wrote. Returns (spool_id writes, status writes)."""
    out = []
    for _ in range(runs):
        mark = len(r._helper_writes)
        r._run_reconcile("test")
        out += _apply(r, mark)
    return _vals(out, "spool_id"), _vals(out, "status")


def _helper(r, suffix):
    return r._state_map.get(f"input_text.ams_slot_{SLOT}_{suffix}")


def _lot_patches(r, sid, since=0):
    return [p for p in r._spoolman.patches[since:]
            if p["path"] == f"/api/v1/spool/{sid}" and "lot_nr" in (p["payload"] or {})]


def _bound_then_empty(lot152=""):
    """152 bound on the yellow tray (stored signature written by reconcile), then taken out: tray empty."""
    r = _app(YELLOW, _spools(lot152))
    _settle(r)
    assert _helper(r, "spool_id") == "152" and _helper(r, "tray_signature")
    _tray(r, YELLOW, state="empty")
    _settle(r, runs=1)
    assert _helper(r, "spool_id") == "0"
    return r


@LOT_152
def test_empty_then_loaded_with_the_old_tray_signature_binds_nothing(lot152):
    r = _bound_then_empty(lot152)
    patches = len(r._spoolman.patches)
    _tray(r, YELLOW)                                           # 130 (red) in; the tray still reads 152's yellow
    spool_ids, statuses = _settle(r)
    assert "152" not in spool_ids and _helper(r, "spool_id") == "0"
    assert statuses[-1:] == [STATUS_NEEDS_MANUAL_BIND]
    assert _helper(r, "unbound_reason") == UNBOUND_NONRFID_LEFTOVER_TRAY
    assert _lot_patches(r, 152, patches) == []                 # 152 is not enrolled under the leftover


@LOT_152
def test_an_unbind_is_not_undone_by_the_leftover_tray(lot152):
    r = _app(YELLOW, _spools(lot152))
    _settle(r)
    mark = len(r._helper_writes)
    r._on_unbind_request(SLOT_UNBIND_EVENT, {"request_id": "req-1", "slot": SLOT, "expected_spool_id": 152}, {})
    _apply(r, mark)
    assert _helper(r, "spool_id") == "0"
    spool_ids, statuses = _settle(r)
    assert "152" not in spool_ids and _helper(r, "spool_id") == "0"
    assert statuses[-1:] == [STATUS_NEEDS_MANUAL_BIND]


def test_a_changed_tray_matches_again():
    r = _bound_then_empty()
    _tray(r, YELLOW)
    _settle(r)                                                 # leftover: a bind is asked
    _tray(r, RED)                                              # the tray now shows 130's red
    spool_ids, _ = _settle(r)
    assert _helper(r, "spool_id") == "130" and "152" not in spool_ids


def test_without_a_spool_leaving_the_slot_auto_match_is_unchanged():
    """A fresh start with nothing bound: the yellow tray still finds 152 in its slot, as before."""
    r = _app(YELLOW, _spools())
    r._state_map[f"input_text.ams_slot_{SLOT}_spool_id"] = "0"
    r._state_map[f"input_text.ams_slot_{SLOT}_expected_spool_id"] = "0"
    _settle(r)
    assert _helper(r, "spool_id") == "152"


def test_a_manual_bind_on_the_leftover_tray_is_kept():
    """Jerry binds 130 while the tray still reads yellow (the tray set not landed yet). From the bind request on,
    through the bind's own reconcile and the passes after it, 130 stays bound and nothing asks for a bind."""
    r = _bound_then_empty()
    _tray(r, YELLOW)
    _settle(r)                                                 # leftover: NEEDS_MANUAL_BIND
    mark = len(r._helper_writes)
    r._on_bind_request(SLOT_BIND_EVENT, {"request_id": "req-2", "slot": SLOT, "spool_id": 130,
                                         "expected_spool_id": 0}, {})
    _apply(r, mark)
    r._on_slot_assigned("e", {"slot": SLOT, "spool_id": 130, "sync_color_hex": ""}, {})
    _apply(r, mark)
    _, statuses = _settle(r)
    writes = r._helper_writes[mark:]
    assert _vals(writes, "spool_id")[:1] == ["130"]            # the bind wrote it
    assert "0" not in _vals(writes, "spool_id") and "152" not in _vals(writes, "spool_id")
    assert _helper(r, "spool_id") == "130"
    assert statuses and STATUS_NEEDS_MANUAL_BIND not in statuses


@pytest.mark.parametrize("fid", ["Pa702881", "GFL05"])     # a product preset id, and a specific Bambu id (enrollable)
def test_a_bound_slot_is_never_reset_by_the_leftover(fid):
    """chat's #183 review: 130 is bound and in the slot while the tray still reads 152's yellow, and the fingerprint
    differs from the stored one, so reconcile re-matches with 130 bound (expected_spool_id isn't 130 here, so the
    bound invariant doesn't short-cut it). The bind must stay, and 130 is never enrolled under 152's yellow."""
    yellow = dict(YELLOW, filament_id=fid)
    r = _app(yellow, _spools(lot152=f"pla|{fid.lower()}|c5c912"))
    _settle(r)
    _tray(r, yellow, state="empty")
    _settle(r, runs=1)                                         # 152 out: leftover remembered
    patches = len(r._spoolman.patches)
    r._spoolman.spools[130]["location"] = "AMS1_Slot4"         # what a bind of 130 does
    _tray(r, yellow)
    r._state_map[f"input_text.ams_slot_{SLOT}_spool_id"] = "130"
    r._state_map[f"input_text.ams_slot_{SLOT}_expected_spool_id"] = "0"
    r._state_map[f"input_text.ams_slot_{SLOT}_tray_signature"] = "stored before the swap"
    spool_ids, statuses = _settle(r)
    assert "0" not in spool_ids and "152" not in spool_ids and _helper(r, "spool_id") == "130"
    assert STATUS_NEEDS_MANUAL_BIND not in statuses
    assert _lot_patches(r, 130, patches) == [] and _lot_patches(r, 152, patches) == []


def test_a_pending_stored_signature_still_counts():
    """The stored signature can be mid-confirmation ("PENDING:<n>:<epoch>:<sig>") when the spool comes out."""
    r = _app(YELLOW, _spools())
    _settle(r)
    sig = _helper(r, "tray_signature")
    r._state_map[f"input_text.ams_slot_{SLOT}_tray_signature"] = f"PENDING:1:1797635669.5:{sig}"
    _tray(r, YELLOW, state="empty")
    _settle(r, runs=1)
    _tray(r, YELLOW)
    spool_ids, statuses = _settle(r)
    assert "152" not in spool_ids and statuses[-1:] == [STATUS_NEEDS_MANUAL_BIND]


# ---- IN-1851: the leftover survives an AppDaemon restart ----------------------------------------------------------

def _restart(r):
    """A new app instance on the same HA state and Spoolman (AppDaemon restart: memory gone, data dir kept)."""
    n = h.TestableReconcile(r._spoolman, dict(r._state_map), args=h._DEFAULT_ARGS)
    n._print_active_entity = PRINT_ACTIVE
    n.fire_event = lambda *a, **k: None
    n.set_state = lambda *a, **k: None
    return n


def test_the_leftover_survives_a_restart():
    r = _bound_then_empty()                                    # 152 out, unenrolled (the live case)
    r = _restart(r)
    _tray(r, YELLOW)                                           # 130 in, tray still 152's yellow
    spool_ids, statuses = _settle(r)
    assert "152" not in spool_ids and statuses[-1:] == [STATUS_NEEDS_MANUAL_BIND]


def test_an_unbind_survives_a_restart():
    r = _app(YELLOW, _spools())
    _settle(r)
    mark = len(r._helper_writes)
    r._on_unbind_request(SLOT_UNBIND_EVENT, {"request_id": "req-1", "slot": SLOT, "expected_spool_id": 152}, {})
    _apply(r, mark)
    r = _restart(r)
    spool_ids, statuses = _settle(r)
    assert "152" not in spool_ids and statuses[-1:] == [STATUS_NEEDS_MANUAL_BIND]


def test_a_changed_tray_ends_the_leftover_for_good():
    """Once the tray changed, a restart doesn't bring the old leftover back."""
    r = _bound_then_empty()
    _tray(r, RED)
    _settle(r)                                                 # red: 130 bound, leftover ended
    r._state_map[f"input_text.ams_slot_{SLOT}_spool_id"] = "0"
    r._state_map[f"input_text.ams_slot_{SLOT}_expected_spool_id"] = "0"
    r = _restart(r)
    _tray(r, YELLOW)                                           # yellow again, but not "the tray that was left"
    _, statuses = _settle(r)
    assert STATUS_NEEDS_MANUAL_BIND not in statuses


@pytest.mark.parametrize("body", ["not json", "[]", '{"4": 5}', '{"x": "sig"}'])
def test_a_broken_file_means_no_leftover(body, tmp_path):
    r = _app(YELLOW, _spools())
    data = tmp_path / "fiq-data"                               # conftest: this test's default data dir
    data.mkdir(parents=True, exist_ok=True)
    (data / "leftover_tray.json").write_text(body)
    r = _restart(r)
    r._state_map[f"input_text.ams_slot_{SLOT}_spool_id"] = "0"
    r._state_map[f"input_text.ams_slot_{SLOT}_expected_spool_id"] = "0"
    _settle(r)
    assert _helper(r, "spool_id") == "152"                     # as with no file: the fresh-start match


def test_the_leftover_file_goes_in_the_configured_data_dir(tmp_path):
    """apps.yaml data_dir wins over the default (the same folder the notification registry uses)."""
    r = _app(YELLOW, _spools())
    r.args = dict(r.args, data_dir=str(tmp_path / "configured"))
    _settle(r)
    _tray(r, YELLOW, state="empty")
    _settle(r, runs=1)
    assert (tmp_path / "configured" / "leftover_tray.json").exists()
    assert not (tmp_path / "fiq-data" / "leftover_tray.json").exists()
