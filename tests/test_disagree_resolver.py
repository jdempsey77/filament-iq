"""IN-1805 2b-3: every open Disagree record resolves by rule, automatically (Jerry 12-15 21:17: no human tap).

R1 the gauge proves itself: same tray uuid, at least 3 idle readings at least 10 min apart spanning at least 30 min,
   all within one gauge step, and since the record opened a print on this spool whose gauge drop matched its slicer
   grams within 15 % (or 20 g), and dropped at least one gauge step (a frozen gauge tracks nothing). Spoolman takes the gauge; owed grams are dropped (the gauge already holds them).
R2 the gap closes: the gauge is back within the 15 % band of Spoolman. Spoolman keeps its number; owed grams are
   charged with one /use.
R3 a weigh: Spoolman's number changed by a write that wasn't ours (print-ops weigh or an EDIT). It stands; owed
   grams are dropped.
Never: a resolve that sets remaining to 0 (R1 needs a gauge above 0; R2 waits if the charge would reach 0).
"""
import datetime

import pytest

from filament_iq.disagree_ledger import DisagreeLedger, REASON_GAUGE, REASON_ZERO, evaluate

T0 = datetime.datetime(2026, 12, 15, 22, 0, tzinfo=datetime.timezone.utc)


def _iso(minutes):
    return (T0 + datetime.timedelta(minutes=minutes)).isoformat()


def _ledger(tmp_path, spoolman_g=0.0, gauge_g=420.0, owed=11.07, uuid="A" * 32):
    led = DisagreeLedger(tmp_path / "d.json")
    if owed:
        led.add_owed(99, "job_a", owed, _iso(0), slot=1, tray_uuid=uuid, gauge_g=gauge_g, spoolman_g=spoolman_g)
    else:
        led.note(99, REASON_GAUGE, _iso(0), slot=1, tray_uuid=uuid, gauge_g=gauge_g, spoolman_g=spoolman_g)
    return led


def _ev(led, minutes, gauge_g=420.0, spoolman_g=0.0, uuid="A" * 32, tray_weight=1000.0):
    return evaluate(led.get(99), _iso(minutes), gauge_g=gauge_g, spoolman_g=spoolman_g, tray_uuid=uuid,
                    tray_weight=tray_weight)


def _readings(led, minutes_list, g=420.0, uuid="A" * 32):
    for m in minutes_list:
        led.add_reading(99, _iso(m), g, uuid)


# ── readings ─────────────────────────────────────────────────────────

def test_readings_closer_than_ten_minutes_are_not_kept(tmp_path):
    led = _ledger(tmp_path)
    _readings(led, [0, 5, 10, 12, 20])
    assert [r[1] for r in led.get(99)["readings"]] == [420.0, 420.0, 420.0]


def test_a_reading_off_by_more_than_a_step_starts_the_run_over(tmp_path):
    led = _ledger(tmp_path)
    _readings(led, [0, 10])
    led.add_reading(99, _iso(20), 390.0, "A" * 32)
    assert [r[1] for r in led.get(99)["readings"]] == [390.0]


def test_a_new_tray_uuid_starts_the_run_over(tmp_path):
    led = _ledger(tmp_path)
    _readings(led, [0, 10])
    led.add_reading(99, _iso(20), 420.0, "B" * 32)
    rec = led.get(99)
    assert len(rec["readings"]) == 1 and rec["tray_uuid"] == "B" * 32 and rec["tracked"] is None


def test_a_tracked_print_clears_the_readings(tmp_path):
    led = _ledger(tmp_path)
    _readings(led, [0, 10, 20, 30])
    assert led.note_print(99, _iso(40), drop_g=40.0, slicer_g=38.0) is True
    rec = led.get(99)
    assert rec["readings"] == [] and rec["tracked"] == _iso(40)


@pytest.mark.parametrize("drop, slicer, ok", [
    (40.0, 38.0, True),        # within 15 %
    (10.0, 11.07, True),       # one gauge step on an 11 g print: within the 20 g floor
    (0.0, 11.07, False),       # the gauge never moved: a frozen gauge proves nothing (IN-1170)
    (0.0, 20.0, False),        # not even when the floor would cover the gap
    (60.0, 38.0, False),       # 22 g off on 38 g
    (300.0, 200.0, False),     # 50 % off
    (170.0, 200.0, True),      # 15 % exactly
])
def test_tracking_tolerance(tmp_path, drop, slicer, ok):
    led = _ledger(tmp_path)
    assert led.note_print(99, _iso(40), drop_g=drop, slicer_g=slicer) is ok
    assert (led.get(99)["tracked"] is not None) is ok


