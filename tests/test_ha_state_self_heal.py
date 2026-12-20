"""IN-1873: AppDaemon's state cache never loaded after an HA restart. The healer app (reconcile) restarts the AppDaemon
add-on once after FIQ_HA_STATE_HEAL_AFTER_S of waiting, pushes once if the state is still missing
FIQ_HA_STATE_PUSH_AFTER_S later, and never loops. The harness scenarios 20 / 20c run the whole story; these tests pin the
marker rules (no expiry, clear on ready, a broken marker file), that a loaded cache is never healed (the printer's
integration is down instead) and that only the healer acts."""

import datetime as dt
import json
import os

from filament_iq.ams_rfid_reconcile import AmsRfidReconcile
from filament_iq.base import FilamentIQBase


class _App(FilamentIQBase):
    FIQ_HA_STATE_HEALER = True

    def __init__(self, data_dir, now=1_000_000.0):
        self.args = {"data_dir": data_dir, "notify_service": "mobile_app_YOUR_DEVICE",
                     "printer_serial": "YOUR_PRINTER_SERIAL"}
        self.calls, self.logs, self.notes = [], [], []
        self.now = now
        self.cache = set()          # AppDaemon's state cache: empty unless a test loads it

    def entity_exists(self, entity_id, *a, **k):
        return entity_id in self.cache

    def datetime(self, *a, **k):
        return dt.datetime.fromtimestamp(self.now)

    def call_service(self, service, **kw):
        self.calls.append((service, kw))

    def log(self, msg, level="INFO", *a, **k):
        self.logs.append(msg)

    def fiq_notify(self, title, message, **kw):
        self.notes.append((title, kw.get("push")))


def _restarts(app):
    return [c for c in app.calls if c[0] == "hassio/addon_restart"]


def test_reconcile_is_the_one_healer():
    assert AmsRfidReconcile.FIQ_HA_STATE_HEALER is True
    assert FilamentIQBase.FIQ_HA_STATE_HEALER is False


def test_nothing_before_the_wait(tmp_path):
    app = _App(str(tmp_path))
    app._fiq_ha_state_heal("sensor.x", app.FIQ_HA_STATE_HEAL_AFTER_S - 30)
    assert app.calls == [] and app.notes == []


def test_restart_once_then_push_once(tmp_path):
    app = _App(str(tmp_path))
    app._fiq_ha_state_heal("sensor.x", 600)
    assert _restarts(app) == [("hassio/addon_restart", {"addon": "a0d7b954_appdaemon"})]
    app.now += 300
    app._fiq_ha_state_heal("sensor.x", 900)           # too soon after the restart: nothing
    assert len(_restarts(app)) == 1 and app.notes == []
    app.now += 300
    app._fiq_ha_state_heal("sensor.x", 1200)
    assert app.notes == [("Filament IQ: AppDaemon has no Home Assistant state", True)]
    for _ in range(5):                                   # however long it stays broken
        app.now += 600
        app._fiq_ha_state_heal("sensor.x", 2000)
    assert len(_restarts(app)) == 1 and len(app.notes) == 1


def test_the_marker_survives_a_new_app_instance(tmp_path):
    """The AppDaemon restart builds the app again: the marker in the data dir still allows no second restart."""
    first = _App(str(tmp_path))
    first._fiq_ha_state_heal("sensor.x", 600)
    second = _App(str(tmp_path), now=first.now + 60)
    second._fiq_ha_state_heal("sensor.x", 600)
    assert _restarts(second) == []


def test_ready_clears_the_marker(tmp_path):
    app = _App(str(tmp_path))
    app._fiq_ha_state_heal("sensor.x", 600)
    path = os.path.join(str(tmp_path), app.FIQ_HA_STATE_MARK)
    assert os.path.exists(path)
    app._fiq_note_ha_state_ready()
    assert not os.path.exists(path)
    assert any("HA_STATE_SELF_HEAL_WORKED" in m for m in app.logs)


def test_an_old_marker_still_blocks(tmp_path):
    """Once per broken cache, never in a loop: only the state loading clears the marker, not time (gate, #195)."""
    app = _App(str(tmp_path))
    with open(os.path.join(str(tmp_path), app.FIQ_HA_STATE_MARK), "w") as fh:
        json.dump({"healed_at": app.now - 7 * 3600, "pushed": True}, fh)
    app._fiq_ha_state_heal("sensor.x", 600)
    assert _restarts(app) == [] and app.notes == []


def test_a_loaded_cache_is_not_healed(tmp_path):
    """The printer entity is missing but the cache holds Filament IQ's own helper: the printer's integration is down,
    not AppDaemon. No restart, no push, one log line (gate, #195)."""
    app = _App(str(tmp_path))
    app.cache = {app.FIQ_STATUS_ENTITY}
    for waited in (600, 630, 2400):
        app.now += 30
        app._fiq_ha_state_heal("sensor.x", waited)
    assert app.calls == [] and app.notes == []
    assert sum("HA_STATE_SELF_HEAL_SKIPPED" in m for m in app.logs) == 1
    assert not os.path.exists(os.path.join(str(tmp_path), app.FIQ_HA_STATE_MARK))


def test_a_broken_marker_file_counts_as_none(tmp_path):
    app = _App(str(tmp_path))
    with open(os.path.join(str(tmp_path), app.FIQ_HA_STATE_MARK), "w") as fh:
        fh.write("not json")
    app._fiq_ha_state_heal("sensor.x", 600)
    assert len(_restarts(app)) == 1


def test_the_slug_comes_from_the_args(tmp_path):
    app = _App(str(tmp_path))
    app.args["appdaemon_addon_slug"] = "local_appdaemon"
    app._fiq_ha_state_heal("sensor.x", 600)
    assert _restarts(app) == [("hassio/addon_restart", {"addon": "local_appdaemon"})]
