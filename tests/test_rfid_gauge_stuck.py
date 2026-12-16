"""IN-1170 (Jerry 23:04 '98 A'): a stuck RFID gauge must not reset Spoolman after a print that used the spool.

11-13 r4b_Sign: spool 98 (Bambu PLA black, RFID) read 1000 g at the start and at the end of a 65.5 g print. The
finish fell back to the slicer (RFID_DELTA_ZERO_SLICER_FALLBACK); 60 s later the RFID-wins reconcile patched Spoolman
back to the gauge's 1000 g. Gate on 339d5b5: the mark must hold per spool until the gauge reading changes, not for
one reconcile, or the next finish that doesn't use that slot resets it again."""
import json

import pytest

from filament_iq import consumption_engine
from filament_iq.consumption_engine import SlotDecision
from test_ams_print_usage_sync import _has_log, _reconcile_app, _TestableUsageSync


def _stuck_app(tmp_path, remain=100, spoolman=934.5):
    app = _reconcile_app(slot=4, spool_id=10, remain=remain, tray_weight=1000, spoolman_remaining=spoolman)
    app._gauge_stuck_path = tmp_path / "gauge_stuck.json"
    return app


def test_a_marked_spool_is_not_reset_while_its_gauge_reads_the_same(tmp_path):
    app = _stuck_app(tmp_path)
    app._mark_gauge_stuck(4, 10)
    app._reconcile_rfid_weights()
    assert app._patch_calls == []
    assert _has_log(app, "RFID_GAUGE_STUCK slot=4 spool_id=10")


def test_later_finishes_that_dont_use_the_slot_still_dont_reset_it(tmp_path):
    # the gate's case: the mark outlives one reconcile
    app = _stuck_app(tmp_path)
    app._mark_gauge_stuck(4, 10)
    for _ in range(3):
        app._reconcile_rfid_weights()
    assert app._patch_calls == []


def test_the_mark_survives_a_restart(tmp_path):
    app = _stuck_app(tmp_path)
    app._mark_gauge_stuck(4, 10)
    assert json.loads((tmp_path / "gauge_stuck.json").read_text()) == {"10": 100.0}
    fresh = _stuck_app(tmp_path)               # a new app instance reads the file
    fresh._reconcile_rfid_weights()
    assert fresh._patch_calls == []


def test_a_moving_gauge_clears_the_mark_and_the_check_runs_again(tmp_path):
    app = _stuck_app(tmp_path)
    app._mark_gauge_stuck(4, 10)
    entity = app._tray_entity_by_slot[4]
    app._state_map[f"{entity}::remain"] = 92    # the AMS re-read the tag
    app._reconcile_rfid_weights()
    assert app._patch_calls == [] and _has_log(app, "RFID_WEIGHT_GAUGE_DIFF slot=4 spool_id=10 rfid=920.0g")   # IN-1805 2a: compared, never written
    assert json.loads((tmp_path / "gauge_stuck.json").read_text()) == {}
    assert _has_log(app, "RFID_GAUGE_STUCK_CLEARED slot=4 spool_id=10")


def test_a_swapped_in_spool_has_no_mark(tmp_path):
    app = _stuck_app(tmp_path, remain=39, spoolman=500.0)
    app._gauge_marks()["98"] = 100.0           # the stuck spool, now out of this slot
    app._reconcile_rfid_weights()              # slot 4 holds spool 10: reconciles normally
    assert app._patch_calls == [] and _has_log(app, "RFID_WEIGHT_GAUGE_DIFF slot=4 spool_id=10 rfid=390.0g")   # IN-1805 2a: compared, never written


