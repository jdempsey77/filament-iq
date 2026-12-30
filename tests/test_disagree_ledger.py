"""IN-1805 2b-1: the Disagree + owed ledger.

A spool whose gauge and Spoolman disagree, or whose print met a Spoolman 0, gets one record (per spool, never per
slot). Decide 3A: a print on a spool Spoolman shows at 0 is held as owed on that record, not charged (Spoolman has
no clamp, so a /use would go negative) and not dropped (the old USAGE_DEPLETED_SKIP). Nothing here writes Spoolman."""
import json

import pytest

from conftest import SpoolmanRecorder
from filament_iq.consumption_engine import SlotDecision
from filament_iq.disagree_ledger import DisagreeLedger, REASON_GAUGE, REASON_HELD, REASON_ZERO
from test_ams_print_usage_sync import _TestableUsageSync, _has_log, _reconcile_app, _rfid_tag_uid_for_slots

T0, T1 = "2026-12-15T21:00:00+00:00", "2026-12-15T22:00:00+00:00"


# ── the ledger itself ────────────────────────────────────────────────

def test_a_record_opens_once_and_keeps_every_reason(tmp_path):
    led = DisagreeLedger(tmp_path / "d.json")
    rec, opened = led.note(99, REASON_GAUGE, T0, slot=1, gauge_g=420, spoolman_g=0)
    assert opened and rec["since"] == T0
    rec, opened = led.note(99, REASON_HELD, T1, slot=1, gauge_g=410)
    assert not opened
    assert rec["reasons"] == [REASON_GAUGE, REASON_HELD]
    assert (rec["since"], rec["updated"], rec["gauge_g"], rec["spoolman_g"]) == (T0, T1, 410.0, 0.0)


def test_owed_grams_are_held_once_per_print(tmp_path):
    led = DisagreeLedger(tmp_path / "d.json")
    _, added, opened = led.add_owed(99, "job_a", 11.07, T0, slot=1)
    assert added and opened
    _, added, opened = led.add_owed(99, "job_a", 11.07, T1, slot=1)       # a retried finish
    assert not added and not opened
    led.add_owed(99, "job_b", 5.0, T1, slot=1)
    assert led.owed_g(99) == 16.07
    assert led.get(99)["reasons"] == [REASON_ZERO]


def test_the_record_follows_the_spool_not_the_slot(tmp_path):
    led = DisagreeLedger(tmp_path / "d.json")
    led.add_owed(99, "job_a", 11.07, T0, slot=1, tray_uuid="A" * 32)
    led.add_owed(99, "job_b", 2.0, T1, slot=3)
    assert set(led.records()) == {"99"}
    assert led.get(99)["slot"] == 3 and led.get(99)["tray_uuid"] == "A" * 32
    assert led.owed_g(99) == 13.07


def test_records_survive_a_restart(tmp_path):
    DisagreeLedger(tmp_path / "d.json").add_owed(99, "job_a", 11.07, T0, slot=1)
    again = DisagreeLedger(tmp_path / "d.json")
    assert again.owed_g(99) == 11.07
    _, added, opened = again.add_owed(99, "job_a", 11.07, T1)
    assert not added and not opened


def test_dry_run_writes_no_file(tmp_path):
    led = DisagreeLedger(tmp_path / "d.json", dry_run=True)
    led.add_owed(99, "job_a", 11.07, T0)
    assert led.owed_g(99) == 11.07                    # held in memory, as a real run would decide
    assert not (tmp_path / "d.json").exists()


@pytest.mark.parametrize("raw", ["not json", "[1, 2]", json.dumps({"99": {"owed": "x", "reasons": []}})])
def test_a_bad_file_reads_as_no_records(tmp_path, raw):
    (tmp_path / "d.json").write_text(raw)
    assert DisagreeLedger(tmp_path / "d.json").records() == {}


