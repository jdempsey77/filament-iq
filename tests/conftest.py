import os
import sys
import types

import pytest

# One fake `hassapi` for every test module (IN-1502), installed before any of them is imported. The modules' own
# `if "hassapi" not in sys.modules` blocks then do nothing; the harness (tests/harness/fiq_harness.py) relies on this one.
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

# Locate the filament_iq package. The standalone repo keeps source at
# `apps/filament_iq/`; the home_assistant deployment lives at
# `appdaemon/apps/filament_iq/`. Accept either so a single conftest
# works in both layouts. If neither exists, skip the package's test
# files (partial checkout).
_REPO_ROOT = os.path.join(os.path.dirname(__file__), "..")
_FILAMENT_IQ_LAYOUTS = (
    os.path.join(_REPO_ROOT, "apps", "filament_iq"),
    os.path.join(_REPO_ROOT, "appdaemon", "apps", "filament_iq"),
)

collect_ignore_glob = []
if not any(os.path.isdir(p) for p in _FILAMENT_IQ_LAYOUTS):
    collect_ignore_glob.append("test_ams_*.py")
    collect_ignore_glob.append("test_threemf_*.py")
    collect_ignore_glob.append("test_consumption_engine.py")


class SpoolmanRecorder:
    """
    Records Spoolman API calls for assertion in integration tests.
    Use instead of log string matching for write verification.

    Inject into app:
        app._spoolman_use = recorder.use
        app._spoolman_patch = recorder.patch

    Then assert:
        recorder.assert_used(spool_id=10, weight=100.0)
        recorder.assert_patched_location(spool_id=10, location="Empty")
    """

    def __init__(self):
        self.use_calls = []
        self.patch_calls = []
        self._use_responses = {}

    def set_use_response(self, spool_id: int, remaining: float):
        """Configure what /use returns for a given spool_id."""
        self._use_responses[spool_id] = {
            "remaining_weight": remaining,
            "id": spool_id,
        }

    def use(self, spool_id: int, use_weight: float) -> dict:
        response = self._use_responses.get(
            spool_id,
            {"remaining_weight": 500.0, "id": spool_id},
        )
        self.use_calls.append({
            "spool_id": spool_id,
            "use_weight": use_weight,
            "response": dict(response),
        })
        return dict(response)

    def patch(self, spool_id: int, payload: dict) -> dict:
        self.patch_calls.append({"spool_id": spool_id, "payload": payload})
        return {"id": spool_id, **payload}

    def assert_used(self, spool_id: int, weight: float, tolerance: float = 0.1):
        calls = [c for c in self.use_calls if c["spool_id"] == spool_id]
        assert calls, (
            f"No /use call for spool_id={spool_id}. "
            f"All calls: {self.use_calls}"
        )
        assert abs(calls[0]["use_weight"] - weight) <= tolerance, (
            f"spool_id={spool_id}: expected ~{weight}g, "
            f"got {calls[0]['use_weight']}g"
        )

    def assert_not_used(self, spool_id: int):
        calls = [c for c in self.use_calls if c["spool_id"] == spool_id]
        assert not calls, (
            f"Unexpected /use call for spool_id={spool_id}"
        )

    def assert_patched_location(self, spool_id: int, location: str):
        calls = [
            c for c in self.patch_calls
            if c["spool_id"] == spool_id
            and c["payload"].get("location") == location
        ]
        assert calls, (
            f"No location PATCH '{location}' for spool_id={spool_id}. "
            f"All patches: {self.patch_calls}"
        )

    def assert_no_location_patch(self, spool_id: int):
        calls = [
            c for c in self.patch_calls
            if c["spool_id"] == spool_id
            and "location" in c["payload"]
        ]
        assert not calls, (
            f"Unexpected location PATCH for spool_id={spool_id}: {calls}"
        )

    @property
    def use_count(self) -> int:
        return len(self.use_calls)

    @property
    def patch_count(self) -> int:
        return len(self.patch_calls)


@pytest.fixture
def spoolman_recorder():
    return SpoolmanRecorder()



@pytest.fixture(autouse=True)
def _fiq_data_dir_in_tmp(tmp_path, monkeypatch):
    """Every app's default data dir is this test's temp dir (IN-1851): no test writes /addon_configs/..., and each
    test starts with no saved state."""
    try:
        from filament_iq.base import FilamentIQBase
    except ImportError:
        return
    monkeypatch.setattr(FilamentIQBase, "FIQ_DEFAULT_DATA_DIR", str(tmp_path / "fiq-data"))
