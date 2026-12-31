"""IN-1494: filament consumption scenarios, run against the real apps through tests/harness/fiq_harness.py.

One test per tests/harness/scenarios/*.json. A scenario whose correct answer today's code gets wrong carries
an "xfail" block (reason + IN id) and runs as xfail(strict=True): when a fix makes it pass, the strict xfail
fails the suite until the block is removed, so a fix is always proven by its scenario.
"""

import glob
import json
import os
import sys

import pytest

_HARNESS = os.path.join(os.path.dirname(__file__), "harness")
if _HARNESS not in sys.path:
    sys.path.insert(0, _HARNESS)

import fiq_harness  # noqa: E402
import printops_world  # noqa: E402

_SCENARIOS = sorted(glob.glob(os.path.join(_HARNESS, "scenarios", "*.json")))
_EVENTS = {"print_start", "active_slot", "rfid", "progress", "runout", "offline", "online", "pause", "resume", "idle",
           "end", "restart", "tray", "untyped", "remove", "load", "bind", "unbind", "ha_restart",
           "bot_bind", "bot_unbind", "printer_error", "print_card", "ops_bot_say", "printer_integration"}  # IN-1871: from load on


def _load(path):
    with open(path) as fh:
        return json.load(fh)


def _params():
    out = []
    for path in _SCENARIOS:
        sc = _load(path)
        marks = []
        if sc.get("xfail"):
            marks.append(pytest.mark.xfail(strict=True, reason=f"{sc['xfail']['in']}: {sc['xfail']['reason']}"))
        out.append(pytest.param(path, id=sc["id"], marks=marks))
    return out


def test_scenario_files_are_valid():
    assert _SCENARIOS, "no scenario files"
    # IN-1494: the spec's 13 scenarios (06b and 07b are extra variants) must all be here
    assert {os.path.basename(p)[:2] for p in _SCENARIOS} >= {f"{i:02d}" for i in range(1, 14)}
    for path in _SCENARIOS:
        sc = _load(path)
        assert sc["id"] == os.path.basename(path)[:-5], path
        assert sc["timeline"] and sc["expect"], path
        if sc.get("xfail"):
            assert sc["xfail"]["reason"] and sc["xfail"]["in"].startswith("IN-"), path
        assert isinstance(sc.get("reconcile", False), bool), path
        for ev in sc["timeline"]:
            assert ev["event"] in _EVENTS, f"{path}: unknown event {ev['event']!r}"
        # gate on #194: an ops-bot sentence without "ops_bot": true runs nothing and answers 'missing', which a strict
        # xfail could hide; a bot_bind / bot_unbind / print_card needs "print_ops": true the same way
        events = {ev["event"] for ev in sc["timeline"]}
        if "ops_bot_say" in events:
            assert sc.get("ops_bot") is True, f"{path}: ops_bot_say needs \"ops_bot\": true"
        if events & {"bot_bind", "bot_unbind", "print_card", "ops_bot_say"}:
            assert sc.get("print_ops") is True, f"{path}: a print-ops event needs \"print_ops\": true"
        for sid, kinds in (sc["expect"].get("no_write") or {}).items():
            assert kinds and set(kinds) <= set(fiq_harness.NO_WRITE_KINDS), f"{path}: no_write {sid}: {kinds}"
    # IN-1804: the IN-1800 cases, each guarding the spool it must not harm with a "should NOT write" assertion
    by_id = {os.path.basename(p)[:-5]: _load(p) for p in _SCENARIOS}
    for sid in ("14_same_tag_gauge_rise", "15_idle_slot_removed_mid_print", "16_gauge_noise",
                "17_wrong_zero_in_spoolman", "18_restart_mid_print"):
        assert sid in by_id, sid
        assert by_id[sid].get("reconcile") is True and by_id[sid]["expect"].get("no_write"), sid


# Events that talk to print-ops or ops-bot: a scenario with one of them needs those repos to mean anything.
_WORLD_EVENTS = {"bot_bind", "bot_unbind", "ops_bot_say", "print_card"}
_NEEDS = {"print_ops": "needs print-ops: set HARNESS_PRINT_OPS to a print-ops checkout (IN-1871)",
          "ops_bot": "needs ops-bot: set HARNESS_OPS_BOT to an ops-bot checkout with opsbot/ (IN-1869 part 2)"}


