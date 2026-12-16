"""IN-1805 2c (#175 gate): a slicer figure is charged to an RFID tray only when no other tray in the print holds the
same filament. A spool missing from the Spoolman cache can't be told apart, so it counts as shared and the gauge
delta stands (RFID_SLICER_SHARED)."""
from test_ams_print_usage_sync import _TestableUsageSync, _has_log, _rfid_tag_uid_for_slots


def _app():
    app = _TestableUsageSync(state_map={"input_text.ams_slot_1_spool_id": "10",
                                        "input_text.ams_slot_2_spool_id": "11"})
    app._state_map.update(_rfid_tag_uid_for_slots(app, [1, 2]))
    return app


def _inputs(app, cache):
    return {i.slot: i for i in app._collect_print_inputs(
        trays_used={1, 2}, start_snapshot={1: 900.0, 2: 600.0}, end_snapshot={1: 870.0, 2: 580.0},
        threemf_matched_slots={1: (31.0, "exact_color_material"), 2: (19.0, "exact_color_material")},
        spools_cache=cache, status="finish")}


def test_different_filaments_are_not_shared():
    ins = _inputs(_app(), {10: {"id": 10, "filament": {"id": 101}}, 11: {"id": 11, "filament": {"id": 102}}})
    assert not ins[1].threemf_shared and not ins[2].threemf_shared


def test_the_same_filament_on_two_trays_is_shared():
    app = _app()
    ins = _inputs(app, {10: {"id": 10, "filament": {"id": 101}}, 11: {"id": 11, "filament": {"id": 101}}})
    assert ins[1].threemf_shared and ins[2].threemf_shared
    assert _has_log(app, "RFID_SLICER_SHARED slot=1 spool_id=10 filament_id=101")


def test_a_spool_missing_from_the_cache_counts_as_shared():
    app = _app()
    assert app._filament_ids_by_slot({1, 2}, {10: {"id": 10, "filament": {"id": 101}}}) == {1: 101, 2: None}
    ins = _inputs(app, {10: {"id": 10, "filament": {"id": 101}}})
    assert ins[1].threemf_shared and ins[2].threemf_shared
    assert _has_log(app, "RFID_SLICER_SHARED slot=2 spool_id=11 filament_id=None")


def test_an_empty_cache_counts_as_shared():
    ins = _inputs(_app(), {})
    assert ins[1].threemf_shared and ins[2].threemf_shared
