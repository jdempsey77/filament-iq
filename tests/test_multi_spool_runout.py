#!/usr/bin/env python3
"""
test_multi_spool_runout.py — Tests for multi-spool runout split fix.

When a non-RFID spool depletes mid-print and Bambu auto-swaps to a second
slot, consumption must be split: depleted slot gets spoolman_remaining,
finishing slot gets total_3mf_g - depleted_share.
"""

import datetime
import json
import os
import sys
import tempfile
import types

import pytest

# Bootstrap fake hassapi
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

from test_ams_print_usage_sync import (
    _TestableUsageSync,
    _has_log,
    _rfid_tag_uid_for_slots,
)
from filament_iq.consumption_engine import SlotInput, decide_consumption


# ── helpers ──────────────────────────────────────────────────────────

def _make_app(state_map=None, args=None):
    a = {"lifecycle_phase1_enabled": True, "lifecycle_phase2_enabled": True}
    a.update(args or {})
    return _TestableUsageSync(state_map=state_map, args=a)


# ── Fix 1: spool_id_snapshot key coercion ────────────────────────────

def test_spool_id_snapshot_key_coercion():
    """active_print.json string keys coerced to int on load."""
    with tempfile.TemporaryDirectory() as td:
        app = _make_app(args={"data_dir": td})
        app._job_key = "coerce_test"
        data = {
            "job_key": "coerce_test",
            "trays_used": [3, 4],
            "spool_id_snapshot": {"3": 65, "4": 58},
            "threemf_data": None,
        }
        app._active_print_file.write_text(json.dumps(data))
        result = app._load_active_print("coerce_test")
        assert result is not None
        assert result["spool_id_snapshot"][4] == 58
        assert result["spool_id_snapshot"][3] == 65
        assert isinstance(list(result["spool_id_snapshot"].keys())[0], int)


# ── Fix 2: spool_id_snapshot fallback ────────────────────────────────

def test_spool_id_snapshot_fallback_when_live_helper_zero():
    """Live helper returns 0 → snapshot consulted → slot not skipped."""
    state_map = {
        "input_text.ams_slot_3_spool_id": "65",
        "input_text.ams_slot_4_spool_id": "0",  # cleared by reconciler
    }
    app = _make_app(state_map=state_map)
    app._spool_id_snapshot = {3: 65, 4: 58}
    app._trays_used = {3, 4}
    app._start_snapshot = {3: 839.0}
    app._end_snapshot = {3: 700.0}
    app.threemf_enabled = True

    # Slot 4 entity state for tray_empty check
    entity_4 = app._tray_entity_by_slot.get(4)
    if entity_4:
        app._state_map[entity_4] = "Empty"

    threemf_matched = {3: (160.72, "single_filament_force"), 4: (100.0, "runout_split_depleted")}
    inputs = app._collect_print_inputs(
        trays_used={3, 4},
        start_snapshot=app._start_snapshot,
        end_snapshot=app._end_snapshot,
        threemf_matched_slots=threemf_matched,
        spools_cache={},
    )
    slot_4_inputs = [i for i in inputs if i.slot == 4]
    assert len(slot_4_inputs) == 1, "slot 4 must not be skipped"
    assert slot_4_inputs[0].spool_id == 58
    assert _has_log(app, "SPOOL_ID_FROM_SNAPSHOT")


# ── Fix 3: start_snapshot intersection relaxed ───────────────────────

def test_active_slots_includes_snapshot_slots():
    """Non-RFID slot in spool_id_snapshot but not start_snapshot is admitted."""
    state_map = {
        "input_text.ams_slot_3_spool_id": "65",
        "input_text.ams_slot_4_spool_id": "58",
    }
    app = _make_app(state_map=state_map)
    app._trays_used = {3, 4}
    app._start_snapshot = {3: 839.0}  # slot 4 absent — non-RFID no gauge
    app._spool_id_snapshot = {3: 65, 4: 58}
    app._end_snapshot = {3: 700.0}
    app._job_key = "test_snap"
    app.threemf_enabled = False
    app._threemf_data = None

    app._do_finish("finish")

    # Verify slot 4 was not dropped
    assert not _has_log(app, "USAGE_SKIP reason=NO_ACTIVE_SLOTS")
    # Check active_slots log shows both slots
    narrowed_logs = [m for m, _ in app._log_calls if "ACTIVE_SLOTS_NARROWED" in m]
    if narrowed_logs:
        # If narrowed, both should still be in the result
        assert "4" in narrowed_logs[0] or not narrowed_logs