def _required():
    """HARNESS_REQUIRE=print_ops,ops_bot (CI's full-chain job): repos that must be there. Without one, its scenarios
    would skip, and a skip reads as green: test_required_repos_are_present fails the run instead (IN-1871 slice 3)."""
    names = {n.strip() for n in os.environ.get("HARNESS_REQUIRE", "").split(",") if n.strip()}
    unknown = names - set(_NEEDS)
    if unknown:
        pytest.fail(f"HARNESS_REQUIRE: unknown {sorted(unknown)}; use {sorted(_NEEDS)}")
    return names


def _required_missing():
    have = {"print_ops": printops_world.available(), "ops_bot": printops_world._load_ops_bot() is not None}
    return sorted(n for n in _required() if not have[n])


def _runnable(sc):
    """-> (scenario to run, skip reason or ""). IN-1871 rule 12-19 23:49: only the full chain (HARNESS_PRINT_OPS and
    HARNESS_OPS_BOT set) is a proof. Without them, a scenario that never talks to print-ops or ops-bot still runs
    Filament IQ's side (a unit test, so filament-iq's own CI keeps its coverage); one that does is skipped. A
    HARNESS_OPS_BOT path with no opsbot/ counts as missing, never as the scenario's expected failure (IN-1889)."""
    need_po = sc.get("print_ops") and not printops_world.available()
    need_bot = sc.get("ops_bot") and printops_world._load_ops_bot() is None
    if not (need_po or need_bot):
        return sc, ""
    if any(ev.get("event") in _WORLD_EVENTS for ev in sc.get("timeline", [])):
        return sc, _NEEDS["print_ops" if need_po else "ops_bot"]
    return {k: v for k, v in sc.items() if k not in ("print_ops", "ops_bot")}, ""


def test_world_free_scenarios_run_without_the_other_repos(monkeypatch, tmp_path):
    monkeypatch.delenv(printops_world.ENV, raising=False)
    monkeypatch.delenv(printops_world.OPS_BOT_ENV, raising=False)
    monkeypatch.setattr(printops_world, "_BOT", None)
    quiet = {"print_ops": True, "ops_bot": True, "timeline": [{"t": 0, "event": "ha_restart"}]}
    talks = {"print_ops": True, "ops_bot": True, "timeline": [{"t": 0, "event": "ops_bot_say", "say": "x"}]}
    assert _runnable(quiet) == ({"timeline": quiet["timeline"]}, "")
    assert "needs" in _runnable(talks)[1]
    monkeypatch.setenv(printops_world.OPS_BOT_ENV, str(tmp_path))          # set, but no opsbot/ in it (IN-1889)
    assert "needs" in _runnable({"ops_bot": True, "timeline": talks["timeline"]})[1]


def test_harness_require_names_each_missing_repo(monkeypatch, tmp_path):
    """IN-1871 slice 3: CI's full-chain job sets HARNESS_REQUIRE=print_ops,ops_bot. A required repo that can't load
    must fail the run: its scenarios would only skip, and a skip reads as green, proving nothing."""
    monkeypatch.delenv(printops_world.ENV, raising=False)
    monkeypatch.delenv(printops_world.OPS_BOT_ENV, raising=False)
    monkeypatch.setattr(printops_world, "_BOT", None)
    monkeypatch.setenv("HARNESS_REQUIRE", "print_ops,ops_bot")
    assert _required_missing() == ["ops_bot", "print_ops"]
    monkeypatch.setenv("HARNESS_REQUIRE", " ops_bot ")
    assert _required_missing() == ["ops_bot"]
    monkeypatch.setenv("HARNESS_REQUIRE", "")
    assert _required_missing() == []
    monkeypatch.setattr(printops_world, "available", lambda: True)       # present -> not missing
    monkeypatch.setattr(printops_world, "_load_ops_bot", lambda: object())
    monkeypatch.setenv("HARNESS_REQUIRE", "print_ops,ops_bot")
    assert _required_missing() == []


def test_harness_require_refuses_an_unknown_name(monkeypatch):
    """A typo (print-ops) must not quietly require nothing."""
    monkeypatch.setenv("HARNESS_REQUIRE", "print-ops")
    with pytest.raises(pytest.fail.Exception, match="unknown"):
        _required()


def test_required_repos_are_present():
    missing = _required_missing()
    assert not missing, f"HARNESS_REQUIRE names {missing}, but they can't be loaded (HARNESS_PRINT_OPS / HARNESS_OPS_BOT)"


