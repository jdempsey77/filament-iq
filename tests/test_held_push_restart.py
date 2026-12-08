"""IN-1573: a failed print's push is held 20 s for a late stop event (IN-1572). If AppDaemon restarts inside that hold,
the push must still go out: it is kept on disk while held and sent when the app starts again."""
import os
import sys
import tempfile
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

from test_ams_print_usage_sync import _TestableUsageSync, _rfid_tag_uid_for_slots
from conftest import SpoolmanRecorder


def _app(data_dir, job_key="job_a"):
    app = _TestableUsageSync(
        state_map={
            "input_text.ams_slot_1_spool_id": "10",
            "sensor.p1s_tray_1_fuel_gauge_remaining": "800.0",
        },
        args={"lifecycle_phase1_enabled": True, "lifecycle_phase2_enabled": True, "data_dir": data_dir},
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


def _restarted(data_dir):
    """A fresh app on the same data dir, started the way AppDaemon starts it after a restart."""
    app = _TestableUsageSync(state_map={}, args={"data_dir": data_dir})
    app._send_held_push_after_restart()
    return app


def _pushes(app):
    return [(c.get("title", ""), c.get("message", "")) for c in app._service_calls
            if str(c.get("service", "")).startswith("notify/")]


def _fire_timers(app):
    calls, app._run_in_calls = app._run_in_calls, []
    for c in calls:
        c["callback"]({k: v for k, v in c.items() if k not in ("callback", "delay")})


def test_a_restart_inside_the_hold_still_sends_the_failed_push():
    with tempfile.TemporaryDirectory() as d:
        before = _app(d)
        before._on_print_finish("failed")
        assert _pushes(before) == []                     # held, then AppDaemon restarts before the timer fires
        after = _restarted(d)
        pushes = _pushes(after)
        assert len(pushes) == 1 and "Print Failed" in pushes[0][0], pushes
        assert "Job:" in pushes[0][1]


def test_a_stop_seen_before_the_restart_still_titles_it_cancelled():
    with tempfile.TemporaryDirectory() as d:
        before = _app(d)
        before._on_print_finish("failed")
        before._on_bambu_lab_event("bambu_lab_event", {"type": "event_print_canceled"}, {})
        pushes = _pushes(_restarted(d))
        assert len(pushes) == 1 and "Print Cancelled" in pushes[0][0], pushes


def test_a_push_already_sent_is_not_sent_again_after_a_restart():
    with tempfile.TemporaryDirectory() as d:
        before = _app(d)
        before._on_print_finish("failed")
        _fire_timers(before)
        assert len(_pushes(before)) == 1
        assert _pushes(_restarted(d)) == []


def test_a_restart_with_nothing_held_sends_nothing():
    with tempfile.TemporaryDirectory() as d:
        assert _pushes(_restarted(d)) == []
