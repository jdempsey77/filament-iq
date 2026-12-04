"""IN-1493: grams charged while an RFID gauge didn't move are owed back by the next delta that includes them.

Prints 57/58 (spool 98, 11-27/28): 57 failed at 80% with the gauge unchanged, so it was charged its 3MF grams times
its progress. The gauge then fell during 58, and 58's delta held both prints. The owed grams, kept with the gauge
reading they were charged at, come off the next delta only while that print started from the same reading."""
import json

from test_ams_print_usage_sync import _has_log, _reconcile_app


def _app(tmp_path, dry_run=False):
    app = _reconcile_app(slot=1, spool_id=98, remain=85, tray_weight=1000, spoolman_remaining=850.0)
    app._gauge_owed_path = tmp_path / "gauge_owed.json"
    app._gauge_owed = None
    app.dry_run = dry_run
    return app


def _take(app, slot, spool_id, start_g, end_g):
    """Plan the owed take and commit it at once, as a finish does when its write lands: grams taken off."""
    plan = app._plan_gauge_owed(slot, spool_id, start_g, end_g)
    if plan is None:
        return 0.0
    app._commit_gauge_owed(plan)
    return plan[1]


def test_owed_grams_come_off_a_delta_that_started_at_the_same_reading(tmp_path):
    app = _app(tmp_path)
    app._record_gauge_owed(1, 98, gauge_g=850.0, grams=111.4)
    assert _take(app, 1, 98, start_g=850.0, end_g=410.0) == 111.4
    assert _take(app, 1, 98, start_g=850.0, end_g=410.0) == 0.0      # taken once
    assert _has_log(app, "RFID_GAUGE_OWED_APPLIED slot=1 spool_id=98")


def test_nothing_comes_off_when_the_gauge_moved_before_the_print(tmp_path):
    app = _app(tmp_path)
    app._record_gauge_owed(1, 98, gauge_g=850.0, grams=111.4)
    assert _take(app, 1, 98, start_g=740.0, end_g=410.0) == 0.0
    assert app._gauge_owed_marks() == {}
    assert _has_log(app, "RFID_GAUGE_OWED_DROPPED slot=1 spool_id=98")


def test_no_more_than_the_delta_comes_off(tmp_path):
    app = _app(tmp_path)
    app._record_gauge_owed(1, 98, gauge_g=850.0, grams=111.4)
    assert _take(app, 1, 98, start_g=850.0, end_g=800.0) == 50.0


def test_a_gauge_still_stuck_at_the_next_print_keeps_what_it_owes(tmp_path):
    # gate on 3488ef29: deleting the record here let the next fallback record only its own grams
    app = _app(tmp_path)
    app._record_gauge_owed(1, 98, gauge_g=850.0, grams=111.4)
    assert _take(app, 1, 98, start_g=850.0, end_g=850.0) == 0.0
    app._record_gauge_owed(1, 98, gauge_g=850.0, grams=20.0)                    # that print's own fallback
    assert app._gauge_owed_marks() == {"98": {"gauge_g": 850.0, "g": 131.4}}
    assert _take(app, 1, 98, start_g=850.0, end_g=600.0) == 131.4


def test_a_partial_take_keeps_the_rest_at_the_new_reading(tmp_path):
    app = _app(tmp_path)
    app._record_gauge_owed(1, 98, gauge_g=850.0, grams=111.4)
    assert _take(app, 1, 98, start_g=850.0, end_g=800.0) == 50.0
    assert app._gauge_owed_marks() == {"98": {"gauge_g": 800.0, "g": 61.4}}
    assert _take(app, 1, 98, start_g=800.0, end_g=700.0) == 61.4
    assert app._gauge_owed_marks() == {}


def test_charges_at_the_same_reading_add_up(tmp_path):
    app = _app(tmp_path)
    app._record_gauge_owed(1, 98, gauge_g=850.0, grams=6.0)
    app._record_gauge_owed(1, 98, gauge_g=850.0, grams=4.0)
    assert app._gauge_owed_marks() == {"98": {"gauge_g": 850.0, "g": 10.0}}
    app._record_gauge_owed(1, 98, gauge_g=840.0, grams=3.0)                     # the gauge moved: a new debt
    assert app._gauge_owed_marks() == {"98": {"gauge_g": 840.0, "g": 3.0}}