@pytest.mark.parametrize("path", _params())
def test_consumption_scenario(path, tmp_path, monkeypatch):
    sc, missing = _runnable(_load(path))
    if missing:
        pytest.skip(missing)
    h = fiq_harness.Harness(sc, tmp_path)
    res = h.run(monkeypatch)
    bad = fiq_harness.check(sc, res)
    assert not bad, (
        f"{sc['id']} ({sc['title']}):\n  " + "\n  ".join(bad)
        + f"\ncharged={res['charged']} per_print={res['per_print']} methods={res['methods']}"
        + f"\nalerts={[a['title'] for a in res['alerts']]}\n--- app log ---\n{h.log_text()}"
    )


def test_the_shared_hassapi_fake_takes_the_app_args():
    """IN-1502: the harness used to install a bare Hass fake when imported first, and other test modules then
    built apps on it with AppDaemon's arguments (TypeError). tests/conftest.py installs the one fake for all."""
    import hassapi

    app = hassapi.Hass(None, "fake_app", None, {"k": 1}, None, None, None)
    assert app.args == {"k": 1}
    app.log("no-op")


def test_a_slot_without_filament_db_id_gets_the_same_id_every_run(tmp_path):
    """IN-1502: the fallback filament id came from hash(), which changes with PYTHONHASHSEED."""
    import subprocess

    code = (
        "import sys; sys.path.insert(0, sys.argv[1]); sys.path.insert(0, sys.argv[2]); import conftest, fiq_harness; "
        "sc = {'slots': [{'slot': 3, 'spool_id': 20, 'rfid': False, 'material': 'PETG', 'color': '000000', "
        "'spoolman_remaining_g': 700}]}; h = fiq_harness.Harness(sc, sys.argv[3]); h._seed_entities(); "
        "print(h.spoolman.spools[20]['filament']['id'])"
    )
    tests_dir = os.path.dirname(__file__)
    ids = set()
    for seed in ("1", "2", "3"):
        out = subprocess.run(
            [sys.executable, "-c", code, tests_dir, _HARNESS, str(tmp_path)],
            capture_output=True, text=True, timeout=60, env={**os.environ, "PYTHONHASHSEED": seed},
        )
        assert out.returncode == 0, out.stderr
        ids.add(out.stdout.strip())
    assert len(ids) == 1, ids


def test_no_write_assertion_catches_each_kind():
    """IN-1804: a "should NOT write" assertion must fail on the write it forbids, and only on a real change."""
    writes = [
        {"kind": "use", "spool_id": 99, "grams": 340.0, "t": 1, "print": "p"},
        {"kind": "use", "spool_id": 99, "grams": 0.0, "t": 2, "print": "p"},
        {"kind": "patch", "spool_id": 99, "body": {"remaining_weight": 0}, "before": {"remaining_weight": 340.0},
         "t": 3, "print": "p"},
        {"kind": "patch", "spool_id": 99, "body": {"location": "Empty"}, "before": {"location": "AMS1_Slot1"},
         "t": 4, "print": "p"},
        {"kind": "patch", "spool_id": 99, "body": {"location": "AMS1_Slot1"}, "before": {"location": "AMS1_Slot1"},
         "t": 5, "print": "p"},
        {"kind": "patch", "spool_id": 99, "body": {"archived": True}, "before": {"archived": False}, "t": 6,
         "print": "p"},
        {"kind": "patch", "spool_id": 99, "body": {"used_weight": 1000}, "before": {"used_weight": 660.0},
         "t": 7, "print": "p"},
        {"kind": "patch", "spool_id": 7, "body": {"location": "Empty"}, "before": {"location": "Shelf"}, "t": 8,
         "print": "p"},
    ]
    ts = lambda kinds: [w["t"] for w in fiq_harness.forbidden_writes(writes, 99, kinds)]  # noqa: E731
    assert ts(["use"]) == [1]
    assert ts(["remaining"]) == [3, 7]
    assert ts(["location"]) == [4]
    assert ts(["archived"]) == [6]
    assert ts(["any"]) == [1, 3, 4, 6, 7]
    with pytest.raises(ValueError):
        fiq_harness.forbidden_writes(writes, 99, ["zero"])
    sc = {"expect": {"no_write": {"99": ["location"]}, "location": {"99": "AMS1_Slot1"}}}
    res = {"charged": {}, "per_print": {}, "methods": {}, "alerts": [], "writes": writes,
           "spools": {99: {"remaining_g": 0.0, "location": "Empty", "archived": True}}}
    bad = fiq_harness.check(sc, res)
    assert any("location 'Empty' after" in b for b in bad), bad
    assert any("forbidden write at t=4" in b and "'AMS1_Slot1' -> 'Empty'" in b for b in bad), bad


