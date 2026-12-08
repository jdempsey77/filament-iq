"""IN-1571: the print-done push opens print ops when tapped, not Home Assistant.

`result_tap_url` (apps.yaml) is where the print result push (Complete / Failed / Cancelled) opens. Unset, the push keeps
today's link (tap_url, else the HA printer dashboard). Only that push changes: not when or whether it is sent, and no
other push's link.
"""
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

PRINT_OPS = "https://print-ops.example.test/print-shop/"


def _finished(data_dir, **extra_args):
    args = {"lifecycle_phase1_enabled": True, "lifecycle_phase2_enabled": True, "data_dir": data_dir,
            "notify_service": "jerry_mobile"}
    args.update(extra_args)
    app = _TestableUsageSync(
        state_map={"input_text.ams_slot_1_spool_id": "10", "sensor.p1s_tray_1_fuel_gauge_remaining": "800.0"},
        args=args,
    )
    app.notify_service = "jerry_mobile"
    app._state_map.update(_rfid_tag_uid_for_slots(app, [1]))
    app._job_key = "job_a"
    app._start_snapshot = {1: 900.0}
    app._trays_used = {1}
    app._print_active = True
    recorder = SpoolmanRecorder()
    app._spoolman_use = recorder.use
    app._spoolman_patch = recorder.patch
    recorder.set_use_response(10, remaining=800.0)
    return app


def _result_pushes(app):
    return [c for c in app._service_calls
            if c.get("service") == "script/notify_jerry" and c.get("tag") == "fiq-print-result"]


def _fire_timers(app):
    calls, app._run_in_calls = app._run_in_calls, []
    for c in calls:
        c["callback"]({k: v for k, v in c.items() if k not in ("callback", "delay")})


def test_a_finished_print_push_opens_print_ops():
    with tempfile.TemporaryDirectory() as d:
        app = _finished(d, result_tap_url=PRINT_OPS)
        app._on_print_finish("finish")
        pushes = _result_pushes(app)
        assert len(pushes) == 1 and pushes[0]["url"] == PRINT_OPS, pushes


def test_a_failed_print_push_opens_print_ops_too():
    with tempfile.TemporaryDirectory() as d:
        app = _finished(d, result_tap_url=PRINT_OPS)
        app._on_print_finish("failed")
        _fire_timers(app)                                   # the failed push is held (IN-1572), then sent
        pushes = _result_pushes(app)
        assert len(pushes) == 1 and pushes[0]["url"] == PRINT_OPS, pushes


def test_unset_keeps_todays_link():
    with tempfile.TemporaryDirectory() as d:
        app = _finished(d)
        app._on_print_finish("finish")
        pushes = _result_pushes(app)
        assert len(pushes) == 1 and pushes[0]["url"] == app.FIQ_TAP_URL, pushes


def test_other_pushes_keep_their_link():
    with tempfile.TemporaryDirectory() as d:
        app = _finished(d, result_tap_url=PRINT_OPS)
        app.fiq_notify("Something else", "body", push=True, push_service="jerry_mobile", tag="other")
        other = [c for c in app._service_calls if c.get("tag") == "other"]
        assert other and other[0]["url"] == app.FIQ_TAP_URL, other
