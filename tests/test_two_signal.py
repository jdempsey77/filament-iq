"""IN-1805 2b-2: the two-signal rule for destructive writes.

A destructive write (remaining -> 0, location -> Empty, a charge of a spool's whole remaining, a weight set from the
gauge) needs identity evidence plus activity evidence. One signal alone writes nothing destructive; the spool keeps its
number and, where its signals disagree, a Disagree record (2b-1) holds the gap for the resolver.

Three paths had one signal:
- an empty tray at the finish charged a spool its whole remaining (`3mf_depleted`) even when the tray went empty while
  another slot was feeding (harness 15d);
- reconcile moved a previous occupant to Empty from `remaining <= 0` alone (harness 15b);
- 2a's seed took a never-charged spool's weight from one gauge reading (#170 gate follow-up).
"""
import datetime

import pytest

from filament_iq.consumption_engine import SlotInput, decide_consumption
from test_ams_print_usage_sync import _TestableUsageSync, _has_log
from test_rfid_gauge_stuck import _full_app


# ── engine: an empty tray is a runout only if the slot was feeding when it emptied ──

def _empty_slot(**kw):
    d = dict(slot=1, spool_id=11, is_rfid=False, tray_empty=True, tray_active_seconds=600.0, start_g=None, end_g=None,
             threemf_used_g=10.0, threemf_method="exact_color_material", spoolman_remaining=50.0,
             empty_age_s=660.0, normal_finish=True)
    d.update(kw)
    return SlotInput(**d)


def test_a_tray_that_emptied_while_idle_is_charged_its_slicer_grams_only():
    d = decide_consumption([_empty_slot(emptied_while_feeding=False)])[0]
    assert (d.method, d.consumption_g) == ("3mf_emptied_idle", 10.0)


def test_a_tray_that_emptied_while_feeding_is_still_a_depletion():
    d = decide_consumption([_empty_slot(emptied_while_feeding=True)])[0]
    assert (d.method, d.consumption_g) == ("3mf_depleted", 50.0)


def test_unknown_feeding_keeps_todays_depletion():
    d = decide_consumption([_empty_slot()])[0]            # emptied_while_feeding defaults to None
    assert d.method == "3mf_depleted"


def test_an_idle_empty_tray_without_a_slicer_figure_is_not_charged_its_remaining():
    d = decide_consumption([_empty_slot(threemf_used_g=None, threemf_method=None, emptied_while_feeding=False)])[0]
    assert d.method == "no_evidence" and d.consumption_g == 0.0
    assert "EMPTIED_WHILE_IDLE" in d.skip_reason


def test_a_feeding_empty_tray_without_a_slicer_figure_is_still_depleted_nonrfid():
    d = decide_consumption([_empty_slot(threemf_used_g=None, threemf_method=None, emptied_while_feeding=True)])[0]
    assert (d.method, d.consumption_g) == ("depleted_nonrfid", 50.0)


def test_an_rfid_tray_that_emptied_while_idle_is_not_charged_its_start_weight():
    d = decide_consumption([_empty_slot(is_rfid=True, start_g=50.0, end_g=0.0, emptied_while_feeding=False)])[0]
    assert (d.method, d.consumption_g) == ("3mf_emptied_idle", 10.0)


def test_an_rfid_tray_that_emptied_while_feeding_is_still_rfid_depleted():
    d = decide_consumption([_empty_slot(is_rfid=True, start_g=50.0, end_g=0.0, emptied_while_feeding=True)])[0]
    assert (d.method, d.consumption_g) == ("rfid_delta_depleted", 50.0)


def test_a_runout_split_is_untouched():
    d = decide_consumption([_empty_slot(threemf_method="runout_split_depleted", emptied_while_feeding=False)])[0]
    assert d.method == "3mf_depleted"


# ── usage sync: was the slot feeding when its tray emptied? ──

NOW = datetime.datetime(2026, 12, 15, 22, 0, 0)          # naive UTC, like the segments