def test_the_finish_marks_spools_whose_gauge_fell_back_to_the_slicer(monkeypatch, tmp_path):
    decisions = [
        SlotDecision(slot=3, spool_id=98, consumption_g=65.51, method="3mf",
                     skip_reason="RFID_DELTA_ZERO_SLICER_FALLBACK", confidence="high"),
        SlotDecision(slot=4, spool_id=124, consumption_g=2.29, method="3mf", skip_reason=None, confidence="high"),
    ]
    monkeypatch.setattr(consumption_engine, "decide_consumption", lambda *a, **k: decisions)
    app = _TestableUsageSync(
        state_map={"input_text.ams_slot_3_spool_id": "98", "input_text.ams_slot_4_spool_id": "124"},
        args={"lifecycle_phase1_enabled": True, "lifecycle_phase2_enabled": True},
    )
    app._gauge_stuck_path = tmp_path / "gauge_stuck.json"
    app._state_map[f"{app._tray_entity_by_slot[3]}::remain"] = 100
    app._job_key = "r4b_sign"
    app._start_snapshot = {3: 1000.0, 4: 991.0}
    app._spool_id_snapshot = {3: 98, 4: 124}
    app._trays_used = {3, 4}
    app._print_active = True
    app._do_finish("finish")
    assert app._gauge_marks() == {"98": 100.0}


# ── IN-1170 option B (chat 08:09 11-14): a full gauge with real usage in Spoolman is stuck, with no fallback on record ──
def _full_app(tmp_path, spoolman, used, initial=1000.0, remain=100):
    app = _stuck_app(tmp_path, remain=remain, spoolman=spoolman)

    def _get(path):
        if "/api/v1/spool/10" in path:
            d = {"id": 10, "remaining_weight": spoolman, "initial_weight": initial}
            if used is not None:
                d["used_weight"] = used
            return d
        return {"remaining_weight": 100}
    app._spoolman_get_override = _get
    return app


def test_full_gauge_with_spoolman_usage_is_marked_and_not_reset(tmp_path):
    # spool 10 after the 11-14 00:59 Cube A print: 959.79 in Spoolman, gauge still 100%
    app = _full_app(tmp_path, spoolman=959.8, used=40.2)
    app._reconcile_rfid_weights()
    assert app._patch_calls == []
    assert app._gauge_marks() == {"10": 100.0}
    assert json.loads((tmp_path / "gauge_stuck.json").read_text()) == {"10": 100.0}
    assert _has_log(app, "RFID_GAUGE_STUCK_FULL slot=4 spool_id=10")


def test_once_marked_later_reconciles_keep_spoolman(tmp_path):
    app = _full_app(tmp_path, spoolman=934.5, used=65.5)
    for _ in range(3):
        app._reconcile_rfid_weights()
    assert app._patch_calls == []
    assert _has_log(app, "RFID_GAUGE_STUCK slot=4 spool_id=10")


def test_a_genuinely_new_full_spool_is_not_marked(tmp_path):
    app = _full_app(tmp_path, spoolman=1000.0, used=0.0)
    app._reconcile_rfid_weights()
    assert app._patch_calls == []
    assert app._gauge_marks() == {}
    assert _has_log(app, "RFID_WEIGHT_MATCH slot=4 spool_id=10")


def test_a_new_spool_with_only_a_purge_used_is_not_marked(tmp_path):
    # 2 g or less is a purge/tip, not a stuck gauge; the gauge's 10 g resolution can't show it anyway
    app = _full_app(tmp_path, spoolman=992.0, used=2.0, initial=994.0)
    app._reconcile_rfid_weights()
    assert app._gauge_marks() == {}
    assert app._patch_calls == [] and _has_log(app, "RFID_WEIGHT_GAUGE_DIFF slot=4 spool_id=10 rfid=1000.0g")   # IN-1805 2a: compared, never written


def test_a_spool_rfid_wins_just_reset_is_not_marked_until_corrected(tmp_path):
    # the known limit: after the reset Spoolman shows full and 0 used, so nothing tells it apart from a new spool.
    app = _full_app(tmp_path, spoolman=1000.0, used=0.0)
    app._reconcile_rfid_weights()
    assert app._gauge_marks() == {} and app._patch_calls == []
    # the print-ops EDIT puts the real value back; the next reconcile marks it and keeps it
    corrected = _full_app(tmp_path, spoolman=959.8, used=40.2)
    corrected._reconcile_rfid_weights()
    assert corrected._patch_calls == []
    assert corrected._gauge_marks() == {"10": 100.0}


