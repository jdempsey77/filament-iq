#!/usr/bin/env python3
"""A restart mid-print reuses the helper's job key only when it belongs to the live print (IN-1698).

Seen live: the apps were blind when a new print started, so the job-key helper still held the
previous print's key. An AppDaemon restart mid-print took that key (and the start weights in the
start-JSON helper) as the live print's. At the finish the key was already in seen_job_keys, so the
finish hit DEDUP_SKIP and the print's usage was never written.

Now the helper's key (task with spaces as _, then _<start epoch>) is reused only when its task part
is the live task. On a mismatch the job gets a new key from the live task, as a normal start builds
it, and the start weights are rebuilt from the fuel gauges.
"""
import datetime
import json

from conftest import SpoolmanRecorder
from test_ams_print_usage_sync import (
    _TestableUsageSync,
    _active_tray_state,
    _has_log,
    _rfid_tag_uid_for_slots,
)

OLD_TASK = "bracket_r3 Plate 1"
OLD_KEY = "bracket_r3_Plate_1_1700000000"
LIVE_TASK = "Hook_r2 Holder"


def _app(tmp_path, helper_key, live_task=LIVE_TASK, start_json='{"1": 1000.0}'):
    """Printer running `live_task` on slot 1 (RFID, gauge reads 900 g now); helpers as AppDaemon finds them."""
    app = _TestableUsageSync(
        state_map={
            "input_text.ams_slot_1_spool_id": "10",
            "sensor.p1s_tray_1_fuel_gauge_remaining": "900.0",
        },
        args={"lifecycle_phase1_enabled": True, "lifecycle_phase2_enabled": True, "data_dir": str(tmp_path)},
    )
    app._state_map.update(_rfid_tag_uid_for_slots(app, [1]))
    app._state_map.update(_active_tray_state(app, 0, 0))
    app._state_map[app._print_status_entity] = "running"
    app._state_map[app._print_active_entity] = "on"
    app._state_map[app._task_name_entity] = live_task
    app._state_map[app._print_weight_entity] = "120"
    app._state_map[app._job_key_entity] = helper_key
    app._state_map[app._start_json_entity] = start_json
    app._seen_job_keys[OLD_KEY] = True          # the previous print was written under this key
    return app


def _helper_writes(app, entity):
    return [c["value"] for c in app._service_calls
            if c["service"] == "input_text/set_value" and c.get("entity_id") == entity]


def _finish(app):
    seg = app._tray_active_times[1][-1]
    seg["start"] = datetime.datetime.utcnow() - datetime.timedelta(seconds=3600)
    app._state_map["sensor.p1s_tray_1_fuel_gauge_remaining"] = "850.0"
    app._state_map[app._print_status_entity] = "finish"
    app._on_print_status_change(app._print_status_entity, None, "running", "finish", {})


def test_a_previous_prints_key_is_replaced_and_the_finish_writes_usage(tmp_path):
    app = _app(tmp_path, OLD_KEY)
    recorder = SpoolmanRecorder()
    app._spoolman_use = recorder.use
    app._spoolman_patch = recorder.patch

    app._rehydrate_print_state()

    assert app._job_key != OLD_KEY
    task_part, epoch = app._job_key.rsplit("_", 1)
    assert task_part == "Hook_r2_Holder" and epoch.isdigit()
    assert _helper_writes(app, app._job_key_entity) == [app._job_key]
    assert _has_log(app, f"REHYDRATE_JOB_KEY_MISMATCH helper={OLD_KEY} live={LIVE_TASK}")
    assert app._start_snapshot == {1: 900.0}                     # from the gauges, not the old 1000 g
    assert json.loads(_helper_writes(app, app._start_json_entity)[-1]) == {"1": 900.0}

    _finish(app)

    assert not _has_log(app, "DEDUP_SKIP")
    recorder.assert_used(spool_id=10, weight=50.0)
    assert app._job_key == ""                                    # job closed after the write


def test_the_live_prints_own_key_is_reused_as_before(tmp_path):
    own_key = "Hook_r2_Holder_1700003600"
    app = _app(tmp_path, own_key, start_json='{"1": 960.0}')

    app._rehydrate_print_state()

    assert app._job_key == own_key
    assert app._start_snapshot == {1: 960.0}                     # start weights from the helper
    assert _has_log(app, f"REHYDRATE_JOB_KEY_FROM_HELPER job_key={own_key}")
    assert not _has_log(app, "REHYDRATE_JOB_KEY_MISMATCH")
    assert _helper_writes(app, app._job_key_entity) == []        # helper left alone


def test_a_task_that_only_shares_a_prefix_is_a_mismatch(tmp_path):
    # "Hook_r2" is a prefix of the live "Hook_r2 Holder" but a different print
    app = _app(tmp_path, "Hook_r2_1700000000")
    app._rehydrate_print_state()
    assert app._job_key.startswith("Hook_r2_Holder_")
    assert _has_log(app, "REHYDRATE_JOB_KEY_MISMATCH helper=Hook_r2_1700000000")


def test_an_unreadable_task_name_keeps_the_helper_key(tmp_path):
    # nothing proves the helper wrong: keep today's behaviour rather than drop the start weights
    app = _app(tmp_path, OLD_KEY, live_task="unavailable")
    app._rehydrate_print_state()
    assert app._job_key == OLD_KEY
    assert app._start_snapshot == {1: 1000.0}


def test_an_empty_helper_falls_back_to_the_task_name_as_before(tmp_path):
    app = _app(tmp_path, "")
    app._rehydrate_print_state()
    assert app._job_key == "Hook_r2_Holder"
    assert _has_log(app, "REHYDRATE_JOB_KEY_FROM_TASK_NAME job_key=Hook_r2_Holder")
    assert _helper_writes(app, app._job_key_entity) == ["Hook_r2_Holder"]
    assert app._start_snapshot == {1: 1000.0}                    # start weights still from the helper
    assert not _has_log(app, "REHYDRATE_JOB_KEY_MISMATCH")