def _feeding_app(segments, empty_age_s):
    app = _TestableUsageSync(state_map={})
    app._tray_active_times = {1: segments}
    app._now_utc = lambda: NOW.replace(tzinfo=datetime.timezone.utc)
    return app, empty_age_s


def _seg(start_ago_s, end_ago_s=None):
    return {"start": NOW - datetime.timedelta(seconds=start_ago_s),
            "end": None if end_ago_s is None else NOW - datetime.timedelta(seconds=end_ago_s)}


@pytest.mark.parametrize("segments, empty_age_s, want", [
    ([_seg(2160, 1460)], 660.0, False),        # 15d: fed until t=700, emptied at t=1500
    ([_seg(2160, 1460)], 1400.0, True),        # emptied 60 s after its segment ended: the AMS switch (grace)
    ([_seg(2160, 1460)], 1200.0, True),        # emptied 260 s after: still inside the 300 s grace
    ([_seg(2160, 1460)], 1100.0, False),       # 360 s after: outside it
    ([_seg(2160)], 660.0, True),               # still the active slot when it emptied
    ([_seg(600, 300)], 900.0, False),          # emptied before it ever fed
    ([], 660.0, None),                         # no segments (a restart): unknown
    ([_seg(2160, 1460)], None, None),          # no empty time: unknown
])
def test_emptied_while_feeding(segments, empty_age_s, want):
    app, age = _feeding_app(segments, empty_age_s)
    assert app._emptied_while_feeding(1, age) is want


# ── reconcile: a previous occupant at 0 g is moved to Shelf, never to Empty, on that alone ──
# (tests/test_ams_rfid_reconcile.py::test_prev_occupant_held_on_shelf_when_zero covers every slot)


# ── 2a's seed: a never-charged spool takes the gauge only when two readings agree ──

T0 = datetime.datetime(2026, 12, 15, 22, 0, tzinfo=datetime.timezone.utc)


def _seed_app(tmp_path, remain=60):
    app = _full_app(tmp_path, spoolman=1000.0, used=0.0, remain=remain)
    app._clock = T0
    app._now_utc = lambda: app._clock
    return app


def _check(app, minutes_later=0, remain=None):
    app._clock = app._clock + datetime.timedelta(minutes=minutes_later)
    if remain is not None:
        app._state_map[f"{app._tray_entity_by_slot[4]}::remain"] = remain
    app._reconcile_rfid_weights()


def test_one_reading_never_seeds(tmp_path):
    app = _seed_app(tmp_path)
    _check(app)
    assert app._patch_calls == []
    assert _has_log(app, "RFID_WEIGHT_SEED_PENDING slot=4 spool_id=10 rfid=600.0g")


def test_two_agreeing_readings_ten_minutes_apart_seed(tmp_path):
    app = _seed_app(tmp_path)
    _check(app)
    _check(app, minutes_later=10, remain=60)
    assert [(c["spool_id"], c["data"]) for c in app._patch_calls] == [(10, {"remaining_weight": 600.0})]
    assert _has_log(app, "RFID_WEIGHT_SEEDED slot=4 spool_id=10 rfid=600.0g spoolman_was=1000.0g")


def test_two_readings_too_close_in_time_wait(tmp_path):
    app = _seed_app(tmp_path)
    _check(app)
    _check(app, minutes_later=9, remain=60)
    assert app._patch_calls == []


def test_readings_one_gauge_step_apart_agree(tmp_path):
    app = _seed_app(tmp_path)
    _check(app)
    _check(app, minutes_later=10, remain=59)              # 10 g on a 1 kg tray: one step
    assert [c["data"] for c in app._patch_calls] == [{"remaining_weight": 590.0}]


def test_readings_that_disagree_start_over(tmp_path):
    app = _seed_app(tmp_path)
    _check(app)
    _check(app, minutes_later=10, remain=45)              # 150 g apart: not the same reading
    assert app._patch_calls == []
    _check(app, minutes_later=10, remain=45)              # agrees with the newer one, 10 min on
    assert [c["data"] for c in app._patch_calls] == [{"remaining_weight": 450.0}]