@pytest.mark.parametrize("rec", [
    {"owed": [{"job": "a", "g": "11 g"}], "reasons": []},
    {"owed": [{"job": "a", "g": True}], "reasons": []},
    {"owed": [], "reasons": [], "gauge_g": "high"},
    {"owed": [], "reasons": [], "spoolman_g": [1]},
])
def test_a_record_with_a_non_number_is_dropped_and_named(tmp_path, rec):
    # #171 gate: a non-number would raise later, inside _execute_writes, and stop the other slots' charges
    good = {"spool_id": 99, "owed": [{"job": "b", "g": 5.0}], "reasons": [], "gauge_g": 400.0, "spoolman_g": None}
    (tmp_path / "d.json").write_text(json.dumps({"98": rec, "99": good}))
    led = DisagreeLedger(tmp_path / "d.json")
    assert list(led.records()) == ["99"] and led.owed_g(99) == 5.0
    assert led.dropped == ["98"]


def test_a_failed_save_is_reported(tmp_path):
    led = DisagreeLedger(tmp_path / "missing-dir" / "d.json")
    led.note(99, REASON_GAUGE, T0)
    assert led.save_error


def test_an_unknown_reason_is_refused(tmp_path):
    with pytest.raises(ValueError):
        DisagreeLedger(tmp_path / "d.json").note(99, "because", T0)


# ── usage sync: a print on a spool Spoolman shows at 0 (Decide 3A) ───

def _zero_app(tmp_path, rfid=True, gauge="420.0"):
    app = _TestableUsageSync(state_map={"input_text.ams_slot_1_spool_id": "99"}, args={})
    if rfid:
        app._state_map.update(_rfid_tag_uid_for_slots(app, [1]))
        app._state_map[app._fuel_gauge_pattern.format(slot=1)] = gauge
    app._disagree_path = tmp_path / "disagree.json"
    app._spoolman_get_override = lambda path: {"id": 99, "remaining_weight": 0.0}
    rec = SpoolmanRecorder()
    app._spoolman_use, app._spoolman_patch = rec.use, rec.patch
    return app, rec


def _d(grams=11.07):
    return SlotDecision(slot=1, spool_id=99, consumption_g=grams, method="3mf", skip_reason=None, confidence="high")


def _alerts(app):
    """Every bell entry or push (Jerry 12-15 21:30: none for a normal record)."""
    return [c for c in app._service_calls
            if c.get("service") in ("persistent_notification/create", "script/notify_jerry")
            or str(c.get("service", "")).startswith("notify/")]


def test_a_print_on_a_spoolman_zero_is_owed_not_dropped(tmp_path):
    app, rec = _zero_app(tmp_path)
    app._execute_writes([_d()], "job_a")
    assert rec.use_count == 0 and rec.patch_count == 0
    data = json.loads((tmp_path / "disagree.json").read_text())
    assert data["99"]["owed"][0]["g"] == 11.07 and data["99"]["gauge_g"] == 420.0 and data["99"]["spoolman_g"] == 0.0
    assert _has_log(app, "USAGE_OWED_HELD slot=1 spool_id=99 job_key=job_a owed_g=11.07 total_owed_g=11.07")
    assert _alerts(app) == []                 # 420 g apart is under half the tray: a log line, no alert


def test_a_retried_finish_holds_the_grams_once(tmp_path):
    app, _ = _zero_app(tmp_path)
    app._execute_writes([_d()], "job_a")
    app._execute_writes([_d()], "job_a")
    assert app._disagree_ledger().owed_g(99) == 11.07
    assert _has_log(app, "USAGE_OWED_ALREADY_HELD")


def test_a_second_print_adds_to_the_owed_grams(tmp_path):
    app, _ = _zero_app(tmp_path)
    app._execute_writes([_d()], "job_a")
    app._execute_writes([_d(4.0)], "job_b")
    assert app._disagree_ledger().owed_g(99) == 15.07


def test_a_non_rfid_spool_at_zero_is_owed_too(tmp_path):
    app, rec = _zero_app(tmp_path, rfid=False)
    app._execute_writes([_d()], "job_a")
    assert rec.use_count == 0
    rec_ = app._disagree_ledger().get(99)
    assert rec_["gauge_g"] is None and app._disagree_ledger().owed_g(99) == 11.07


def test_dry_run_holds_nothing(tmp_path):
    app, rec = _zero_app(tmp_path)
    app.dry_run = True
    app._execute_writes([_d()], "job_a")
    assert _has_log(app, "WOULD_PATCH") and not _has_log(app, "USAGE_OWED_HELD")
    assert not (tmp_path / "disagree.json").exists()


