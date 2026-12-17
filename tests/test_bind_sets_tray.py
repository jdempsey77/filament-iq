"""IN-1826: binding a non-RFID spool also sets the printer's tray (bambu_lab.set_filament), BEFORE the colour sync
and lot_sig enroll, which read the tray. RFID trays are never set. Anything unsure writes nothing to the printer.

Order matters: sync_color_hex=auto copies the TRAY colour into the Spoolman filament, and lot_sig is built from the
tray. With a tray still showing the old filament, both took the old filament's identity (12-17, tray 4).
"""

from test_ams_rfid_reconcile import FakeSpoolman, _EventTestReconcile, _spoolman_spool

TRAY = "sensor.p1s_your_printer_serial_ams_1_tray_1"
ZERO_TAG = {"tag_uid": "0000000000000000", "tray_uuid": "00000000000000000000000000000000"}
OLD = dict(ZERO_TAG, type="PLA", color="#FFFFFFFF", name="Overture Matte PLA", filament_id="GFL05")
NEW = dict(ZERO_TAG, type="PLA", color="#C5C912FF", name="Generic PLA", filament_id="GFL99")


def _app(tray_attrs=OLD, material="PLA+/Pro", color="C5C912", print_active="off", tray_state="loaded"):
    sm = {TRAY: {"state": tray_state, "attributes": dict(tray_attrs)},
          "input_boolean.filament_iq_print_active": print_active,
          "input_text.ams_slot_1_spool_id": "152"}          # the bind wrote the helper before the event fired
    r = _EventTestReconcile(FakeSpoolman([_spoolman_spool(152, material, color, "3D-Fuel", 1000, "Shelf")],
                                         [{"id": 15200, "color_hex": color}]), sm)
    r._print_active_entity = "input_boolean.filament_iq_print_active"
    r._alerts = []
    r.fiq_notify = lambda title, message, **kw: r._alerts.append((title, message, kw))
    r._patches = []
    orig = r._spoolman_patch
    r._spoolman_patch = lambda path, payload: (r._patches.append((path, payload)), orig(path, payload))[1]
    return r


def _filament_patches(r):
    return [p for p in r._patches if p[0].startswith("/api/v1/filament/")]


def _sets(r):
    return [c for c in r._service_calls if c["service"] == "bambu_lab/set_filament"]


def _logged(r, word):
    return [m for m, _ in r._log_calls if word in m]


def _poll(r):
    """Run the newest scheduled poll."""
    call = r._run_in_calls[-1]
    r._run_in_calls.remove(call)
    call["callback"]({k: v for k, v in call.items() if k not in ("callback", "delay")})


def _tray_now(r, attrs):
    r._state_map[TRAY] = {"state": "loaded", "attributes": dict(attrs)}


def test_nonrfid_bind_sets_the_tray_first():
    r = _app()
    r._on_slot_assigned("e", {"slot": 1, "spool_id": 152, "sync_color_hex": "auto"}, {})
    assert _sets(r) == [{"service": "bambu_lab/set_filament", "entity_id": TRAY, "tray_info_idx": "GFL99",
                         "tray_type": "PLA", "tray_color": "C5C912FF", "nozzle_temp_min": 190,
                         "nozzle_temp_max": 240}]
    # nothing that reads the tray has run yet: no colour sync, no enroll, no reconcile
    assert not _logged(r, "SLOT_ASSIGNED_LOT_SIG") and not r._run_reconcile_calls
    assert _filament_patches(r) == []
    assert r._run_in_calls and r._run_in_calls[-1]["delay"] == 2


def test_after_read_back_the_enroll_uses_the_new_tray():
    r = _app()
    r._on_slot_assigned("e", {"slot": 1, "spool_id": 152, "sync_color_hex": "auto"}, {})
    _tray_now(r, NEW)
    _poll(r)
    assert _logged(r, "SET_TRAY_CONFIRMED slot=1 spool_id=152")
    # a generic id builds no lot_sig (SLOT_ASSIGNED_LOT_SIG_EXISTS, the manual-bind path keeps it, as live on 12-17);
    # either way the bind ran on the NEW tray, not the old Overture white
    line = _logged(r, "SLOT_ASSIGNED_LOT_SIG")
    assert line and "GFL99" in line[0] and "c5c912" in line[0].lower() and "GFL05" not in line[0]
    assert len(r._run_reconcile_calls) == 1