def test_used_falls_back_to_initial_minus_remaining(tmp_path):
    app = _full_app(tmp_path, spoolman=959.8, used=None, initial=1000.0)
    app._reconcile_rfid_weights()
    assert app._patch_calls == [] and app._gauge_marks() == {"10": 100.0}


def test_unknown_usage_doesnt_mark_the_spool(tmp_path):
    app = _stuck_app(tmp_path, remain=100, spoolman=959.8)   # helper's spool dict has no used/initial weight
    app._reconcile_rfid_weights()
    assert app._gauge_marks() == {}
    assert app._patch_calls == [] and _has_log(app, "RFID_WEIGHT_GAUGE_DIFF slot=4 spool_id=10 rfid=1000.0g")   # IN-1805 2a: compared, never written


def test_a_gauge_below_full_is_not_marked(tmp_path):
    app = _full_app(tmp_path, spoolman=959.8, used=40.2, remain=99)
    app._reconcile_rfid_weights()
    assert app._gauge_marks() == {}
    assert app._patch_calls == [] and _has_log(app, "RFID_WEIGHT_GAUGE_DIFF slot=4 spool_id=10 rfid=990.0g")   # IN-1805 2a: compared, never written


def test_the_full_mark_clears_when_the_gauge_moves(tmp_path):
    app = _full_app(tmp_path, spoolman=959.8, used=40.2)
    app._reconcile_rfid_weights()
    app._state_map[f"{app._tray_entity_by_slot[4]}::remain"] = 95   # the AMS re-read the tag
    app._reconcile_rfid_weights()
    assert app._gauge_marks() == {}
    assert app._patch_calls == [] and _has_log(app, "RFID_WEIGHT_GAUGE_DIFF slot=4 spool_id=10 rfid=950.0g")   # IN-1805 2a: compared, never written
    assert _has_log(app, "RFID_GAUGE_STUCK_CLEARED slot=4 spool_id=10")


def test_dry_run_keeps_the_mark_in_memory_but_writes_no_file(tmp_path):
    # IN-1175 (gate on hac#76): dry run writes nothing, not even Filament IQ's own gauge_stuck.json
    app = _stuck_app(tmp_path)
    app.dry_run = True
    app._mark_gauge_stuck(4, 10)
    assert not (tmp_path / "gauge_stuck.json").exists()
    assert app._gauge_marks() == {"10": 100.0}
    app._reconcile_rfid_weights()
    assert app._patch_calls == [] and _has_log(app, "RFID_GAUGE_STUCK_DRYRUN")


def test_dry_run_clearing_a_mark_leaves_the_file_alone(tmp_path):
    app = _stuck_app(tmp_path)
    app._mark_gauge_stuck(4, 10)                     # a real run saved it
    app.dry_run = True
    app._state_map[f"{app._tray_entity_by_slot[4]}::remain"] = 92
    app._reconcile_rfid_weights()
    assert json.loads((tmp_path / "gauge_stuck.json").read_text()) == {"10": 100.0}


# ── IN-1805 2a: the one gauge write left is the seed of a spool Spoolman has never charged ──
# Jerry's "1A" keeps "new RFID spools are still seeded from the gauge". The post-print check was the only place that
# did it, so it seeds exactly once: Spoolman shows nothing used (remaining = initial). After that it only compares.

def _two_readings(app):
    """IN-1805 2b-2: a seed needs two agreeing readings at least 10 minutes apart (tests/test_two_signal.py)."""
    import datetime
    t0 = datetime.datetime(2026, 12, 15, 22, 0, tzinfo=datetime.timezone.utc)
    app._now_utc = lambda: t0
    app._reconcile_rfid_weights()
    app._now_utc = lambda: t0 + datetime.timedelta(minutes=10)
    app._reconcile_rfid_weights()