def test_active_slots_rfid_guard_preserved():
    """RFID slot missing from start_snapshot but in spool_id_snapshot is admitted."""
    state_map = {
        "input_text.ams_slot_1_spool_id": "10",
        "input_text.ams_slot_2_spool_id": "11",
    }
    app = _make_app(state_map=state_map)
    app._trays_used = {1, 2}
    app._start_snapshot = {1: 500.0}  # slot 2 absent
    app._spool_id_snapshot = {1: 10, 2: 11}
    app._end_snapshot = {1: 400.0}
    app._job_key = "rfid_guard"
    app.threemf_enabled = False
    app._threemf_data = None

    app._do_finish("finish")

    # Slot 2 should be admitted (it's in snapshot)
    assert not _has_log(app, "USAGE_SKIP reason=NO_ACTIVE_SLOTS")


# ── Fix 4: _detect_runout_split ──────────────────────────────────────

def test_no_runout_split_for_single_slot():
    """Single-slot print: _detect_runout_split is a no-op."""
    app = _make_app()
    app._trays_used = {3}
    app._spool_id_snapshot = {3: 65}
    matched = {3: (160.0, "single_filament_force")}
    result = app._detect_runout_split(matched, {})
    assert result == matched
    assert not _has_log(app, "RUNOUT_SPLIT_DETECTED")


def test_no_runout_split_when_depleted_slot_unbound():
    """Depleted slot with no spool_id (not in snapshot): no split."""
    app = _make_app()
    app._trays_used = {3, 4}
    app._spool_id_snapshot = {3: 65}  # slot 4 NOT in snapshot
    entity_4 = app._tray_entity_by_slot.get(4)
    if entity_4:
        app._state_map[entity_4] = "Empty"
    matched = {3: (160.0, "single_filament_force")}
    result = app._detect_runout_split(matched, {})
    assert result == matched
    assert not _has_log(app, "RUNOUT_SPLIT_DETECTED")


def test_runout_split_remaining_based():
    """Core test: depleted slot gets spoolman_remaining, finishing gets the rest."""
    state_map = {
        "input_text.ams_slot_3_spool_id": "65",
        "input_text.ams_slot_4_spool_id": "0",
    }
    app = _make_app(state_map=state_map)
    app._trays_used = {3, 4}
    app._spool_id_snapshot = {3: 65, 4: 58}

    entity_4 = app._tray_entity_by_slot.get(4)
    if entity_4:
        app._state_map[entity_4] = "Empty"

    spools_cache = {58: {"remaining_weight": 100.0, "id": 58}}
    matched = {3: (160.72, "single_filament_force")}

    result = app._detect_runout_split(matched, spools_cache)

    assert _has_log(app, "RUNOUT_SPLIT_DETECTED")
    assert result[3] == (60.72, "runout_split")
    assert result[4] == (100.0, "runout_split_depleted")


def test_runout_split_clamps_when_remaining_exceeds_total():
    """spoolman_remaining > total_3mf_g: depleted gets total, finishing gets 0."""
    state_map = {
        "input_text.ams_slot_3_spool_id": "65",
        "input_text.ams_slot_4_spool_id": "0",
    }
    app = _make_app(state_map=state_map)
    app._trays_used = {3, 4}
    app._spool_id_snapshot = {3: 65, 4: 58}

    entity_4 = app._tray_entity_by_slot.get(4)
    if entity_4:
        app._state_map[entity_4] = "Empty"

    spools_cache = {58: {"remaining_weight": 200.0, "id": 58}}
    matched = {3: (160.72, "single_filament_force")}

    result = app._detect_runout_split(matched, spools_cache)

    assert result[4][0] == 160.72  # clamped to total
    assert result[3][0] == 0.0     # finishing gets nothing


def test_runout_split_when_remaining_already_zero():
    """spoolman_remaining=0: depleted gets 0, finishing gets all."""
    state_map = {
        "input_text.ams_slot_3_spool_id": "65",
        "input_text.ams_slot_4_spool_id": "0",
    }
    app = _make_app(state_map=state_map)
    app._trays_used = {3, 4}
    app._spool_id_snapshot = {3: 65, 4: 58}

    entity_4 = app._tray_entity_by_slot.get(4)
    if entity_4:
        app._state_map[entity_4] = "Empty"

    spools_cache = {58: {"remaining_weight": 0.0, "id": 58}}
    matched = {3: (160.72, "single_filament_force")}

    result = app._detect_runout_split(matched, spools_cache)

    assert result[4][0] == 0.0
    assert result[3][0] == 160.72


