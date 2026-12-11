#!/usr/bin/env python3
"""
IN-1688 part 1: Filament IQ helpers that hold state the app reads back keep their value across an HA restart.

An input_text / input_boolean / input_number / input_select with `initial:` is reset to that value every time
Home Assistant starts. Without `initial:` HA restores the last value. IN-1687: `initial: ""` on
filament_iq_last_printer_serial blanked it on each HA restart, and the app only writes it at its own startup.

The per-slot helpers below are written by ams_rfid_reconcile and read back by it on the next pass (sticky tray
identity, pending RFID window, non-RFID colour check, pending status). They already survive an AppDaemon
restart; they must survive an HA restart too. spool_id / expected_spool_id never had `initial:` and survived.
"""

import os

import yaml

PACKAGE = os.path.join(os.path.dirname(__file__), "..", "ha-config", "packages", "filament_iq.yaml")
SLOTS = range(1, 7)

STATE_HELPERS = ["filament_iq_last_printer_serial"] + [
    f"ams_slot_{n}_{kind}"
    for n in SLOTS
    for kind in (
        "spool_id",
        "expected_spool_id",
        "status",
        "tray_signature",
        "expected_color_hex",
        "rfid_pending_until",
    )
]


def _input_text():
    with open(PACKAGE, encoding="utf-8") as fh:
        return yaml.safe_load(fh)["input_text"]


def test_state_helpers_are_declared():
    helpers = _input_text()
    missing = [h for h in STATE_HELPERS if h not in helpers]
    assert missing == []


def test_state_helpers_have_no_initial():
    helpers = _input_text()
    reset_on_restart = [h for h in STATE_HELPERS if "initial" in (helpers.get(h) or {})]
    assert reset_on_restart == [], "these reset on every HA restart: %s" % reset_on_restart