def test_a_never_charged_spool_is_seeded_from_the_gauge(tmp_path):
    app = _full_app(tmp_path, spoolman=1000.0, used=0.0, remain=60)
    _two_readings(app)
    assert [(c["spool_id"], c["data"]) for c in app._patch_calls] == [(10, {"remaining_weight": 600.0})]
    assert _has_log(app, "RFID_WEIGHT_SEEDED slot=4 spool_id=10 rfid=600.0g spoolman_was=1000.0g")


@pytest.mark.parametrize("used", [10.0, 0.5, None])
def test_a_charged_or_unknown_spool_is_never_seeded(tmp_path, used):
    app = _full_app(tmp_path, spoolman=1000.0, used=used, initial=1000.0 if used is not None else None, remain=60)
    app._reconcile_rfid_weights()
    assert app._patch_calls == []
    assert not _has_log(app, "RFID_WEIGHT_SEEDED")
    assert _has_log(app, "RFID_WEIGHT_DISAGREE slot=4 spool_id=10 rfid=600.0g")


def test_a_seed_in_dry_run_writes_nothing(tmp_path):
    app = _full_app(tmp_path, spoolman=1000.0, used=0.0, remain=60)
    app.dry_run = True
    _two_readings(app)
    assert app._patch_calls == []
    assert _has_log(app, "RFID_WEIGHT_SEED_DRYRUN slot=4 spool_id=10 rfid=600.0g")


def test_a_failed_seed_is_logged(tmp_path):
    app = _full_app(tmp_path, spoolman=1000.0, used=0.0, remain=60)
    app._spoolman_patch = lambda sid, data: None
    _two_readings(app)
    assert _has_log(app, "RFID_WEIGHT_SEED_FAILED slot=4 spool_id=10")


def test_a_gauge_reading_zero_never_seeds_a_spool_to_zero(tmp_path):
    """Gate follow-up on #170: remaining -> 0 is a destructive write (Jerry's '2 yes'); one 0 % reading on a spool
    nothing was ever charged to is a bad read, not an empty spool. No write; it is reported as a disagreement."""
    app = _full_app(tmp_path, spoolman=1000.0, used=0.0, remain=0)
    app._reconcile_rfid_weights()
    assert app._patch_calls == []
    assert not _has_log(app, "RFID_WEIGHT_SEEDED")
    assert _has_log(app, "RFID_WEIGHT_DISAGREE slot=4 spool_id=10 rfid=0.0g spoolman=1000.0g")


def test_a_gauge_above_the_new_spools_weight_never_seeds_upward(tmp_path):
    """Gate follow-up on #170 at aa137a2d: a never-charged spool sits at its initial weight, so a gauge reading above
    it (a 750 g spool on a 1000 g tray reading 100 %) is not a seed: no write, the gap is only reported."""
    app = _full_app(tmp_path, spoolman=750.0, used=0.0, initial=750.0, remain=100)
    app._reconcile_rfid_weights()
    assert app._patch_calls == []
    assert not _has_log(app, "RFID_WEIGHT_SEEDED")
    assert _has_log(app, "RFID_WEIGHT_DISAGREE slot=4 spool_id=10 rfid=1000.0g spoolman=750.0g")


def test_after_the_seed_the_spool_is_only_compared(tmp_path):
    """Gate follow-up on #170: once seeded, Spoolman shows used above 0 and a later check writes nothing."""
    app = _full_app(tmp_path, spoolman=1000.0, used=0.0, remain=60)
    _two_readings(app)
    assert [c["data"] for c in app._patch_calls] == [{"remaining_weight": 600.0}]
    later = _full_app(tmp_path, spoolman=600.0, used=400.0, remain=52)   # what Spoolman shows after the seed
    later._reconcile_rfid_weights()
    assert later._patch_calls == []
    assert _has_log(later, "RFID_WEIGHT_GAUGE_DIFF slot=4 spool_id=10 rfid=520.0g spoolman=600.0g")