def test_restart_rebuilds_the_apps_and_drops_the_old_listeners(tmp_path, monkeypatch):
    """IN-1804: a `restart` event stops every app (listeners, timers) and starts new instances."""
    sc = {"reconcile": True, "slots": [{"slot": 1, "spool_id": 10, "rfid": True, "remain": 50}],
          "timeline": [{"t": 0, "event": "restart", "down_s": 10}], "expect": {}}
    h = fiq_harness.Harness(sc, tmp_path)
    h.run(monkeypatch)
    assert h.restarts == 1 and len(h.apps) == 3 and h.reconcile in h.apps
    owners = {id(x[0]) for x in h.ha.listeners} | {id(t[2]) for t in h.ha.timers}
    assert owners <= {id(a) for a in h.apps}
    assert sum("AMS RFID reconcile initialized" in m for _, n, _, m in h.all_logs()) == 2


def test_function_local_time_import_uses_the_fake_clock(tmp_path, monkeypatch):
    """Gate follow-up on #169: reconcile imports time inside functions (ams_rfid_reconcile identity-stuck tracker,
    pending confirmation); that import reads sys.modules, so it must see the fake clock, not wall time."""
    sc = {"reconcile": True, "slots": [{"slot": 1, "spool_id": 10, "rfid": True, "remain": 50}],
          "timeline": [{"t": 0, "event": "rfid", "slot": 1, "remain": 49}], "expect": {}}
    h = fiq_harness.Harness(sc, tmp_path)
    h.run(monkeypatch)
    import time as local_time  # what `import time` inside an app function gets while the harness is patched
    assert local_time.time() == h.clock.now
    assert local_time.strftime("%Y", local_time.gmtime(0)) == "1970"  # the rest of the module is the real one
    for entry in (getattr(h.reconcile, "_rfid_identity_tracker", None) or {}).values():
        assert fiq_harness.EPOCH <= entry["change_ts"] <= h.clock.now, entry


def test_printer_error_replaces_its_attributes(tmp_path):
    """IN-1871 (fiq#191 gate follow-up): like ha-bambulab's sensor, binary_sensor.<prefix>_print_error carries only
    the current errors. A shorter later error or "on": false must not keep old N-Error text."""
    h = fiq_harness.Harness({"id": "x", "title": "x", "slots": [], "timeline": [], "expect": {}}, tmp_path)
    eid = f"binary_sensor.{fiq_harness.PREFIX}_print_error"
    h._ev_printer_error({"lines": ["first fault", "second fault"]})
    assert h.ha.entities[eid]["attributes"] == {"1-Error": "first fault", "2-Error": "second fault"}
    h._ev_printer_error({"lines": ["only fault"]})
    assert h.ha.entities[eid]["state"] == "on"
    assert h.ha.entities[eid]["attributes"] == {"1-Error": "only fault"}
    h._ev_printer_error({"on": False})
    assert h.ha.entities[eid]["state"] == "off"
    assert h.ha.entities[eid]["attributes"] == {}


