"""IN-1541: an unbound RFID slot's unbound_reason must not flip on every safety poll.

2026-12-01 (live, slot 3): each 10-minute safety poll wrote NO_CANDIDATE to input_text.ams_slot_3_unbound_reason and,
~90 ms later, the classified UNBOUND_TAG_UID_NO_MATCH back. Each flip re-fired HA's ams_bind_reminder_push, so Jerry
was pushed 'AMS slot 3 unbound' all night. _apply_unbound_reason is the one writer: an unchanged slot writes nothing."""
from test_ams_rfid_reconcile import FakeSpoolman, TestableReconcile, _spool, _tray_state, _tray_entity

ARGS = {
    "printer_serial": "your_printer_serial",
    "spoolman_url": "http://192.0.2.1:7912",
    "enabled": True,
    "debug_logs": False,
    "nonrfid_enabled_entity": "input_boolean.filament_iq_nonrfid_enabled",
}
REASON = "input_text.ams_slot_1_unbound_reason"


class _StatefulReconcile(TestableReconcile):
    """Helper writes land in the state map, as they do in HA, so a second poll sees the first one's values."""

    def call_service(self, service, **kwargs):
        super().call_service(service, **kwargs)
        if service in ("input_text/set_value", "text/set_value"):
            self._state_map[kwargs["entity_id"]] = kwargs.get("value", "")


def _app(spools):
    filaments = [{"id": 1, "name": "Bambu PLA Basic", "material": "PLA", "color_hex": "000000",
                  "vendor": {"name": "Bambu Lab"}, "external_id": "GFA01"}]
    tray_ent = _tray_entity(1)
    tray = _tray_state("AABBCCDD00112233", color="000000ff", filament_id="GFA01")
    tray["attributes"]["tray_uuid"] = "1234567890ABCDEF1234567890ABCDEF"
    state_map = {tray_ent: tray, f"{tray_ent}::all": {"attributes": tray["attributes"], "state": "valid"}}
    for slot in range(1, 7):
        state_map[f"input_text.ams_slot_{slot}_spool_id"] = "0"
        state_map[f"input_text.ams_slot_{slot}_expected_spool_id"] = "0"
        state_map[f"input_text.ams_slot_{slot}_status"] = ""
        state_map[f"input_text.ams_slot_{slot}_unbound_reason"] = ""
    return _StatefulReconcile(FakeSpoolman(spools, filaments), state_map, args=ARGS)


def _reason_writes(app):
    return [w["value"] for w in app._helper_writes if w.get("entity_id") == REASON]


def _polls_settle(app):
    app._run_reconcile("safety_poll", status_only=True)
    first = app._state_map[REASON]
    app._helper_writes.clear()
    app._run_reconcile("safety_poll", status_only=True)
    return first, _reason_writes(app)


def test_zero_candidates_a_second_safety_poll_writes_no_unbound_reason():
    # no spool carries this tag or its type|filament|colour signature: the zero-candidates branch
    app = _app([_spool(101, rfid_tag_uid=None, location="Shelf", color_hex="ff0000")])
    first, writes = _polls_settle(app)
    assert first and first != "NO_CANDIDATE"
    assert writes == [], f"an unchanged slot rewrote unbound_reason: {writes}"


def test_zero_candidates_never_writes_the_internal_no_candidate_sentinel():
    app = _app([_spool(101, rfid_tag_uid=None, location="Shelf", color_hex="ff0000")])
    app._run_reconcile("safety_poll", status_only=True)
    assert "NO_CANDIDATE" not in _reason_writes(app)


def test_ambiguous_signature_a_second_safety_poll_writes_no_unbound_reason():
    # two untagged black Bambu PLA spools on the shelf fit the tray's signature: the AMBIGUOUS_SIG_RFID branch
    spools = [_spool(sid, rfid_tag_uid=None, location="Shelf", color_hex="000000", name="Bambu PLA Basic")
              for sid in (101, 102)]
    app = _app(spools)
    first, writes = _polls_settle(app)
    assert first
    assert writes == [], f"an unchanged slot rewrote unbound_reason: {writes}"
