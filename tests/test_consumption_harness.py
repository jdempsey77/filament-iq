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

_SCENARIOS = sorted(glob.glob(os.path.join(_HARNESS, "scenarios", "*.json")))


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


@pytest.mark.parametrize("path", _params())
def test_consumption_scenario(path, tmp_path, monkeypatch):
    sc = _load(path)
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