def test_waits_while_the_tray_still_reads_old():
    r = _app()
    r._on_slot_assigned("e", {"slot": 1, "spool_id": 152, "sync_color_hex": "auto"}, {})
    _poll(r)                                   # still OLD
    assert not _logged(r, "SLOT_ASSIGNED_LOT_SIG") and not r._run_reconcile_calls
    assert r._run_in_calls                     # polls again


def test_timeout_never_copies_a_stale_tray_into_spoolman():
    r = _app()
    r._on_slot_assigned("e", {"slot": 1, "spool_id": 152, "sync_color_hex": "auto"}, {})
    for _ in range(40):
        if not r._run_in_calls:
            break
        _poll(r)
    assert not r._run_in_calls
    assert _logged(r, "SET_TRAY_UNCONFIRMED slot=1 spool_id=152")
    assert not _logged(r, "SYNC_COLOR") and not _logged(r, "SLOT_ASSIGNED_LOT_SIG")
    assert _filament_patches(r) == []        # spool 152's colour is not repainted white
    assert len(r._alerts) == 1 and r._alerts[0][2].get("push") is True
    assert "slot 1" in r._alerts[0][1].lower()
    assert len(r._run_reconcile_calls) == 1    # the slot still gets its reconcile


def test_rfid_tray_is_never_set():
    r = _app(tray_attrs=dict(OLD, tag_uid="AABB1234", tray_uuid="CCDD5678"))
    r._on_slot_assigned("e", {"slot": 1, "spool_id": 152, "sync_color_hex": "auto"}, {})
    assert _sets(r) == []
    assert len(r._run_reconcile_calls) == 1


def test_already_set_tray_finishes_at_once():
    r = _app(tray_attrs=NEW)
    r._on_slot_assigned("e", {"slot": 1, "spool_id": 152, "sync_color_hex": "auto"}, {})
    assert _sets(r) == []
    assert _logged(r, "SET_TRAY_SKIPPED slot=1 spool_id=152 reason=already_set")
    assert _logged(r, "SLOT_ASSIGNED_LOT_SIG") and len(r._run_reconcile_calls) == 1


def test_a_specific_profile_with_the_right_type_and_colour_is_kept():
    # set by hand to Bambu PLA Basic (GFL01) in the spool's colour: not downgraded to Generic PLA
    r = _app(tray_attrs=dict(ZERO_TAG, type="PLA", color="#C5C912FF", name="Bambu PLA Basic", filament_id="GFL01"))
    r._on_slot_assigned("e", {"slot": 1, "spool_id": 152, "sync_color_hex": "auto"}, {})
    assert _sets(r) == []
    assert _logged(r, "SET_TRAY_SKIPPED slot=1 spool_id=152 reason=already_set")


def test_unmapped_material_writes_nothing_to_the_printer_and_binds_as_before():
    r = _app(material="ASA")
    r._on_slot_assigned("e", {"slot": 1, "spool_id": 152, "sync_color_hex": "auto"}, {})
    assert _sets(r) == []
    assert _logged(r, "SET_TRAY_SKIPPED slot=1 spool_id=152 reason=material_unmapped")
    assert _logged(r, "SLOT_ASSIGNED_LOT_SIG") and len(r._run_reconcile_calls) == 1


def test_print_running_writes_nothing_to_the_printer():
    r = _app(print_active="on")
    r._on_slot_assigned("e", {"slot": 1, "spool_id": 152, "sync_color_hex": "auto"}, {})
    assert _sets(r) == []
    assert _logged(r, "SET_TRAY_SKIPPED slot=1 spool_id=152 reason=print_running")


def test_empty_tray_writes_nothing_to_the_printer():
    r = _app(tray_state="empty")
    r._on_slot_assigned("e", {"slot": 1, "spool_id": 152, "sync_color_hex": "auto"}, {})
    assert _sets(r) == []
    assert _logged(r, "SET_TRAY_SKIPPED slot=1 spool_id=152 reason=tray_empty")


def test_service_error_is_treated_like_no_read_back():
    r = _app()

    def boom(service, **kw):
        if service == "bambu_lab/set_filament":
            raise RuntimeError("integration down")
        r._service_calls.append({"service": service, **kw})
    r.call_service = boom
    r._on_slot_assigned("e", {"slot": 1, "spool_id": 152, "sync_color_hex": "auto"}, {})
    assert _logged(r, "SET_TRAY_FAILED slot=1 spool_id=152")
    assert not _logged(r, "SYNC_COLOR") and not _logged(r, "SLOT_ASSIGNED_LOT_SIG")
    assert len(r._alerts) == 1 and len(r._run_reconcile_calls) == 1


