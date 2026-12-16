"""IN-1575: a finished print charged slot 3's RFID spool 820 g against a 257.6 g slicer estimate.

The start snapshot read the tray at 100 % (1000 g) although it read 450 g thirteen minutes earlier and 47 % at 10 %
progress; the end read 180 g. 1000 - 180 = 820 g took Spoolman to 0, marked spool 140 Empty, unbound slot 3 and sent
three pushes. Wanted: a gauge delta far above a confident slicer figure is not believed; a spool whose tray still
reads filament is not marked depleted; a finish sends one push.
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

from test_ams_print_usage_sync import _TestableUsageSync, _has_log, _rfid_tag_uid_for_slots
from conftest import SpoolmanRecorder
from filament_iq.consumption_engine import SlotDecision, SlotInput, decide_consumption


def _rfid(**kw):
    base = dict(slot=3, spool_id=140, is_rfid=True, tray_empty=False, tray_active_seconds=18982.8,
                start_g=1000.0, end_g=180.0, threemf_used_g=257.64, threemf_method="single_filament_force",
                spoolman_remaining=450.0, normal_finish=True)
    base.update(kw)
    return SlotInput(**base)


# ── engine ──────────────────────────────────────────────────────────────────────────────────────────────────

def test_gauge_delta_far_above_a_confident_slicer_figure_uses_the_slicer():
    d = decide_consumption([_rfid()])[0]
    assert d.method == "3mf" and d.consumption_g == 257.64, d
    assert d.skip_reason == "RFID_DELTA_IMPLAUSIBLE_SLICER_FALLBACK"


def test_gauge_delta_near_the_slicer_figure_is_only_compared():
    # IN-1805 2c (Decide 1a): the slicer is charged on a covered RFID tray; before 2c a gauge delta inside the
    # limit (290 g) won.
    d = decide_consumption([_rfid(start_g=470.0)])[0]          # 290 g against 257.64 g: inside the limit
    assert (d.method, d.consumption_g, d.skip_reason) == ("3mf", 257.64, "RFID_SLICER"), d


def test_medium_confidence_slicer_match_is_charged_over_an_implausible_gauge():
    # IN-1805 2c: material_only_single is a medium match, and a medium match covers the tray, so the slicer is
    # charged and the bad start reading is still named. Before 2c only a high match overrode the gauge (820 g).
    d = decide_consumption([_rfid(threemf_method="material_only_single")])[0]
    assert (d.method, d.consumption_g, d.skip_reason) == ("3mf", 257.64, "RFID_DELTA_IMPLAUSIBLE_SLICER_FALLBACK"), d


def test_low_confidence_slicer_match_does_not_override_a_moving_gauge():
    d = decide_consumption([_rfid(threemf_method="slot_position")])[0]
    assert d.method == "rfid_delta" and d.consumption_g == 820.0, d


def test_no_slicer_figure_keeps_the_gauge_delta():
    d = decide_consumption([_rfid(threemf_used_g=None, threemf_method=None)])[0]
    assert d.method == "rfid_delta" and d.consumption_g == 820.0, d


def test_tray_empty_is_still_a_depletion():
    d = decide_consumption([_rfid(tray_empty=True)])[0]
    assert d.method == "rfid_delta_depleted"


# ── the finish, end to end ──────────────────────────────────────────────────────────────────────────────────

def _finish_app(end_gauge="180.0", spoolman_after=192.36):
    app = _TestableUsageSync(
        state_map={
            "input_text.ams_slot_3_spool_id": "140",
            "sensor.p1s_tray_3_fuel_gauge_remaining": end_gauge,
            "sensor.p1s_your_printer_serial_task_name": "FrenchCleatHookSet_P1S-0.20_Bag hook small",
        },
        args={"lifecycle_phase1_enabled": True, "lifecycle_phase2_enabled": True},
    )
    app._state_map.update(_rfid_tag_uid_for_slots(app, [3]))
    entity = app._tray_entity_by_slot[3]
    app._state_map[entity] = "Bambu Lab Tough+ Gray PLA"         # a loaded tray's state is its filament name
    app._state_map[f"{entity}::color"] = "8e9089"
    app._state_map[f"{entity}::type"] = "pla"
    app._threemf_data = [{"index": 1, "used_g": 257.64, "color_hex": "8e9089", "material": "pla"}]
    app.threemf_enabled = True
    app._job_key = "FrenchCleatHookSet_P1S-0.20_Bag_hook_small_1796693098"
    app._start_snapshot = {3: 1000.0}
    app._trays_used = {3}
    app._print_active = True
    app._print_start_time = __import__("time").time() - 18983
    app._threemf_source_mtime = app._print_start_time + 60        # the 3MF was fetched for this print
    recorder = SpoolmanRecorder()
    app._spoolman_use = recorder.use
    app._spoolman_patch = recorder.patch
    recorder.set_use_response(140, remaining=spoolman_after)
    return app, recorder


def _pushes(app):
    return [c for c in app._service_calls
            if str(c.get("service", "")).startswith("notify/") or c.get("service") == "script/notify_jerry"]


def test_the_820_g_finish_is_charged_the_slicer_figure():
    app, recorder = _finish_app()
    app._do_finish("finish")
    recorder.assert_used(140, 257.64)
    assert _has_log(app, "RFID_DELTA_IMPLAUSIBLE_SLICER_FALLBACK")


def test_a_spool_whose_tray_still_reads_filament_is_not_marked_depleted():
    app, recorder = _finish_app(spoolman_after=0.0)      # Spoolman reaches 0 while the tray reads 180 g
    app._do_finish("finish")
    assert not [p for p in recorder.patch_calls if p.get("data", {}).get("location") == "Empty"], recorder.patch_calls
    assert not [c for c in app._service_calls
                if c.get("entity_id") == "input_text.ams_slot_3_spool_id" and c.get("value") in ("", "0")]
    assert _has_log(app, "USAGE_DEPLETION_HELD")


def test_a_finish_sends_one_push():
    app, _ = _finish_app(spoolman_after=0.0)
    app._do_finish("finish")
    assert len(_pushes(app)) == 1, _pushes(app)


def test_a_real_depletion_is_one_push_and_says_to_load_a_spool():
    app, recorder = _finish_app(end_gauge="0.0", spoolman_after=0.0)
    app._state_map[f"{app._tray_entity_by_slot[3]}"] = "Empty"
    app._do_finish("finish")
    recorder.assert_patched_location(140, "Empty")
    pushes = _pushes(app)
    assert len(pushes) == 1, pushes
    assert "DEPLETED" in pushes[0].get("message", "") and "bind" in pushes[0].get("message", "").lower()


def test_depletion_leaves_a_bell_entry_not_a_second_push():
    app = _TestableUsageSync(state_map={}, args={})
    recorder = SpoolmanRecorder()
    app._spoolman_use = recorder.use
    app._spoolman_patch = recorder.patch
    recorder.set_use_response(47, remaining=0.0)
    app._execute_writes([SlotDecision(slot=3, spool_id=47, consumption_g=100.0, method="3mf",
                                      skip_reason=None, confidence="high")], "bell_test")
    assert _pushes(app) == []
    bells = [c for c in app._service_calls if c.get("service") == "persistent_notification/create"]
    assert len(bells) == 1 and "slot 3" in bells[0].get("message", "").lower()


def test_a_tray_reading_empty_with_a_stale_gauge_is_still_depleted():
    """Gate follow-up on #159: the hold needs filament in the tray, not just a gauge entity that kept an old value."""
    app, recorder = _finish_app(end_gauge="180.0", spoolman_after=0.0)
    entity = app._tray_entity_by_slot[3]
    app._state_map[entity] = "Empty"
    app._state_map[f"{entity}::tag_uid"] = "0000000000000000"
    assert not app._is_tray_physically_present(3)
    app._do_finish("finish")
    recorder.assert_patched_location(140, "Empty")
    assert not _has_log(app, "USAGE_DEPLETION_HELD")


def test_a_tray_state_empty_with_a_stale_tag_and_gauge_is_still_depleted():
    """Gate follow-up on #159: the tray's own state says Empty; a tag and gauge that kept old values don't hold it."""
    app, recorder = _finish_app(end_gauge="180.0", spoolman_after=0.0)
    app._state_map[app._tray_entity_by_slot[3]] = "Empty"
    assert app._is_rfid_slot(3)                       # the tag kept its old value
    app._do_finish("finish")
    recorder.assert_patched_location(140, "Empty")
    assert not _has_log(app, "USAGE_DEPLETION_HELD")
