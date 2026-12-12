#!/usr/bin/env python3
"""
IN-1688 part 2: when Home Assistant comes back, refill a blanked persisted-serial helper.

IN-1687: HA restarted and blanked input_text.filament_iq_last_printer_serial. AppDaemon only
reconnected (the app did not re-initialize), so the startup serial write never ran again and the
helper stayed blank for hours. On HA's return (AppDaemon's `plugin_started`, or HA's
`homeassistant_started`) the app now refills the helper, but only when it is blank:
  - blank -> refilled with the configured serial
  - already set (same or different serial) -> untouched, no quarantine
  - unknown / unavailable -> untouched (not ready is not blank)
  - the swap check and quarantine stay on the startup path only
"""

import pytest

from test_serial_delta import _build_app as _build_serial_app, _writes_for, _logged, SERIAL_ENTITY
from filament_iq.ams_rfid_reconcile import AmsRfidReconcile

RECONNECT_EVENTS = ("plugin_started", "homeassistant_started")


def _build_app(*a, **k):
    r = _build_serial_app(*a, **k)
    r._schedule_reconcile = lambda reason: None  # the harness has no debounce timer state
    return r


def _fire(r, event_name):
    if event_name == "plugin_started":
        r._on_plugin_started(event_name, {"name": "HASS"}, {})
    else:
        r._on_homeassistant_start(event_name, {}, {})


def _no_quarantine(r):
    assert not _logged(r, "SERIAL_QUARANTINE_APPLIED")
    assert not _logged(r, "SERIAL_DELTA_DETECTED")
    for slot in r._physical_ams_slots:
        assert not _writes_for(r, f"input_text.ams_slot_{slot}_status")
        assert not _writes_for(r, f"input_text.ams_slot_{slot}_unbound_reason")


@pytest.mark.parametrize("event_name", RECONNECT_EVENTS)
def test_blank_serial_is_refilled_on_reconnect(event_name):
    r = _build_app("", slots={1: {"spool_id": 5, "expected": 5}})
    _fire(r, event_name)
    writes = _writes_for(r, SERIAL_ENTITY)
    assert writes and writes[-1]["value"] == "your_printer_serial"
    assert _logged(r, "SERIAL_REFILLED")
    _no_quarantine(r)


@pytest.mark.parametrize("event_name", RECONNECT_EVENTS)
def test_whitespace_only_serial_counts_as_blank(event_name):
    r = _build_app("  ")
    _fire(r, event_name)
    writes = _writes_for(r, SERIAL_ENTITY)
    assert writes and writes[-1]["value"] == "your_printer_serial"


@pytest.mark.parametrize("event_name", RECONNECT_EVENTS)
@pytest.mark.parametrize("persisted", ["your_printer_serial", "OLDSERIAL999"])
def test_set_serial_is_untouched_and_never_quarantined(event_name, persisted):
    # A different persisted serial is a real swap: that is the startup path's job, not the reconnect's.
    r = _build_app(persisted, slots={1: {"spool_id": 11, "expected": 11}})
    _fire(r, event_name)
    assert _writes_for(r, SERIAL_ENTITY) == []
    assert not _logged(r, "SERIAL_REFILLED")
    _no_quarantine(r)


@pytest.mark.parametrize("event_name", RECONNECT_EVENTS)
@pytest.mark.parametrize("persisted", ["unknown", "unavailable", "Unknown"])
def test_not_ready_serial_is_untouched(event_name, persisted):
    r = _build_app(persisted)
    _fire(r, event_name)
    assert _writes_for(r, SERIAL_ENTITY) == []
    assert not _logged(r, "SERIAL_REFILLED")
    _no_quarantine(r)


@pytest.mark.parametrize("event_name", RECONNECT_EVENTS)
def test_detection_disabled_never_writes(event_name):
    r = _build_app("", include_serial_helper=False)
    r._serial_detection_enabled = False
    _fire(r, event_name)
    assert _writes_for(r, SERIAL_ENTITY) == []


@pytest.mark.parametrize("event_name", RECONNECT_EVENTS)
def test_blank_serial_with_no_configured_serial_is_left_alone(event_name):
    r = _build_app("", current_serial="")
    _fire(r, event_name)
    assert _writes_for(r, SERIAL_ENTITY) == []


def test_homeassistant_started_still_schedules_a_reconcile():
    r = _build_app("")
    reasons = []
    r._schedule_reconcile = reasons.append
    _fire(r, "homeassistant_started")
    assert reasons == ["homeassistant_started"]


def test_initialize_listens_for_both_reconnect_events():
    r = _build_app("your_printer_serial")
    events = {}
    r.listen_event = lambda cb, event=None, **k: events.setdefault(event, cb)
    r._validate_config = lambda *a, **k: None
    r._check_spoolman_connectivity = lambda: None
    r.entity_exists = lambda *a, **k: True  # HA's state is loaded (IN-1697: otherwise initialize() waits, wiring nothing)
    AmsRfidReconcile.initialize(r)
    assert events.get("plugin_started") == r._on_plugin_started
    assert events.get("homeassistant_started") == r._on_homeassistant_start