def test_a_newer_bind_on_the_slot_drops_the_older_wait():
    r = _app()
    r._on_slot_assigned("e", {"slot": 1, "spool_id": 152, "sync_color_hex": "auto"}, {})
    first = r._run_in_calls.pop()
    r._on_slot_assigned("e", {"slot": 1, "spool_id": 152, "sync_color_hex": "auto"}, {})
    _tray_now(r, NEW)
    first["callback"]({k: v for k, v in first.items() if k not in ("callback", "delay")})
    assert not _logged(r, "SET_TRAY_CONFIRMED")          # the stale wait did nothing
    _poll(r)
    assert len(_logged(r, "SET_TRAY_CONFIRMED")) == 1


def test_dry_run_sends_nothing_to_the_printer():
    # gate follow-up on #177: dry_run (or the master switch paused) must not write to the printer
    r = _app()
    r.dry_run = True
    r._on_slot_assigned("e", {"slot": 1, "spool_id": 152, "sync_color_hex": "auto"}, {})
    assert _sets(r) == []
    line = _logged(r, "SET_TRAY_DRYRUN slot=1 spool_id=152")
    assert line and "GFL99" in line[0] and "C5C912FF" in line[0]
    assert not r._run_in_calls                       # no wait: the bind finishes now, as before IN-1826
    assert len(r._run_reconcile_calls) == 1


def test_unbind_during_the_wait_stops_it():
    # re-gate follow-up on #177: an unbound spool must not get the colour sync, enroll or a push
    r = _app()
    r._on_slot_assigned("e", {"slot": 1, "spool_id": 152, "sync_color_hex": "auto"}, {})
    r._state_map["input_text.ams_slot_1_spool_id"] = "0"
    _tray_now(r, NEW)
    _poll(r)
    assert _logged(r, "SET_TRAY_DROPPED slot=1 spool_id=152 reason=slot_now_spool_0")
    assert not _logged(r, "SET_TRAY_CONFIRMED") and not _logged(r, "SLOT_ASSIGNED_LOT_SIG")
    assert _filament_patches(r) == [] and r._alerts == [] and not r._run_in_calls


def test_a_print_starting_during_the_wait_gives_up():
    r = _app()
    r._on_slot_assigned("e", {"slot": 1, "spool_id": 152, "sync_color_hex": "auto"}, {})
    r._state_map["input_boolean.filament_iq_print_active"] = "on"
    _tray_now(r, NEW)
    _poll(r)
    assert _logged(r, "SET_TRAY_UNCONFIRMED slot=1 spool_id=152") and not _logged(r, "SET_TRAY_CONFIRMED")
    assert not _logged(r, "SLOT_ASSIGNED_LOT_SIG") and _filament_patches(r) == []
    assert len(r._alerts) == 1 and "print started" in r._alerts[0][1]
    assert not r._run_in_calls


def test_helper_suppression_ends_with_the_wait():
    # re-gate follow-up on #177: after an early read-back, a manual helper change soon after still reconciles
    import datetime
    r = _app()
    r._on_slot_assigned("e", {"slot": 1, "spool_id": 152, "sync_color_hex": "auto"}, {})
    assert r._suppress_helper_change_until[1] > datetime.datetime.utcnow() + datetime.timedelta(seconds=60)
    _tray_now(r, NEW)
    _poll(r)
    assert r._suppress_helper_change_until[1] <= datetime.datetime.utcnow() + datetime.timedelta(seconds=10)


def test_spoolman_down_skips_the_set_and_still_reconciles():
    # re-gate follow-up on #177: a Spoolman error must not stop the bind's reconcile
    r = _app()

    orig = r._spoolman_get

    def down(path):          # only the new read fails; the bind's own later reads are unchanged code
        if path == "/api/v1/spool/152":
            raise OSError("connection refused")
        return orig(path)
    r._spoolman_get = down
    r._on_slot_assigned("e", {"slot": 1, "spool_id": 152, "sync_color_hex": ""}, {})
    assert _sets(r) == []
    assert _logged(r, "SET_TRAY_SKIPPED slot=1 spool_id=152 reason=spool_unreadable")
    assert len(r._run_reconcile_calls) == 1