def test_runout_split_engine_no_overcount():
    """Depleted slot: threemf_used_g == spoolman_remaining → max() is no-op."""
    inp = SlotInput(
        slot=4,
        spool_id=58,
        is_rfid=False,
        tray_empty=True,
        tray_active_seconds=3600.0,
        start_g=None,
        end_g=None,
        threemf_used_g=100.0,
        threemf_method="runout_split_depleted",
        spoolman_remaining=100.0,  # equal to threemf_used_g
    )
    decisions = decide_consumption([inp], min_consumption_g=2.0, max_consumption_g=1000.0)
    assert len(decisions) == 1
    d = decisions[0]
    assert d.method == "3mf_depleted"
    assert d.consumption_g == 100.0  # NOT 200.0 (the overcount)


def test_runout_split_end_to_end():
    """Full pipeline: slot 4 depletes, slot 3 finishes. Both get writes."""
    state_map = {
        "input_text.ams_slot_3_spool_id": "65",
        "input_text.ams_slot_4_spool_id": "0",  # reconciler cleared
    }
    app = _make_app(state_map=state_map)
    app._trays_used = {3, 4}
    app._start_snapshot = {3: 839.0}  # slot 4 absent (non-RFID)
    app._spool_id_snapshot = {3: 65, 4: 58}
    app._job_key = "desk_organizer_test"
    app.threemf_enabled = True
    app._threemf_data = [{"index": 0, "used_g": 160.72, "color_hex": "161616", "material": "pla"}]

    # Slot 4 is Empty (depleted), non-RFID
    entity_4 = app._tray_entity_by_slot.get(4)
    if entity_4:
        app._state_map[entity_4] = "Empty"
        app._state_map[f"{entity_4}::tag_uid"] = "0000000000000000"

    # Slot 3 is not empty, non-RFID
    entity_3 = app._tray_entity_by_slot.get(3)
    if entity_3:
        app._state_map[entity_3] = "loaded"
        app._state_map[f"{entity_3}::tag_uid"] = "0000000000000000"
        app._state_map[f"{entity_3}::color"] = "#161616FF"
        app._state_map[f"{entity_3}::type"] = "PLA"

    # Mock Spoolman: spool 58 has 100g remaining
    app._spoolman_get_override = lambda path: (
        {"remaining_weight": 100.0, "id": 58} if "58" in path else {"remaining_weight": 500.0}
    )
    # Use remaining override for post-write response
    app._use_remaining_override = {58: 0.0, 65: 439.28}

    app._do_finish("finish")

    # Verify two /use writes
    assert len(app._use_calls) == 2, f"expected 2 writes, got {len(app._use_calls)}: {app._use_calls}"

    slot4_writes = [c for c in app._use_calls if c["spool_id"] == 58]
    slot3_writes = [c for c in app._use_calls if c["spool_id"] == 65]

    assert len(slot4_writes) == 1, "slot 4 (depleted) must get a write"
    assert len(slot3_writes) == 1, "slot 3 (finishing) must get a write"
    assert abs(slot4_writes[0]["use_weight"] - 100.0) < 0.1
    assert abs(slot3_writes[0]["use_weight"] - 60.72) < 0.1

    total = slot4_writes[0]["use_weight"] + slot3_writes[0]["use_weight"]
    assert abs(total - 160.72) < 0.1, f"total must equal 3MF total: {total}"

    assert _has_log(app, "RUNOUT_SPLIT_DETECTED")
    assert _has_log(app, "SPOOL_ID_FROM_SNAPSHOT")


def test_skip_runout_split_multiple_depleted():
    """Multiple depleted slots: skip split, log warning."""
    state_map = {
        "input_text.ams_slot_3_spool_id": "65",
        "input_text.ams_slot_4_spool_id": "0",
        "input_text.ams_slot_5_spool_id": "0",
    }
    app = _make_app(state_map=state_map)
    app._trays_used = {3, 4, 5}
    app._spool_id_snapshot = {3: 65, 4: 58, 5: 29}

    for slot in (4, 5):
        entity = app._tray_entity_by_slot.get(slot)
        if entity:
            app._state_map[entity] = "Empty"

    matched = {3: (160.72, "single_filament_force")}
    result = app._detect_runout_split(matched, {})

    assert result == matched  # unchanged
    assert _has_log(app, "RUNOUT_SPLIT_SKIP reason=multiple_depleted_slots")


