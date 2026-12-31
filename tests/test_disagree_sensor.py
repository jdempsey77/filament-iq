"""IN-1805 2b-4: open Disagree records are published to HA as sensor.filament_iq_disagree, for the read-only dashboard
chip (Jerry 12-15 21:30: a record is a log line and a dashboard state, never an alert). State = open records; each
record says what it is waiting on, in words."""
import datetime

from filament_iq.disagree_ledger import DisagreeLedger, REASON_GAUGE, waiting_on
from test_ams_print_usage_sync import _TestableUsageSync

T0 = datetime.datetime(2026, 12, 15, 22, 0, tzinfo=datetime.timezone.utc)


def _iso(m):
    return (T0 + datetime.timedelta(minutes=m)).isoformat()


def _rec(tmp_path, tracked=False, readings=0):
    led = DisagreeLedger(tmp_path / "d.json")
    led.add_owed(99, "job_a", 11.07, _iso(0), slot=1, tray_uuid="A" * 32, gauge_g=420.0, spoolman_g=0.0)
    if tracked:
        led.note_print(99, _iso(1), drop_g=10.0, slicer_g=11.07)
    for i in range(readings):
        led.add_reading(99, _iso(10 + 10 * i), 420.0, "A" * 32)
    return led.get(99)


def test_waiting_for_a_tracked_print(tmp_path):
    assert waiting_on(_rec(tmp_path)) == "R1 waits for a print on this spool the gauge tracks; a weigh settles it now"


def test_waiting_for_readings(tmp_path):
    assert waiting_on(_rec(tmp_path, tracked=True, readings=2)) == (
        "R1 has 2 of 3 idle readings over 10 of 30 min; a weigh settles it now")


def test_without_a_gauge_only_a_weigh(tmp_path):
    led = DisagreeLedger(tmp_path / "d.json")
    led.add_owed(7, "job_a", 5.0, _iso(0), slot=3, spoolman_g=0.0)
    assert waiting_on(led.get(7)) == "no gauge on this spool: a weigh settles it"


def _app(tmp_path):
    app = _TestableUsageSync(state_map={"input_text.ams_slot_1_spool_id": "99"})
    app._disagree_path = tmp_path / "disagree.json"
    app._now_utc = lambda: T0
    app._published = []
    app.set_state = lambda entity_id, **kw: app._published.append((entity_id, kw))
    return app


def test_the_sensor_lists_each_open_record(tmp_path):
    app = _app(tmp_path)
    app._note_disagree(99, REASON_GAUGE, slot=1, gauge_g=420.0, spoolman_g=800.0, tray_uuid="A" * 32)
    entity, kw = app._published[-1]
    assert entity == "sensor.filament_iq_disagree" and kw["state"] == "1"
    r = kw["attributes"]["records"][0]
    assert (r["spool_id"], r["slot"], r["gauge_g"], r["spoolman_g"], r["owed_g"]) == (99, 1, 420.0, 800.0, 0.0)
    assert r["reasons"] == ["gauge_vs_spoolman"] and r["since"] == T0.isoformat() and r["waiting_on"]
    assert kw["attributes"]["slots"] == {"1": 99}


def test_the_sensor_goes_to_zero_when_the_record_closes(tmp_path):
    app = _app(tmp_path)
    app._note_disagree(99, REASON_GAUGE, slot=1, gauge_g=420.0, spoolman_g=800.0, tray_uuid="A" * 32)
    app._disagree_apply(1, 99, {"rule": "R3", "set_remaining_g": None, "charge_g": 0.0, "dropped_owed_g": 0.0,
                                "why": "test"})
    entity, kw = app._published[-1]
    assert kw["state"] == "0" and kw["attributes"]["records"] == [] and kw["attributes"]["slots"] == {}


def test_a_publish_failure_is_logged_not_raised(tmp_path):
    app = _app(tmp_path)

    def _boom(*a, **kw):
        raise RuntimeError("HA down")
    app.set_state = _boom
    app._note_disagree(99, REASON_GAUGE, slot=1, gauge_g=420.0, spoolman_g=800.0, tray_uuid="A" * 32)
    assert any("DISAGREE_PUBLISH_FAILED" in m for m, _ in app._log_calls)


def test_the_tick_republishes_the_readings(tmp_path):
    app = _app(tmp_path)
    app._state_map["input_boolean.filament_iq_print_active"] = "off"
    app._spoolman_get_override = lambda path: {"id": 99, "remaining_weight": 800.0}
    app._note_disagree(99, REASON_GAUGE, slot=1, gauge_g=420.0, spoolman_g=800.0, tray_uuid="A" * 32)
    before = len(app._published)
    app._disagree_tick({})
    assert len(app._published) == before + 1


# ── #174 gate follow-ups ─────────────────────────────────────────────

def test_slots_lists_only_spools_still_in_their_slot(tmp_path):
    # a spool that left the AMS keeps its record (the record is the spool's) but no longer claims its old slot,
    # and the spool now in that slot is the one the chip shows there
    app = _app(tmp_path)
    app._note_disagree(99, REASON_GAUGE, slot=1, gauge_g=420.0, spoolman_g=800.0, tray_uuid="A" * 32)
    app._note_disagree(55, REASON_GAUGE, slot=1, gauge_g=300.0, spoolman_g=600.0, tray_uuid="B" * 32)
    app._state_map["input_text.ams_slot_1_spool_id"] = "55"
    app._publish_disagree()
    kw = app._published[-1][1]
    assert kw["state"] == "2" and kw["attributes"]["slots"] == {"1": 55}
    app._state_map["input_text.ams_slot_1_spool_id"] = "0"
    app._publish_disagree()
    assert app._published[-1][1]["attributes"]["slots"] == {}


def test_start_up_publishes_the_sensor():
    # the changelog's promise: the chip has its sensor again after a restart (initialize publishes once)
    import inspect
    import filament_iq.ams_print_usage_sync as mod
    whole = inspect.getsource(mod)                  # the base class wraps initialize, so read it from the module
    start = whole.index("    def initialize(self")
    src = whole[start:whole.index("\n    def ", start + 10)]
    assert "self._publish_disagree()" in src
    assert src.index("self._publish_disagree()") > src.index("self._disagree_tick")


def test_no_open_record_still_sends_a_state(tmp_path):
    # IN-1896: with nothing open (the usual case) the state was the int 0. AppDaemon drops a falsy state from its
    # POST, HA answered 400 to attributes alone, and sensor.filament_iq_disagree never existed. The state is text.
    app = _app(tmp_path)
    app._publish_disagree()
    entity, kw = app._published[-1]
    assert entity == "sensor.filament_iq_disagree"
    assert kw["state"] == "0" and kw["state"]                 # present and truthy: it survives AppDaemon's check
    assert kw["attributes"]["records"] == [] and kw["attributes"]["slots"] == {}