def test_the_ledger_follows_the_apps_live_dry_run(tmp_path):
    # #171 gate: the ledger kept the dry_run it was made with, so one made while paused never saved again
    app, rec = _zero_app(tmp_path)
    app.dry_run = True
    app._disagree_ledger()
    app.dry_run = False
    app._execute_writes([_d()], "job_a")
    assert json.loads((tmp_path / "disagree.json").read_text())["99"]["owed"][0]["g"] == 11.07


def test_dropped_records_are_logged_once(tmp_path):
    app, rec = _zero_app(tmp_path)
    (tmp_path / "disagree.json").write_text(json.dumps({"98": {"owed": [{"job": "a", "g": "x"}], "reasons": []}}))
    app._execute_writes([_d()], "job_a")
    app._execute_writes([_d()], "job_b")
    assert len([m for m, _ in app._log_calls if "DISAGREE_LEDGER_BAD_RECORDS spool_ids=98" in m]) == 1
    assert rec.use_calls == [] and app._disagree_ledger().owed_g(99) == 22.14     # the rest still runs


# ── usage sync: the depletion hold and 2a's disagreement open a record ───

def test_the_depletion_hold_opens_a_record_with_nothing_owed(tmp_path):
    app = _TestableUsageSync(state_map={"input_text.ams_slot_3_spool_id": "47"}, args={})
    app._state_map.update(_rfid_tag_uid_for_slots(app, [3]))
    app._state_map[app._tray_entity_by_slot[3]] = "PLA Basic"
    app._state_map[app._fuel_gauge_pattern.format(slot=3)] = "180.0"
    app._disagree_path = tmp_path / "disagree.json"
    rec = SpoolmanRecorder()
    app._spoolman_use, app._spoolman_patch = rec.use, rec.patch
    rec.set_use_response(47, remaining=0.0)
    app._execute_writes([SlotDecision(slot=3, spool_id=47, consumption_g=100.0, method="3mf",
                                      skip_reason=None, confidence="high")], "job_h")
    assert _has_log(app, "USAGE_DEPLETION_HELD")
    r = app._disagree_ledger().get(47)
    assert r["reasons"] == [REASON_HELD] and r["gauge_g"] == 180.0 and r["spoolman_g"] == 0.0
    assert app._disagree_ledger().owed_g(47) == 0.0              # its grams were charged


def test_a_gauge_disagreement_opens_a_record_and_writes_nothing(tmp_path):
    app = _reconcile_app(slot=1, spool_id=99, remain=42, tray_weight=1000, spoolman_remaining=800.0)
    app._disagree_path = tmp_path / "disagree.json"
    app._reconcile_rfid_weight_slot(1)
    assert app._patch_calls == []
    r = app._disagree_ledger().get(99)
    assert r["reasons"] == [REASON_GAUGE] and (r["gauge_g"], r["spoolman_g"]) == (420.0, 800.0)
    assert _has_log(app, "DISAGREE_OPENED slot=1 spool_id=99 reason=gauge_vs_spoolman")


def test_a_gap_inside_the_band_opens_no_record(tmp_path):
    app = _reconcile_app(slot=1, spool_id=99, remain=42, tray_weight=1000, spoolman_remaining=500.0)
    app._disagree_path = tmp_path / "disagree.json"
    app._reconcile_rfid_weight_slot(1)
    assert _has_log(app, "RFID_WEIGHT_GAUGE_DIFF")
    assert app._disagree_ledger().records() == {}


# ── alerts: only an egregious gap or a fault (Jerry 12-15 21:30) ─────

def test_an_egregious_gap_sends_one_push_naming_the_weigh(tmp_path):
    app, _ = _zero_app(tmp_path, gauge="900.0")          # 900 g apart on a 1 kg tray
    app._execute_writes([_d()], "job_a")
    app._execute_writes([_d(4.0)], "job_b")
    alerts = _alerts(app)
    assert len(alerts) == 1, alerts
    assert "weigh spool #99" in (alerts[0].get("title", "") + alerts[0].get("message", "")).lower()
    assert alerts[0].get("service") != "persistent_notification/create"          # a push, not a bell
    assert app._disagree_ledger().get(99)["pushed"]
    assert _has_log(app, "DISAGREE_EGREGIOUS slot=1 spool_id=99")