# ── Time-weighted vs remaining-based split model ─────────────────────

def test_runout_split_time_weighted_when_active_times_available():
    """Time-weighted split used when active_times has data for depleted slot."""
    import datetime
    state_map = {
        "input_text.ams_slot_1_spool_id": "0",
        "input_text.ams_slot_2_spool_id": "66",
    }
    app = _make_app(state_map=state_map)
    app._trays_used = {1, 2}
    app._spool_id_snapshot = {1: 55, 2: 66}

    entity_1 = app._tray_entity_by_slot.get(1)
    if entity_1:
        app._state_map[entity_1] = "Empty"

    # Simulate active_times: slot 1 = 6003.6s, slot 2 = 23392.9s
    now = datetime.datetime.utcnow()
    app._tray_active_times = {
        1: [{"start": now - datetime.timedelta(seconds=29396.5),
             "end": now - datetime.timedelta(seconds=23392.9)}],
        2: [{"start": now - datetime.timedelta(seconds=23392.9),
             "end": now}],
    }

    matched = {2: (329.75, "single_filament_force")}
    spools_cache = {55: {"remaining_weight": 20.95, "id": 55}}
    result = app._detect_runout_split(matched, spools_cache)

    # IN-1888: the segments prove the run-out (slot 1 closed before slot 2 opened). Spoolman holds less (20.95 g)
    # than slot 1's time share, so the share stands and the shares still sum to the slicer total.
    assert _has_log(app, "split_method=runout_proved")
    # slot 1 share: 6003.6 / 29396.5 * 329.75 ≈ 67.3g
    assert abs(result[1][0] - 67.3) < 1.0, f"depleted share should be ~67.3g, got {result[1][0]}"
    # slot 2 share: remainder
    assert abs(result[2][0] - 262.45) < 1.0, f"finishing share should be ~262.5g, got {result[2][0]}"
    # total must match
    assert abs(result[1][0] + result[2][0] - 329.75) < 0.01


def test_runout_split_falls_back_to_remaining_when_no_active_times():
    """Remaining-based fallback when active_times is empty (restart after depletion)."""
    state_map = {
        "input_text.ams_slot_1_spool_id": "0",
        "input_text.ams_slot_2_spool_id": "66",
    }
    app = _make_app(state_map=state_map)
    app._trays_used = {1, 2}
    app._spool_id_snapshot = {1: 55, 2: 66}
    app._tray_active_times = {}  # empty — no post-restart timing

    entity_1 = app._tray_entity_by_slot.get(1)
    if entity_1:
        app._state_map[entity_1] = "Empty"

    matched = {2: (329.75, "single_filament_force")}
    spools_cache = {55: {"remaining_weight": 20.95, "id": 55}}
    result = app._detect_runout_split(matched, spools_cache)

    assert _has_log(app, "split_method=remaining_based")
    assert abs(result[1][0] - 20.95) < 0.01
    assert abs(result[2][0] - 308.80) < 0.01


def test_runout_split_falls_back_when_depleted_slot_has_zero_seconds():
    """Remaining-based fallback when depleted slot has 0s active time."""
    import datetime
    state_map = {
        "input_text.ams_slot_1_spool_id": "0",
        "input_text.ams_slot_2_spool_id": "66",
    }
    app = _make_app(state_map=state_map)
    app._trays_used = {1, 2}
    app._spool_id_snapshot = {1: 55, 2: 66}

    # Slot 1 has no segments (depleted before restart), slot 2 has timing
    now = datetime.datetime.utcnow()
    app._tray_active_times = {
        2: [{"start": now - datetime.timedelta(seconds=23392.9), "end": now}],
    }

    entity_1 = app._tray_entity_by_slot.get(1)
    if entity_1:
        app._state_map[entity_1] = "Empty"

    matched = {2: (329.75, "single_filament_force")}
    spools_cache = {55: {"remaining_weight": 50.0, "id": 55}}
    result = app._detect_runout_split(matched, spools_cache)

    assert _has_log(app, "split_method=remaining_based")
    assert abs(result[1][0] - 50.0) < 0.01


# ── RFID zero-delta slicer fallback (end-to-end) ─────────────────────

