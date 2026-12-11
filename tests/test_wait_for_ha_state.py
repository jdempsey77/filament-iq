"""IN-1697: Filament IQ apps wait for Home Assistant's state before they start.

After an HA core restart, AppDaemon reconnects while HA is still starting. On 2026-12-11 its get_states request timed
out and it started the apps on an empty state cache: every read was "not found", listeners were wired blind, and a
print that started two minutes later was never tracked. An app that reads printer state (it has `printer_serial`)
now starts only once the printer's print_status entity is in AppDaemon's state. Until then it wires nothing, logs
HA_STATE_NOT_READY, and tries again later.

Driven through the real ams_print_usage_sync and runout_tracker apps with the harness's fake HA (tests/harness).
"""

import os
import sys

_HARNESS = os.path.join(os.path.dirname(__file__), "harness")
if _HARNESS not in sys.path:
    sys.path.insert(0, _HARNESS)

import fiq_harness  # noqa: E402
from filament_iq.base import FilamentIQBase  # noqa: E402

PRINT_STATUS = f"sensor.{fiq_harness.PREFIX}_print_status"
RETRY_S = getattr(FilamentIQBase, "FIQ_HA_STATE_RETRY_S", 30)


def _harness(tmp_path, monkeypatch, seeded):
    h = fiq_harness.Harness({"slots": [], "timeline": []}, tmp_path)
    h.patch_edges(monkeypatch)
    if seeded:
        h._seed_entities()
    h._start_apps()
    return h


def _apps(h):
    return (h.usage, h.runout)


def _wiring(h):
    """What each app listens to: (app, callback, entity, attribute)."""
    return sorted((app.name, cb.__name__, ent, str(attr)) for app, cb, ent, attr, _ in h.ha.listeners)


def _lines(app, tag):
    return [(level, msg) for _, level, msg in app.logs if msg.startswith(tag)]


def test_empty_state_at_init_wires_nothing_and_schedules_a_retry(tmp_path, monkeypatch):
    h = _harness(tmp_path, monkeypatch, seeded=False)
    assert h.ha.listeners == []
    for app in _apps(h):
        not_ready = _lines(app, "HA_STATE_NOT_READY")
        assert len(not_ready) == 1, app.logs
        assert PRINT_STATUS in not_ready[0][1] and f"retrying in {RETRY_S}s" in not_ready[0][1]
        assert [t for t in h.ha.timers if t[2] is app], f"{app.name}: no retry scheduled"


def test_state_appears_and_the_next_retry_initialises_as_today(tmp_path, monkeypatch):
    today = _harness(tmp_path / "today", monkeypatch, seeded=True)
    h = _harness(tmp_path / "late", monkeypatch, seeded=False)
    h._seed_entities()
    h.ha.advance_to(h.clock.now + RETRY_S)
    assert _wiring(h) == _wiring(today) != []
    for app in _apps(h):
        assert len(_lines(app, "HA_STATE_READY")) == 1, app.logs


def test_state_present_at_first_init_starts_at_once(tmp_path, monkeypatch):
    h = _harness(tmp_path, monkeypatch, seeded=True)
    assert PRINT_STATUS in {ent for _, _, ent, _, _ in h.ha.listeners}
    for app in _apps(h):
        assert not _lines(app, "HA_STATE_NOT_READY")
        assert not _lines(app, "HA_STATE_READY")


def test_keeps_waiting_and_says_so_at_a_bounded_rate(tmp_path, monkeypatch):
    h = _harness(tmp_path, monkeypatch, seeded=False)
    h.ha.advance_to(h.clock.now + 20 * 60)
    assert h.ha.listeners == []
    for app in _apps(h):
        assert len(_lines(app, "HA_STATE_NOT_READY")) <= 5, app.logs
        assert [lvl for lvl, _ in _lines(app, "HA_STATE_NOT_READY")][-1] == "ERROR"
        assert [t for t in h.ha.timers if t[2] is app], f"{app.name} gave up"


class _NoPrinterApp(FilamentIQBase):
    """An app with no printer_serial (label printer, dropdown sync): it reads no printer state, so it never waits."""

    def __init__(self):
        super().__init__(None, "no_printer_app", None, {}, None, None, None)
        self.args = {}
        self.name = "no_printer_app"
        self.started = False

    def get_state(self, entity_id=None, attribute=None, **kw):
        return None

    def entity_exists(self, entity_id, namespace=None, **kw):
        return False

    def listen_state(self, *a, **kw):
        return "listener"

    def call_service(self, *a, **kw):
        return None

    def initialize(self):
        self.started = True


def test_app_without_a_printer_starts_at_once(tmp_path):
    app = _NoPrinterApp()
    app.args["data_dir"] = str(tmp_path)
    app.initialize()
    assert app.started


class _CacheThatRaises(dict):
    """An AppDaemon whose entity check raises on an empty (None) state cache instead of answering False."""

    def __contains__(self, key):
        raise TypeError("argument of type 'NoneType' is not iterable")


def test_an_entity_check_that_raises_counts_as_not_ready_and_still_retries(tmp_path, monkeypatch):
    h = fiq_harness.Harness({"slots": [], "timeline": []}, tmp_path)
    h.patch_edges(monkeypatch)
    h.ha.entities = _CacheThatRaises(h.ha.entities)
    h._start_apps()
    assert h.ha.listeners == []
    for app in _apps(h):
        not_ready = _lines(app, "HA_STATE_NOT_READY")
        assert len(not_ready) == 1, app.logs
        assert "TypeError" in not_ready[0][1], not_ready
        assert [t for t in h.ha.timers if t[2] is app], f"{app.name}: no retry scheduled"