# ── R1 ───────────────────────────────────────────────────────────────

def test_r1_needs_a_tracked_print(tmp_path):
    led = _ledger(tmp_path)
    _readings(led, [10, 20, 30, 40])
    assert _ev(led, 40) is None


def test_r1_resolves_on_a_tracked_print_and_stable_readings(tmp_path):
    led = _ledger(tmp_path)
    led.note_print(99, _iso(5), drop_g=10.0, slicer_g=11.07)
    _readings(led, [10, 20, 30, 40])
    v = _ev(led, 40)
    assert v["rule"] == "R1" and v["set_remaining_g"] == 420.0 and v["charge_g"] == 0.0
    assert v["dropped_owed_g"] == 11.07


def test_r1_needs_thirty_minutes_of_readings(tmp_path):
    led = _ledger(tmp_path)
    led.note_print(99, _iso(5), drop_g=10.0, slicer_g=11.07)
    _readings(led, [10, 20, 30])                       # 3 readings, 20 min
    assert _ev(led, 30) is None


def test_r1_never_takes_a_gauge_of_zero(tmp_path):
    led = _ledger(tmp_path, gauge_g=0.0, spoolman_g=500.0, owed=0)
    led.note_print(99, _iso(5), drop_g=10.0, slicer_g=11.07)
    _readings(led, [10, 20, 30, 40], g=0.0)
    assert _ev(led, 40, gauge_g=0.0, spoolman_g=500.0) is None


def test_r1_waits_when_the_tray_changed(tmp_path):
    led = _ledger(tmp_path)
    led.note_print(99, _iso(5), drop_g=10.0, slicer_g=11.07)
    _readings(led, [10, 20, 30, 40])
    assert _ev(led, 40, uuid="B" * 32) is None


# ── R2 ───────────────────────────────────────────────────────────────

def test_r2_the_gap_closing_charges_the_owed_grams(tmp_path):
    led = _ledger(tmp_path, spoolman_g=500.0, gauge_g=200.0, owed=0)
    led.add_owed(99, "job_b", 12.0, _iso(1))
    v = _ev(led, 20, gauge_g=470.0, spoolman_g=500.0)
    assert v["rule"] == "R2" and v["charge_g"] == 12.0 and v["set_remaining_g"] is None


def test_r2_waits_when_the_charge_would_reach_zero(tmp_path):
    led = _ledger(tmp_path, spoolman_g=10.0, gauge_g=200.0, owed=0)
    led.add_owed(99, "job_b", 12.0, _iso(1))
    assert _ev(led, 20, gauge_g=10.0, spoolman_g=10.0) is None


def test_no_gauge_no_r1_or_r2(tmp_path):
    led = _ledger(tmp_path)
    assert _ev(led, 40, gauge_g=None) is None


# ── R3 ───────────────────────────────────────────────────────────────

def test_r3_an_outside_write_settles_it(tmp_path):
    led = _ledger(tmp_path)                                    # Spoolman was 0 when the record saw it
    v = _ev(led, 20, spoolman_g=436.0)                         # a weigh: 436 g
    assert v["rule"] == "R3" and v["set_remaining_g"] is None and v["charge_g"] == 0.0
    assert v["dropped_owed_g"] == 11.07


def test_our_own_charge_is_not_a_weigh(tmp_path):
    led = _ledger(tmp_path, spoolman_g=500.0, gauge_g=200.0, owed=0)
    led.saw_spoolman(99, 460.0, _iso(10))                     # a print charged 40 g through /use
    assert _ev(led, 20, gauge_g=200.0, spoolman_g=460.0) is None


def test_r3_works_without_a_gauge(tmp_path):
    led = DisagreeLedger(tmp_path / "d.json")
    led.add_owed(99, "job_a", 11.07, _iso(0), slot=3, spoolman_g=0.0)      # non-RFID at 0
    v = evaluate(led.get(99), _iso(20), gauge_g=None, spoolman_g=250.0, tray_uuid="", tray_weight=1000.0)
    assert v["rule"] == "R3"


