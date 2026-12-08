"""IN-1572: a print the user stopped pushes "Print Cancelled", not "Print Failed".

The printer reports a user stop as gcode_state FAILED, so HA's print status reads "failed" for both a stop and a real
fault. ha-bambulab tells them apart on its event bus: a stop fires `bambu_lab_event` with type `event_print_canceled`
(print_error 50348044) and no `event_print_failed`. These tests drive the app the way HA does: the bus event, then the
print-status finish, and read the push that went out.
"""
import os
import sys
import types

if "hassapi" not in sys.modules:
    _hassapi = types.ModuleType("hassapi")

    class _FakeHass:
        def __init__(self, ad=None, name=None, logger=None, args=None,
                     config=None, app_config=None, global_vars=None):
            self.args = args or {}

        def log(self, msg, level="INFO"):
            pass

    _hassapi.Hass = _FakeHass
    sys.modules["hassapi"] = _hassapi

_APPS = os.path.join(os.path.dirname(__file__), "..", "appdaemon", "apps")
if _APPS not in sys.path:
    sys.path.insert(0, _APPS)

from test_ams_print_usage_sync import _TestableUsageSync, _rfid_tag_uid_for_slots
from conftest import SpoolmanRecorder


def _app(job_key="job_a"):
    app = _TestableUsageSync(
        state_map={
            "input_text.ams_slot_1_spool_id": "10",
            "sensor.p1s_tray_1_fuel_gauge_remaining": "800.0",
        },
        args={"lifecycle_phase1_enabled": True, "lifecycle_phase2_enabled": True},
    )
    app._state_map.update(_rfid_tag_uid_for_slots(app, [1]))
    app._job_key = job_key
    app._start_snapshot = {1: 900.0}
    app._trays_used = {1}
    app._print_active = True
    recorder = SpoolmanRecorder()
    app._spoolman_use = recorder.use
    app._spoolman_patch = recorder.patch
    recorder.set_use_response(10, remaining=800.0)
    return app


def _bambu_event(app, kind):
    app._on_bambu_lab_event("bambu_lab_event", {"device_id": "dev1", "name": "", "type": kind}, {})


def _push_titles(app):
    return [c.get("title", "") for c in app._service_calls if str(c.get("service", "")).startswith("notify/")]


def _fire_timers(app):
    """Run the timers the app scheduled, as AppDaemon would when they come due."""
    calls, app._run_in_calls = app._run_in_calls, []
    for c in calls:
        kw = {k: v for k, v in c.items() if k not in ("callback", "delay")}
        c["callback"](kw)


def test_a_user_stop_pushes_print_cancelled():
    app = _app()
    _bambu_event(app, "event_print_canceled")
    app._on_print_finish("failed")
    _fire_timers(app)
    titles = _push_titles(app)
    assert any("Print Cancelled" in t for t in titles), titles
    assert not any("Print Failed" in t for t in titles), titles


def test_a_real_failure_still_pushes_print_failed():
    app = _app()
    _bambu_event(app, "event_print_failed")
    app._on_print_finish("failed")
    _fire_timers(app)
    titles = _push_titles(app)
    assert any("Print Failed" in t for t in titles), titles


def test_a_stop_during_an_earlier_print_does_not_relabel_the_next_failure():
    app = _app(job_key="job_a")
    _bambu_event(app, "event_print_canceled")
    app._job_key = "job_b"   # job_a ended; a new print started and then really failed
    app._on_print_finish("failed")
    _fire_timers(app)
    titles = _push_titles(app)
    assert any("Print Failed" in t for t in titles), titles


def test_a_stop_event_with_no_print_running_is_ignored():
    app = _app(job_key="")
    _bambu_event(app, "event_print_canceled")
    app._job_key = "job_c"
    app._on_print_finish("failed")
    _fire_timers(app)
    assert any("Print Failed" in t for t in _push_titles(app))


def test_a_stop_event_that_arrives_just_after_the_failed_status_still_counts():
    # gate on #157: HA may deliver the "failed" status before bambu_lab_event; the failed push waits briefly for it
    app = _app()
    app._on_print_finish("failed")
    assert _push_titles(app) == []                      # held: the title isn't decided yet
    _bambu_event(app, "event_print_canceled")
    _fire_timers(app)
    titles = _push_titles(app)
    assert len(titles) == 1 and "Print Cancelled" in titles[0], titles


def test_a_finished_print_still_pushes_at_once():
    app = _app()
    app._on_print_finish("finish")
    assert any("Print Complete" in t for t in _push_titles(app))