def test_a_push_suppressed_while_paused_is_sent_after_the_pause(tmp_path):
    # #171 re-gate: paused, fiq_notify sends nothing, so the record must not be marked as pushed
    app = _reconcile_app(slot=1, spool_id=99, remain=10, tray_weight=1000, spoolman_remaining=800.0)   # 700 g apart
    app._disagree_path = tmp_path / "disagree.json"
    app._state_map["input_boolean.filament_iq_enabled"] = "off"
    app._reconcile_rfid_weight_slot(1)
    r = app._disagree_ledger().get(99)
    assert _alerts(app) == [] and (r is None or not r.get("pushed"))
    app._state_map["input_boolean.filament_iq_enabled"] = "on"
    app._reconcile_rfid_weight_slot(1)
    assert len(_alerts(app)) == 1 and app._disagree_ledger().get(99)["pushed"]


def test_a_record_without_a_spool_id_is_dropped(tmp_path):
    # #171 re-gate: rec["spool_id"] is read inside _execute_writes
    (tmp_path / "d.json").write_text(json.dumps({"98": {"owed": [], "reasons": []},
                                                 "99": {"spool_id": 99, "owed": [], "reasons": []}}))
    led = DisagreeLedger(tmp_path / "d.json")
    assert list(led.records()) == ["99"] and led.dropped == ["98"]


def test_the_push_is_not_repeated_after_a_restart(tmp_path):
    app, _ = _zero_app(tmp_path, gauge="900.0")
    app._execute_writes([_d()], "job_a")
    again, _ = _zero_app(tmp_path, gauge="900.0")
    again._execute_writes([_d(4.0)], "job_b")
    assert _alerts(again) == []


def test_a_gap_just_under_half_the_tray_sends_nothing(tmp_path):
    app, _ = _zero_app(tmp_path, gauge="499.0")
    app._execute_writes([_d()], "job_a")
    assert _alerts(app) == [] and not _has_log(app, "DISAGREE_EGREGIOUS")


def test_a_gap_of_exactly_half_the_tray_pushes(tmp_path):
    app, _ = _zero_app(tmp_path, gauge="500.0")
    app._execute_writes([_d()], "job_a")
    assert len(_alerts(app)) == 1


def test_a_gauge_disagreement_inside_half_the_tray_sends_nothing(tmp_path):
    app = _reconcile_app(slot=1, spool_id=99, remain=42, tray_weight=1000, spoolman_remaining=800.0)
    app._disagree_path = tmp_path / "disagree.json"
    app._reconcile_rfid_weight_slot(1)
    assert app._disagree_ledger().get(99) and _alerts(app) == []


def test_a_failed_save_pushes_once_naming_the_check(tmp_path):
    app, _ = _zero_app(tmp_path)
    app._disagree_path = tmp_path / "missing-dir" / "disagree.json"
    app._execute_writes([_d()], "job_a")
    app._execute_writes([_d(4.0)], "job_b")
    alerts = _alerts(app)
    assert len(alerts) == 1, alerts
    assert "data folder" in alerts[0].get("message", "").lower()
    assert _has_log(app, "DISAGREE_SAVE_FAILED")


# ── IN-2056 gate: fiq_notify no longer raises, so 'pushed' follows what it returns ──
def _refuse_pushes(app):
    calls = app._service_calls

    def call_service(service, **kw):
        calls.append({"service": service, **kw})
        if service.startswith(("notify/", "script/notify_jerry")):
            raise RuntimeError("HA has no such notify service")
    app.call_service = call_service


@pytest.mark.parametrize("how", ["refused", "no_service"])
def test_a_push_that_did_not_go_is_not_marked_pushed_and_goes_at_the_next_check(tmp_path, how):
    app, _ = _zero_app(tmp_path, gauge="900.0")          # 900 g apart on a 1 kg tray
    real_call, real_service = app.call_service, app.notify_service
    if how == "refused":
        _refuse_pushes(app)
    else:
        app.notify_service = ""
    app._execute_writes([_d()], "job_a")
    app._execute_writes([_d(4.0)], "job_b")
    assert not app._disagree_ledger().get(99).get("pushed")
    assert _has_log(app, "DISAGREE_NOTIFY_FAILED spool_id=99")
    app.call_service, app.notify_service = real_call, real_service
    app._execute_writes([_d(3.0)], "job_c")
    assert app._disagree_ledger().get(99)["pushed"]