# ── closing ──────────────────────────────────────────────────────────

def test_close_removes_the_record_and_survives_a_restart(tmp_path):
    led = _ledger(tmp_path)
    closed = led.close(99)
    assert closed["spool_id"] == 99 and led.get(99) is None
    assert DisagreeLedger(tmp_path / "d.json").get(99) is None


# ── usage sync: the tick and applying a verdict ──────────────────────

from conftest import SpoolmanRecorder                                              # noqa: E402
from filament_iq.consumption_engine import SlotDecision                            # noqa: E402
from test_ams_print_usage_sync import _TestableUsageSync, _has_log, _rfid_tag_uid_for_slots   # noqa: E402

UUID = "C482963767A24ACBB858F95D4376A2E5"


def _usage(tmp_path, spoolman_g=0.0, remain=42, owed=11.07, tracked=True):
    app = _TestableUsageSync(state_map={"input_text.ams_slot_1_spool_id": "99",
                                        "input_boolean.filament_iq_print_active": "off"})
    app._state_map.update(_rfid_tag_uid_for_slots(app, [1]))
    ent = app._tray_entity_by_slot[1]
    app._state_map.update({f"{ent}::remain": remain, f"{ent}::tray_weight": 1000, f"{ent}::tray_uuid": UUID})
    app._disagree_path = tmp_path / "disagree.json"
    app._clock = T0
    app._now_utc = lambda: app._clock
    state = {"remaining": spoolman_g}
    app._spoolman_get_override = lambda path: {"id": 99, "remaining_weight": state["remaining"]}
    rec = SpoolmanRecorder()
    app._spoolman_use, app._spoolman_patch = rec.use, rec.patch
    led = app._disagree_ledger()
    led.add_owed(99, "job_a", owed, _iso(0), slot=1, tray_uuid=UUID, gauge_g=remain * 10.0, spoolman_g=spoolman_g)
    if tracked:
        led.note_print(99, _iso(1), drop_g=10.0, slicer_g=11.07)
    return app, rec, state


def _ticks(app, n):
    for _ in range(n):
        app._clock += datetime.timedelta(minutes=10)
        app._disagree_tick({})


def test_the_tick_resolves_r1_with_one_patch_and_closes_the_record(tmp_path):
    app, rec, _ = _usage(tmp_path)
    _ticks(app, 4)
    assert [(c["spool_id"], c["payload"]) for c in rec.patch_calls] == [(99, {"remaining_weight": 420.0})]
    assert rec.use_count == 0
    assert app._disagree_ledger().get(99) is None
    assert _has_log(app, "DISAGREE_RESOLVED rule=R1 slot=1 spool_id=99 set_remaining_g=420.0")


def test_without_tracking_the_tick_never_writes(tmp_path):
    app, rec, _ = _usage(tmp_path, tracked=False)
    _ticks(app, 8)
    assert rec.patch_calls == [] and app._disagree_ledger().get(99) is not None


def test_a_failed_r1_write_keeps_the_record(tmp_path):
    app, _, _ = _usage(tmp_path)
    app._spoolman_patch = lambda sid, data: None
    _ticks(app, 4)
    assert app._disagree_ledger().get(99) is not None
    assert _has_log(app, "DISAGREE_RESOLVE_FAILED rule=R1")


def test_dry_run_resolves_nothing(tmp_path):
    app, rec, _ = _usage(tmp_path)
    app.dry_run = True
    app._disagree_ledger().dry_run = True
    _ticks(app, 4)
    assert rec.patch_calls == [] and app._disagree_ledger().get(99) is not None
    assert _has_log(app, "DISAGREE_RESOLVE_DRYRUN rule=R1")


def test_no_reading_while_printing(tmp_path):
    app, rec, _ = _usage(tmp_path)
    app._state_map["input_boolean.filament_iq_print_active"] = "on"
    _ticks(app, 6)
    assert app._disagree_ledger().get(99)["readings"] == [] and rec.patch_calls == []