def test_rfid_zero_delta_slicer_fallback_end_to_end():
    """RFID slot reads identical start/end (delta=0) but a valid 3MF match
    exists → slicer estimate is written and a WARNING is logged.

    Mirrors the observed spool 49 instance where the coarse fuel gauge read
    200g at both start and end while the slicer estimated ~120g consumed.
    """
    state_map = {
        "input_text.ams_slot_4_spool_id": "10",
        "sensor.p1s_tray_4_fuel_gauge_remaining": "200.0",  # end == start → delta 0
        "sensor.p1s_your_printer_serial_print_weight": "120",
        "sensor.p1s_your_printer_serial_task_name": "calibration.3mf",
    }
    app = _make_app(state_map=state_map)
    app._job_key = "rfid_zero_delta_test"
    app._start_snapshot = {4: 200.0}
    app._trays_used = {4}
    app.threemf_enabled = True
    app._threemf_data = [
        {"index": 0, "used_g": 120.7, "color_hex": "161616", "material": "pla"}
    ]

    # Slot 4: RFID, loaded (not Empty), color/material for the matcher
    app._state_map.update(_rfid_tag_uid_for_slots(app, [4]))
    entity_4 = app._tray_entity_by_slot.get(4)
    if entity_4:
        app._state_map[entity_4] = "loaded"
        app._state_map[f"{entity_4}::color"] = "#161616FF"
        app._state_map[f"{entity_4}::type"] = "PLA"

    app._spoolman_get_override = lambda path: {
        "id": 10,
        "remaining_weight": 500.0,
        "filament": {"color_hex": "161616", "material": "PLA"},
    }
    app._use_remaining_override = {10: 379.3}

    app._do_finish("finish")

    # Slicer estimate was written (not discarded as below-min)
    assert len(app._use_calls) == 1, f"expected 1 write, got {app._use_calls}"
    assert app._use_calls[0]["spool_id"] == 10
    assert abs(app._use_calls[0]["use_weight"] - 120.7) < 0.1

    # WARNING surfaced with rfid_delta and threemf_used_g
    fallback_logs = [
        (msg, level) for msg, level in app._log_calls
        if "RFID_DELTA_ZERO_SLICER_FALLBACK" in msg
    ]
    assert fallback_logs, "expected RFID_DELTA_ZERO_SLICER_FALLBACK log"
    assert any(level == "WARNING" for _, level in fallback_logs)
    assert any("slot=4" in msg and "threemf_used_g=120.7" in msg
               for msg, _ in fallback_logs)


# ── IN-1405: one-filament print, slicer colour matches no tray, runout + auto-switch ──

def _chain_app(colour_3mf="008000", spool_a=None, spool_b=None, empty_slot=1, times=None, mtime_ok=True):
    """Slot 1 (spool 97) ran out, slot 3 (spool 98) finished. Sliced green, printed black."""
    state_map = {
        "input_text.ams_slot_1_spool_id": "0",      # reconciler cleared the empty tray
        "input_text.ams_slot_3_spool_id": "98",
    }
    app = _make_app(state_map=state_map)
    app._trays_used = {1, 3}
    app._start_snapshot = {}
    app._spool_id_snapshot = {1: 97, 3: 98}
    app._job_key = "chain_test"
    app.threemf_enabled = True
    app._threemf_data = [{"index": 0, "used_g": 441.19, "color_hex": colour_3mf, "material": "pla"}]
    app._print_start_time = 1000.0
    app._threemf_source_mtime = 1100.0 if mtime_ok else 10.0
    for slot in (1, 3):
        entity = app._tray_entity_by_slot[slot]
        app._state_map[entity] = "Empty" if slot == empty_slot else "loaded"
        app._state_map[f"{entity}::tag_uid"] = "0000000000000000"
        if slot != empty_slot:
            app._state_map[f"{entity}::color"] = "#000000FF"
            app._state_map[f"{entity}::type"] = "PLA"
    # As on 2026-11-24: the app restored the print at the finish, so the matcher looked at every tray, and
    # two more PLA trays (red, white) made "the only PLA tray" ambiguous.
    app._rehydrated = True
    for slot, sid, colour in ((2, "119", "#F72323FF"), (4, "124", "#FFFFFFFF")):
        entity = app._tray_entity_by_slot[slot]
        app._state_map[f"input_text.ams_slot_{slot}_spool_id"] = sid
        app._state_map[entity] = "loaded"
        app._state_map[f"{entity}::tag_uid"] = "0000000000000000"
        app._state_map[f"{entity}::color"] = colour
        app._state_map[f"{entity}::type"] = "PLA"
    a = spool_a or {"id": 9, "material": "PLA", "color_hex": "000000"}
    b = spool_b or {"id": 9, "material": "PLA", "color_hex": "000000"}
    app._spoolman_get_override = lambda path: (
        {"id": 97, "remaining_weight": 420.0, "filament": a} if path.endswith("/97")
        else {"id": 98, "remaining_weight": 934.5, "filament": b}
    )
    app._summarize_tray_times = lambda: (times if times is not None else {1: 46258.3, 3: 3862.4})
    app._use_remaining_override = {97: 12.7, 98: 900.6}
    return app


