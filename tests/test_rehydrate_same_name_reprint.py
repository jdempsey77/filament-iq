#!/usr/bin/env python3
"""A same-name reprint after a restart gets its own job key (IN-1749).

The job-key helper's staleness was judged by task name only, so a reprint of the same file after
a restart reused the previous print's key, and dedup dropped the new print's usage. Now the key's
start epoch is also checked against the printer's reported start time. Invented data only.
"""
import datetime

from conftest import SpoolmanRecorder
from test_rehydrate_job_key import _app, _finish, _helper_writes
from test_ams_print_usage_sync import _has_log

TASK = "Hook_r2 Holder"
OLD_EPOCH = 1700000000
OLD_KEY = f"Hook_r2_Holder_{OLD_EPOCH}"


def _start_entity(app):
    return app._print_status_entity.replace("print_status", "start_time")


def _iso(epoch):
    return datetime.datetime.fromtimestamp(epoch, datetime.timezone.utc).isoformat()


def _same_name_app(tmp_path, key, printer_start_epoch):
    app = _app(tmp_path, key, live_task=TASK)
    app._state_map[_start_entity(app)] = _iso(printer_start_epoch)
    app._seen_job_keys[OLD_KEY] = True
    return app


def test_same_name_reprint_after_restart_gets_new_key_and_usage_is_recorded(tmp_path):
    app = _same_name_app(tmp_path, OLD_KEY, OLD_EPOCH + 86400)   # new print a day later
    recorder = SpoolmanRecorder()
    app._spoolman_use = recorder.use
    app._spoolman_patch = recorder.patch

    app._rehydrate_print_state()

    assert app._job_key != OLD_KEY
    assert app._job_key.startswith("Hook_r2_Holder_")
    assert _helper_writes(app, app._job_key_entity) == [app._job_key]
    _finish(app)
    assert not _has_log(app, "DEDUP_SKIP")
    recorder.assert_used(spool_id=10, weight=50.0)


def test_resume_of_same_print_after_restart_keeps_key_and_does_not_double_count(tmp_path):
    app = _same_name_app(tmp_path, OLD_KEY, OLD_EPOCH - 5)       # printer started just before the key
    recorder = SpoolmanRecorder()
    app._spoolman_use = recorder.use
    app._spoolman_patch = recorder.patch
    app._seen_job_keys.pop(OLD_KEY)                              # not written yet

    app._rehydrate_print_state()

    assert app._job_key == OLD_KEY
    assert _helper_writes(app, app._job_key_entity) == []
    _finish(app)
    recorder.assert_used(spool_id=10, weight=150.0)
    # a second finish of the same key is deduplicated, not written again
    assert OLD_KEY in app._seen_job_keys


def test_different_name_still_gets_new_key(tmp_path):
    app = _app(tmp_path, "bracket_r3_Plate_1_1700000000", live_task=TASK)
    app._state_map[_start_entity(app)] = _iso(OLD_EPOCH + 5)
    app._rehydrate_print_state()
    assert app._job_key.startswith("Hook_r2_Holder_")
    assert app._job_key != "bracket_r3_Plate_1_1700000000"


def _fallback_key_case(tmp_path, task, epoch_in_name):
    """Second restart: the helper holds the fallback key (task name alone, spaces as _)."""
    key = task.replace(" ", "_")
    app = _app(tmp_path, key, live_task=task)
    app._state_map[_start_entity(app)] = "2026-12-15T00:44:00+00:00"  # real sensor shape: tz-aware UTC
    app._seen_job_keys.pop(OLD_KEY, None)
    recorder = SpoolmanRecorder()
    app._spoolman_use = recorder.use
    app._spoolman_patch = recorder.patch
    app._rehydrate_print_state()
    return app, key, recorder


def test_fallback_key_of_digit_ending_task_is_kept_on_second_restart(tmp_path):
    app, key, recorder = _fallback_key_case(tmp_path, "Bracket Plate 1", 1)
    assert app._job_key == key == "Bracket_Plate_1"
    assert app._start_snapshot == {1: 1000.0}          # from the helper, not rebuilt from 900 g
    assert _helper_writes(app, app._job_key_entity) == []
    _finish(app)
    assert not _has_log(app, "DEDUP_SKIP")
    recorder.assert_used(spool_id=10, weight=150.0)


def test_fallback_key_of_task_named_with_epoch_like_token_is_kept(tmp_path):
    app, key, recorder = _fallback_key_case(tmp_path, "Tag 1700000000", 1700000000)
    assert app._job_key == key == "Tag_1700000000"
    assert app._start_snapshot == {1: 1000.0}
    _finish(app)
    recorder.assert_used(spool_id=10, weight=150.0)