def test_a_spool_out_of_its_slot_waits(tmp_path):
    app, rec, _ = _usage(tmp_path)
    app._state_map["input_text.ams_slot_1_spool_id"] = "0"
    _ticks(app, 6)
    assert app._disagree_ledger().get(99)["readings"] == [] and rec.patch_calls == []


def test_r2_on_the_tick_charges_the_owed_grams_once(tmp_path):
    app, rec, state = _usage(tmp_path, spoolman_g=450.0, remain=20, tracked=False)   # gauge 200 vs 450: open
    app._state_map[f"{app._tray_entity_by_slot[1]}::remain"] = 44                    # back to 440 g: in the band
    _ticks(app, 1)
    rec.assert_used(99, 11.07)
    assert rec.use_count == 1 and app._disagree_ledger().get(99) is None
    assert _has_log(app, "DISAGREE_RESOLVED rule=R2")


def test_a_weigh_before_the_next_print_settles_it_r3(tmp_path):
    app, rec, state = _usage(tmp_path)
    state["remaining"] = 436.0                                       # print-ops weigh
    app._execute_writes([SlotDecision(slot=1, spool_id=99, consumption_g=5.0, method="3mf",
                                      skip_reason=None, confidence="high")], "job_b")
    assert _has_log(app, "DISAGREE_RESOLVED rule=R3 slot=1 spool_id=99")
    assert app._disagree_ledger().get(99) is None
    rec.assert_used(99, 5.0)                                         # the new print charges normally


def test_our_own_charge_does_not_close_the_record(tmp_path):
    app, rec, state = _usage(tmp_path, spoolman_g=800.0, remain=42, owed=0.0, tracked=False)
    rec.set_use_response(99, remaining=760.0)
    app._execute_writes([SlotDecision(slot=1, spool_id=99, consumption_g=40.0, method="3mf",
                                      skip_reason=None, confidence="high")], "job_b")
    state["remaining"] = 760.0
    _ticks(app, 1)
    assert app._disagree_ledger().get(99) is not None
    assert not _has_log(app, "rule=R3")


# ── #173 gate follow-ups ─────────────────────────────────────────────

def test_r2_a_charge_over_half_of_spoolman_needs_stable_readings(tmp_path):
    # Decide 2: a charge above half of what Spoolman holds is destructive-size, so one in-band reading isn't enough
    led = _ledger(tmp_path, spoolman_g=100.0, gauge_g=400.0, owed=0)
    led.add_owed(99, "job_b", 60.0, _iso(1))
    assert _ev(led, 20, gauge_g=90.0, spoolman_g=100.0) is None
    _readings(led, [20, 30, 40, 50], g=90.0)
    v = _ev(led, 50, gauge_g=90.0, spoolman_g=100.0)
    assert v["rule"] == "R2" and v["charge_g"] == 60.0


def test_r2_a_charge_of_half_or_less_needs_one_reading(tmp_path):
    led = _ledger(tmp_path, spoolman_g=100.0, gauge_g=400.0, owed=0)
    led.add_owed(99, "job_b", 50.0, _iso(1))
    assert _ev(led, 20, gauge_g=90.0, spoolman_g=100.0)["rule"] == "R2"


def test_a_record_with_bad_readings_is_dropped(tmp_path):
    import json
    good = {"spool_id": 99, "owed": [], "reasons": [], "readings": [[_iso(0), 400.0]], "tracked": None}
    bad = {"spool_id": 98, "owed": [], "reasons": [], "readings": [[_iso(0), "four hundred"]]}
    (tmp_path / "d.json").write_text(json.dumps({"98": bad, "99": good}))
    led = DisagreeLedger(tmp_path / "d.json")
    assert list(led.records()) == ["99"] and led.dropped == ["98"]


def test_a_seed_write_is_ours_not_a_weigh(tmp_path):
    app, rec, state = _usage(tmp_path, spoolman_g=800.0, remain=42, owed=0.0, tracked=False)
    app._seed_rfid_weight(1, 99, 420.0, 800.0)
    assert app._disagree_ledger().get(99)["spoolman_g"] == 420.0
    state["remaining"] = 420.0
    _ticks(app, 1)
    assert not _has_log(app, "rule=R3")