def test_runout_chain_charges_both_spools_when_slicer_colour_matches_no_tray():
    app = _chain_app()
    app._do_finish("finish")
    by_spool = {c["spool_id"]: c["use_weight"] for c in app._use_calls}
    assert set(by_spool) == {97, 98}, app._use_calls
    assert abs(by_spool[97] + by_spool[98] - 441.19) < 0.1
    assert abs(by_spool[97] - 407.19) < 0.5          # 46258 of 50121 s
    assert abs(by_spool[98] - 34.0) < 0.5
    assert _has_log(app, "method=runout_chain_force")
    assert _has_log(app, "RUNOUT_SPLIT_DETECTED")


@pytest.mark.parametrize("kwargs,reason", [
    ({"spool_b": {"id": 55, "material": "PLA", "color_hex": "F72323"}}, "spools_are_not_the_same_filament"),
    ({"spool_b": {"id": 23, "material": "PETG", "color_hex": "000000"}}, "material_differs_slot_3"),
    ({"times": {1: 46258.3}}, "a_tray_was_never_active"),
    ({"mtime_ok": False}, "stale_3mf"),
    ({"empty_slot": 0}, "need_one_empty_one_loaded"),
])
def test_runout_chain_fails_closed(kwargs, reason):
    app = _chain_app(**kwargs)
    assert app._match_runout_chain({}) == {}
    assert _has_log(app, f"RUNOUT_CHAIN_SKIP reason={reason}")


def test_runout_chain_accepts_twin_spools_of_two_filament_records_by_colour():
    app = _chain_app(spool_a={"id": 9, "material": "PLA", "color_hex": "000000"},
                     spool_b={"id": 12, "material": "PLA", "color_hex": "050505"})
    assert app._match_runout_chain({}) == {3: (441.19, "runout_chain_force")}


def test_runout_chain_leaves_a_three_tray_print_alone():
    app = _chain_app()
    app._trays_used = {1, 2, 3}
    assert app._match_runout_chain({}) == {}


def test_runout_chain_skips_when_spoolman_does_not_know_a_spool():
    app = _chain_app()
    app._spoolman_get_override = lambda path: None            # Spoolman answers nothing
    assert app._match_runout_chain({}) == {}
    assert _has_log(app, "RUNOUT_CHAIN_SKIP reason=no_spoolman_filament_slot_1")
    app = _chain_app()
    app._spool_id_snapshot = {3: 98}                          # the empty tray's spool id is unknown (0)
    assert app._match_runout_chain({}) == {}
    assert _has_log(app, "RUNOUT_CHAIN_SKIP reason=no_spoolman_filament_slot_1")


# ── IN-1725: runout chain where BOTH trays read Empty at the finish ──

_T0 = datetime.datetime(2026, 11, 30, 8, 0, 0)


def _at(seconds):
    return _T0 + datetime.timedelta(seconds=seconds)


def _both_empty_app(segments, empty_age_s=None):
    """Replay of print 69: slot 1 (spool 97, 480 g) ran out, slot 3 (spool 98, 1000 g) finished; both Empty."""
    app = _chain_app(times={1: 28064.6, 3: 17963.3})
    app._threemf_data = [{"index": 0, "used_g": 710.46, "color_hex": "008000", "material": "petg"}]
    for slot in (1, 3):
        entity = app._tray_entity_by_slot[slot]
        app._state_map[entity] = "Empty"
        if empty_age_s is not None:
            app._state_map[f"{entity}::last_changed"] = (
                _at(50000) - datetime.timedelta(seconds=empty_age_s)).replace(tzinfo=datetime.timezone.utc).isoformat()
    app._now_utc = lambda: _at(50000).replace(tzinfo=datetime.timezone.utc)
    fil = {"id": 9, "material": "PETG", "color_hex": "000000"}
    app._spoolman_get_override = lambda path: (
        {"id": 97, "remaining_weight": 480.0, "filament": fil} if path.endswith("/97")
        else {"id": 98, "remaining_weight": 1000.0, "filament": fil}
    )
    app._build_end_snapshot = lambda: ({1: 480.0, 3: 1000.0}, {})      # print 69: only Spoolman's own weights
    app._tray_active_times = {
        slot: [{"start": _at(a), "end": None if b is None else _at(b)}] for slot, (a, b) in segments.items()
    }
    return app