def test_the_print_ops_import_env_does_not_leak_into_later_tests(tmp_path, monkeypatch):
    """IN-1878: printops_world._load used to leave HOME_ASSISTANT_TOKEN, PRINTER_ENTITY_PREFIX and PRINT_OPS_DATA_DIR
    in os.environ for the rest of the run. Stub ui modules (no print-ops checkout needed) record what they saw."""
    ui = tmp_path / "po" / "ui"
    ui.mkdir(parents=True)
    seen = tmp_path / "seen.json"
    for m in printops_world.MODULES:
        (ui / f"{m}.py").write_text(
            "import json, os\n"
            f"if {m!r} == 'printer':\n"
            f"    open({str(seen)!r}, 'w').write(json.dumps({{k: os.environ.get(k) for k in "
            "('HOME_ASSISTANT_URL', 'HOME_ASSISTANT_TOKEN', 'PRINTER_ENTITY_PREFIX', 'PRINT_OPS_DATA_DIR')}))\n")
    monkeypatch.setenv(printops_world.ENV, str(tmp_path / "po"))
    monkeypatch.setattr(printops_world, "_MODS", None)
    for k in ("HOME_ASSISTANT_TOKEN", "PRINTER_ENTITY_PREFIX", "PRINT_OPS_DATA_DIR"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("HOME_ASSISTANT_URL", "http://192.0.2.99:1")      # someone else's value is put back
    for m in printops_world.MODULES:
        monkeypatch.delitem(sys.modules, m, raising=False)
    monkeypatch.setattr(sys, "path", list(sys.path))
    try:
        printops_world._load(tmp_path)
        got = json.loads(seen.read_text())
        assert got["HOME_ASSISTANT_URL"] == printops_world.HA_URL           # the import saw the world's env
        assert got["HOME_ASSISTANT_TOKEN"].startswith("harness-")
        assert got["PRINT_OPS_DATA_DIR"].startswith(str(tmp_path))
        for k in ("HOME_ASSISTANT_TOKEN", "PRINTER_ENTITY_PREFIX", "PRINT_OPS_DATA_DIR"):
            assert k not in os.environ, k                                   # and it is gone after
        assert os.environ["HOME_ASSISTANT_URL"] == "http://192.0.2.99:1"
    finally:
        for m in printops_world.MODULES:
            sys.modules.pop(m, None)


def test_the_print_ops_clock_fakes_the_wall_clock_readers():
    """IN-1878: _FakeTimeMod passed localtime / gmtime / strftime / ctime to the real clock."""
    import time as _t

    w = type("W", (), {})()
    w.h = type("H", (), {})()
    w.h.clock = type("C", (), {"now": 86400.0 * 365})()
    ft = printops_world._FakeTimeMod(w)
    assert ft.gmtime() == _t.gmtime(86400.0 * 365)
    assert ft.localtime() == _t.localtime(86400.0 * 365)
    assert ft.strftime("%Y") == _t.strftime("%Y", _t.localtime(86400.0 * 365))
    assert ft.ctime() == _t.ctime(86400.0 * 365)
    assert ft.gmtime(0) == _t.gmtime(0)


def test_the_untyped_tray_is_the_live_one_on_every_ams_slot(tmp_path):
    """P1 12-31 / IN-2072: the fake untyped tray must be exactly what the live P1S reported (blank tag ids, not zeros:
    zeros hid the bug), on every AMS slot (1-4 AMS 2 Pro, 5-7 HT), whatever the tray held before. It is the same as
    an empty present tray (S1), int numbers included."""
    live = {"type": "Empty", "name": "Empty", "empty": True, "exists": True, "filament_id": "", "color": "#00000000",
            "remain": -1, "tag_uid": "", "tray_uuid": "", "state": 0, "unknown": False, "cols": [], "tray_weight": 0,
            "bed_temp": 0, "dry_temp": 0, "dry_time": 0}
    assert live.items() <= fiq_harness.UNTYPED_TRAY.items()
    assert "tray_info_idx" not in fiq_harness.UNTYPED_TRAY
    h = fiq_harness.Harness({"id": "x", "title": "x", "timeline": [], "expect": {},
                             "slots": [{"slot": 4, "spool_id": 9, "rfid": True, "remain": 50}]}, tmp_path)
    h._seed_entities()
    for slot in range(1, 8):
        h._ev_untyped({"slot": slot})
        rec = h.ha.entities[fiq_harness.tray_entity(slot)]
        assert rec["state"] == "Empty" and rec["attributes"] == fiq_harness.real_empty_tray(slot, True), slot
        assert live.items() <= rec["attributes"].items(), slot


def test_the_fake_trays_use_the_recorded_attribute_forms(tmp_path):
    """IN-2072 (README "Tray states"): no tray_info_idx attribute; empty trays have blank ids and int numbers, typed
    trays string numbers and attr state 3; the external spool has no exists and attr state 8."""
    h = fiq_harness.Harness({"id": "x", "title": "x", "timeline": [], "expect": {}, "slots": [
        {"slot": 1, "spool_id": 9, "rfid": True, "remain": 50, "filament_id": "GFA00"},
        {"slot": 2, "spool_id": 10, "rfid": False, "spoolman_remaining_g": 500, "filament_id": "GFL99"}]}, tmp_path)
    h._seed_entities()
    tray = {s: h.ha.entities[fiq_harness.tray_entity(s)]["attributes"] for s in fiq_harness.ALL_SLOTS}
    for a in tray.values():
        assert "tray_info_idx" not in a
    assert (tray[1]["state"], tray[1]["tray_weight"], tray[1]["bed_temp"], tray[1]["tag_uid"]) == (3, "1000", "0",
                                                                                                    f"{9:016X}")
    assert (tray[2]["tag_uid"], tray[2]["tray_uuid"], tray[2]["tray_weight"], tray[2]["remain"]) == (
        fiq_harness.NO_TAG, fiq_harness.NO_UUID, "0", -1)
    assert (tray[3]["state"], tray[3]["tray_weight"], tray[3]["tag_uid"], tray[3]["type"]) == (0, 0, "", "Empty")
    assert "exists" not in tray[8] and tray[8]["state"] == 8


def _printer_with(tmp_path, attrs):
    h = fiq_harness.Harness({"id": "x", "title": "x", "slots": [], "timeline": [], "expect": {}}, tmp_path)
    h._seed_entities()
    ent = fiq_harness.tray_entity(3)
    h.ha.set(ent, "Empty", attrs, replace_attributes=True)
    h.printer.set_filament(entity_id=ent, tray_type="PLA", tray_color="F0C040FF", tray_info_idx="GFL99")
    h.ha.advance_to(h.clock.now + 10)
    return h.ha.entities[ent]


def test_a_set_lands_on_a_loaded_untyped_tray(tmp_path):
    """P1 12-31 / IN-2072 (S1 -> S12 -> S13): the real printer sets a tray that holds a spool with no filament set
    (exists true, empty true). It then reads Generic PLA with zero ids, empty false, attr state 3, string numbers,
    remain -3 for the first report and -1 from the next one."""
    rec = _printer_with(tmp_path, fiq_harness.UNTYPED_TRAY)
    assert rec["state"] == "Generic PLA"
    a = rec["attributes"]
    assert (a["type"], a["name"], a["color"], a["filament_id"], a["empty"], a["exists"], a["state"]) == (
        "PLA", "Generic PLA", "#F0C040FF", "GFL99", False, True, 3)
    assert (a["tag_uid"], a["tray_uuid"], a["tray_weight"], a["remain"]) == (fiq_harness.NO_TAG, fiq_harness.NO_UUID,
                                                                              "0", -3)
    assert "tray_info_idx" not in a


def test_a_set_settles_to_remain_minus_one_and_wins_over_a_tag(tmp_path):
    """IN-2072 (12-28 13:46): a SET over a tray with a real tag wins: ids go to zeros, tray_weight "0". A user
    preset's name is the type. remain -3 settles to -1."""
    tagged = fiq_harness.real_typed_tray(3, "PLA", "Bambu PLA Basic", "#000000FF", "GFA00",
                                         tag_uid="A1B2C3D4E5F60718", tray_uuid="0F1E2D3C4B5A69788796A5B4C3D2E1F0",
                                         remain=80, tray_weight="1000")
    h = fiq_harness.Harness({"id": "x", "title": "x", "slots": [], "timeline": [], "expect": {}}, tmp_path)
    h._seed_entities()
    ent = fiq_harness.tray_entity(3)
    h.ha.set(ent, "Bambu PLA Basic", tagged, replace_attributes=True)
    h.printer.set_filament(entity_id=ent, tray_type="PLA", tray_color="FFFFFFFF", tray_info_idx="P1a2b3c4")
    h.ha.advance_to(h.clock.now + 30)
    rec = h.ha.entities[ent]
    a = rec["attributes"]
    assert (rec["state"], a["name"], a["filament_id"], a["tag_uid"], a["tray_uuid"], a["tray_weight"], a["remain"],
            a["empty"]) == ("PLA", "PLA", "P1a2b3c4", fiq_harness.NO_TAG, fiq_harness.NO_UUID, "0", -1, False)


def test_a_set_never_lands_on_a_tray_with_no_spool(tmp_path):
    """exists: false is no spool, whatever else the tray says: the SET must not land (the printer keeps it as
    last_set only). Without exists, an empty: true tray is no spool either, as before."""
    for attrs in (dict(fiq_harness.UNTYPED_TRAY, exists=False), dict(fiq_harness.UNTYPED_TRAY, exists=False,
                                                                       empty=False),
                  {"empty": True, "type": "", "color": "#00000000"}):
        rec = _printer_with(tmp_path, attrs)
        assert rec["state"] == "Empty" and rec["attributes"] == attrs, attrs