def test_a_swap_charge_is_ours_not_a_weigh(tmp_path):
    app, rec, state = _usage(tmp_path, spoolman_g=297.0, remain=42, owed=0.0, tracked=False)
    rec.set_use_response(99, remaining=0.0)
    app._job_key = "swap_job"
    app._start_snapshot = {1: 297.0}
    app._spool_id_snapshot = {1: 99}
    app._start_tray_uuid = {1: "B" * 32}                              # another tag at start: a swap
    app._trays_used = {1}
    app._print_active = True
    app._do_finish("finish")
    assert any("SPOOL_SWAP_DETECTED" in m for m, _ in app._log_calls)
    assert app._disagree_ledger().get(99)["spoolman_g"] == 0.0


# ── #173 re-gate: the tick keeps the reconcile's gauge guards ─────────

def _guard_weight_reconcile_off(app):
    app._weight_reconcile_enabled = False


def _guard_ran_out(app):
    app._state_map["input_boolean.ams_slot_1_ran_out"] = "on"


def _guard_stuck(app):
    app._gauge_stuck_path = app._disagree_path.parent / "gauge_stuck.json"
    app._mark_gauge_stuck(1, 99)              # marked at today's reading, which doesn't move in _usage


def _guard_remain_disabled(app):
    app._state_map[f"{app._tray_entity_by_slot[1]}::remain_enabled"] = False


@pytest.mark.parametrize("guard", [_guard_weight_reconcile_off, _guard_ran_out, _guard_stuck, _guard_remain_disabled])
def test_the_tick_never_uses_a_gauge_the_reconcile_would_not(tmp_path, guard):
    app, rec, _ = _usage(tmp_path)              # R1 would resolve after 4 ticks (the test above)
    guard(app)
    _ticks(app, 4)
    assert rec.patch_calls == [] and rec.use_count == 0
    assert app._disagree_ledger().get(99) is not None
    assert not app._disagree_ledger().get(99).get("readings")


@pytest.mark.parametrize("guard", [_guard_weight_reconcile_off, _guard_ran_out, _guard_stuck, _guard_remain_disabled])
def test_a_guarded_gauge_still_lets_a_weigh_settle_it(tmp_path, guard):
    app, rec, state = _usage(tmp_path)
    guard(app)
    state["remaining"] = 436.0                  # print-ops weigh: R3 uses no gauge
    _ticks(app, 1)
    assert app._disagree_ledger().get(99) is None and rec.patch_calls == []


def test_a_finish_that_stops_early_leaves_no_tracking(tmp_path):
    app, _, _ = _usage(tmp_path)
    app._finish_tracking = {99: (1, 10.0, 11.07)}

    def _boom(status):
        raise RuntimeError("stopped part way")
    app._do_finish_phases = _boom
    with pytest.raises(RuntimeError):
        app._do_finish("finish")
    assert app._finish_tracking == {}


def test_r1_never_writes_zero_from_a_stored_zero_reading(tmp_path):
    # #173 round 3: readings at 0 % then a gauge at 1 % (10 g) sit within one step, so the run looks stable;
    # R1 would set remaining to the stored 0 g. Every reading in the run must be above 0.
    led = _ledger(tmp_path, gauge_g=0.0, spoolman_g=500.0, owed=0)
    led.note_print(99, _iso(5), drop_g=10.0, slicer_g=11.07)
    _readings(led, [10, 20, 30, 40], g=0.0)
    assert _ev(led, 45, gauge_g=10.0, spoolman_g=500.0) is None


def test_r1_waits_while_a_zero_reading_is_in_the_run(tmp_path):
    led = _ledger(tmp_path, gauge_g=0.0, spoolman_g=500.0, owed=0)
    led.note_print(99, _iso(5), drop_g=10.0, slicer_g=11.07)
    _readings(led, [10, 20], g=0.0)
    _readings(led, [30, 40, 50], g=10.0)               # within one step of 0 g, so the run goes on
    assert _ev(led, 50, gauge_g=10.0, spoolman_g=500.0) is None


def test_the_open_long_note_logs_once_per_record(tmp_path):
    app, _, _ = _usage(tmp_path, tracked=False)
    app._clock += datetime.timedelta(days=7)
    _ticks(app, 3)
    assert sum("DISAGREE_OPEN_LONG" in m for m, _ in app._log_calls) == 1