def _written(app):
    return {c["spool_id"]: round(c["use_weight"], 2) for c in app._use_calls}


def test_both_empty_chain_charges_depleted_remaining_and_finisher_the_rest():
    app = _both_empty_app({1: (0, 28064), 3: (28064, 46028)})
    app._do_finish("finish")
    assert _written(app) == {97: 480.0, 98: 230.46}, app._use_calls
    assert _has_log(app, "method=runout_chain_force")
    assert not _has_log(app, "RUNOUT_CHAIN_SKIP")


@pytest.mark.parametrize("segments", [
    {1: (0, 30000), 3: (28000, 46028)},       # overlapping
    {1: (0, None), 3: (28064, None)},         # both still open
])
def test_both_empty_chain_fails_closed_when_order_unclear(segments):
    app = _both_empty_app(segments)
    app._do_finish("finish")
    assert _has_log(app, "RUNOUT_CHAIN_SKIP reason=both_empty_order_unclear")
    assert _written(app) == {}


def test_one_empty_one_loaded_chain_is_unchanged():
    app = _chain_app()
    assert app._match_runout_chain({}) == {3: (441.19, "runout_chain_force")}


def test_both_empty_finishing_tray_empty_just_now_is_charged_its_share_not_its_remaining():
    app = _both_empty_app({1: (0, 28064), 3: (28064, 46028)}, empty_age_s=10.0)
    app._do_finish("finish")
    assert _written(app)[98] == 230.46


# ── IN-1725 fix round 1: the decision is per finish; segment-order edge cases ──

def _overlap(app):
    """Overlapping last segments: the order proves nothing, so no proved run-out (IN-1888)."""
    import datetime
    now = datetime.datetime.utcnow()
    app._tray_active_times = {1: [{"start": now - datetime.timedelta(seconds=4000), "end": now}],
                              3: [{"start": now - datetime.timedelta(seconds=3000), "end": None}]}


def test_proved_runout_empties_a_spool_spoolman_overrates():
    """IN-1888 (live 12-19): slot 1 fed 11454 s and ran out, slot 2 finished in 1201 s; Spoolman held 132 g for
    spool 141. Its time share is 117.11 g, but it ran out: charged the 132 g it held. Slot 2 gets its 12.28 g."""
    import datetime
    app = _make_app(state_map={"input_text.ams_slot_1_spool_id": "141", "input_text.ams_slot_2_spool_id": "146"})
    app._trays_used = {1, 2}
    app._spool_id_snapshot = {1: 141, 2: 146}
    entity_1 = app._tray_entity_by_slot.get(1)
    if entity_1:
        app._state_map[entity_1] = "Empty"
    now = datetime.datetime.utcnow()
    app._tray_active_times = {
        1: [{"start": now - datetime.timedelta(seconds=12655), "end": now - datetime.timedelta(seconds=1201)}],
        2: [{"start": now - datetime.timedelta(seconds=1201), "end": now}],
    }
    out = app._detect_runout_split({2: (129.39, "3mf")}, {141: {"remaining_weight": 132.0, "id": 141}})
    assert out[1] == (132.0, "runout_split_depleted")
    assert abs(out[2][0] - 12.28) < 0.02 and out[2][1] == "runout_split"


def test_unproved_runout_keeps_the_time_share():
    """Overlapping segments prove no run-out order: the depleted share stays the time share, as before IN-1888."""
    app = _make_app(state_map={"input_text.ams_slot_1_spool_id": "141", "input_text.ams_slot_2_spool_id": "146"})
    app._trays_used = {1, 2}
    app._spool_id_snapshot = {1: 141, 2: 146}
    entity_1 = app._tray_entity_by_slot.get(1)
    if entity_1:
        app._state_map[entity_1] = "Empty"
    _overlap(app)
    app._tray_active_times[2] = app._tray_active_times.pop(3)
    app._summarize_tray_times = lambda: {1: 1000.0, 2: 3000.0}
    out = app._detect_runout_split({2: (100.0, "3mf")}, {141: {"remaining_weight": 132.0, "id": 141}})
    assert out == {2: (75.0, "runout_split"), 1: (25.0, "runout_split_depleted")}