def test_other_spools_owe_nothing(tmp_path):
    app = _app(tmp_path)
    app._record_gauge_owed(1, 98, gauge_g=850.0, grams=111.4)
    assert _take(app, 1, 10, start_g=850.0, end_g=410.0) == 0.0
    assert "98" in app._gauge_owed_marks()


def test_owed_grams_survive_a_restart(tmp_path):
    app = _app(tmp_path)
    app._record_gauge_owed(1, 98, gauge_g=850.0, grams=111.4)
    assert json.loads((tmp_path / "gauge_owed.json").read_text()) == {"98": {"gauge_g": 850.0, "g": 111.4}}
    fresh = _app(tmp_path)
    assert _take(fresh, 1, 98, start_g=850.0, end_g=410.0) == 111.4
    assert json.loads((tmp_path / "gauge_owed.json").read_text()) == {}


def _finish(app, start_g=420.0, end_g=370.0):
    """One finish on RFID slot 4 / spool 10: the gauge read start_g at start and end_g now."""
    app._job_key = "owed_retry_001"
    app._start_snapshot = {4: start_g}
    app._spool_id_snapshot = {4: 10}
    app._trays_used = {4}
    app._print_active = True
    app.threemf_enabled = False
    app._state_map[app._fuel_gauge_pattern.format(slot=4)] = str(end_g)
    app._do_finish("finish")


def test_a_failed_spoolman_write_keeps_the_owed_mark_for_the_retry(tmp_path):
    # IN-1539 (gate follow-up on filament-iq#153): the mark was removed and saved before the write. A failed write
    # lost it, and the retry of the same finish charged the owed grams a second time.
    app = _reconcile_app(slot=4, spool_id=10, remain=37, tray_weight=1000, spoolman_remaining=420.0)
    app._gauge_owed_path = tmp_path / "gauge_owed.json"
    app._gauge_owed = None
    app._record_gauge_owed(4, 10, gauge_g=420.0, grams=30.0)

    app._use_fail_spool_ids = {10}
    _finish(app)
    assert app._use_calls == []
    assert json.loads((tmp_path / "gauge_owed.json").read_text()) == {"10": {"gauge_g": 420.0, "g": 30.0}}

    app._use_fail_spool_ids = set()
    _finish(app)
    assert [round(c["use_weight"], 1) for c in app._use_calls] == [20.0]      # 50 g delta less the 30 g owed, once
    assert json.loads((tmp_path / "gauge_owed.json").read_text()) == {}


def test_a_finish_with_nothing_to_write_still_shrinks_the_owed_mark(tmp_path):
    # Gate follow-up on #155: the whole 25 g delta was owed, so no write is made. The mark must still move to the
    # new reading with the 5 g left; keeping the old one let the next print drop it and charge those 5 g again.
    app = _reconcile_app(slot=4, spool_id=10, remain=40, tray_weight=1000, spoolman_remaining=420.0)
    app._gauge_owed_path = tmp_path / "gauge_owed.json"
    app._gauge_owed = None
    app._record_gauge_owed(4, 10, gauge_g=420.0, grams=30.0)

    _finish(app, start_g=420.0, end_g=395.0)
    assert app._use_calls == []
    assert json.loads((tmp_path / "gauge_owed.json").read_text()) == {"10": {"gauge_g": 395.0, "g": 5.0}}


def test_dry_run_keeps_owed_grams_in_memory_only(tmp_path):
    app = _app(tmp_path, dry_run=True)
    app._record_gauge_owed(1, 98, gauge_g=850.0, grams=111.4)
    assert not (tmp_path / "gauge_owed.json").exists()
    assert _take(app, 1, 98, start_g=850.0, end_g=410.0) == 111.4