def test_both_empty_decision_does_not_leak_into_the_next_print():
    app = _both_empty_app({1: (0, 28064), 3: (28064, 46028)})
    app._do_finish("finish")
    assert _written(app) == {97: 480.0, 98: 230.46}
    assert not hasattr(app, "_runout_exact_depleted")
    # Print 2, same instance: an ordinary runout split must be time-weighted as on main (1000 s of 4000 s),
    # not charged slot 1's whole remaining as in print 1. Its segments overlap, so they prove no order (IN-1888).
    _overlap(app)
    app._summarize_tray_times = lambda: {1: 1000.0, 3: 3000.0}
    out = app._detect_runout_split({3: (100.0, "3mf")}, {})
    assert out == {3: (75.0, "runout_split"), 1: (25.0, "runout_split_depleted")}


def test_chain_that_skips_after_deciding_leaves_nothing_for_the_next_finish():
    app = _both_empty_app({1: (0, 28064), 3: (28064, 46028)})
    app._threemf_source_mtime = 0                              # stale_3mf, after the order was decided
    app._print_start_time = 100000
    matched, exact = app._runout_chain_decision({})
    assert matched == {} and exact == frozenset()
    assert _has_log(app, "RUNOUT_CHAIN_SKIP reason=stale_3mf")
    assert not hasattr(app, "_runout_exact_depleted")
    _overlap(app)
    out = app._detect_runout_split({3: (100.0, "3mf")}, {})
    assert out[1] == (25.0, "runout_split_depleted") or out[1][0] != 480.0


@pytest.mark.parametrize("segments", [
    {1: None, 3: (28064, None)},               # slot 1 has no segment at all
    {1: (0, 28064), 3: (28064, 28064)},        # finishing segment where end == start
    {1: (5, 5), 3: (28064, None)},             # depleted segment where end == start
])
def test_both_empty_chain_fails_closed_on_missing_or_zero_length_segment(segments):
    app = _both_empty_app({s: v for s, v in segments.items() if v})
    app._do_finish("finish")
    assert _has_log(app, "RUNOUT_CHAIN_SKIP reason=both_empty_order_unclear")
    assert _written(app) == {}


def test_unproved_runout_split_still_catches_a_real_swap():
    """Gate follow-up on #197: only a PROVED run-out skips swap detection. In a remaining-based split (no timing),
    the finishing tray's tag changing mid-print is still a swap."""
    app = _make_app(state_map={"input_text.ams_slot_3_spool_id": "65", "input_text.ams_slot_4_spool_id": "0"})
    app._trays_used = {3, 4}
    app._start_snapshot = {3: 839.0}
    app._spool_id_snapshot = {3: 65, 4: 58}
    app._start_tray_uuid = {3: "A" * 32}
    app._job_key = "swap_in_unproved_split"
    app.threemf_enabled = True
    app._threemf_data = [{"index": 0, "used_g": 160.72, "color_hex": "161616", "material": "pla"}]
    entity_4, entity_3 = app._tray_entity_by_slot.get(4), app._tray_entity_by_slot.get(3)
    app._state_map[entity_4] = "Empty"
    app._state_map[f"{entity_4}::tag_uid"] = "0000000000000000"
    app._state_map[entity_3] = "loaded"
    app._state_map[f"{entity_3}::tag_uid"] = "1122334455667788"
    app._state_map[f"{entity_3}::tray_uuid"] = "B" * 32
    app._state_map[f"{entity_3}::color"] = "#161616FF"
    app._state_map[f"{entity_3}::type"] = "PLA"
    app._spoolman_get_override = lambda path: (
        {"remaining_weight": 100.0, "id": 58} if "58" in path else {"remaining_weight": 500.0})
    app._use_remaining_override = {58: 0.0, 65: 0.0}
    app._do_finish("finish")
    assert _has_log(app, "RUNOUT_SPLIT_DETECTED")
    assert _has_log(app, "split_method=remaining_based")
    assert _has_log(app, "SPOOL_SWAP_DETECTED slot=3 signal=tray_uuid_mismatch")
