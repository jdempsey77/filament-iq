"""IN-1871: prove.sh counts a skipped run as ERROR, never PASS, and a crash as ERROR, never FAIL (filament-iq#190
gate follow-ups). Either one read the other way prints PROVEN with nothing proven.

A print_ops scenario skips (pytest exit 0) when the print-ops ref has no ui/bot_bind.py or print-ops' deps are
missing. Read as PASS, a fix ref that only skipped would print PROVEN with nothing proven. Here a throwaway print-ops
repo has a broken ui/bot_bind.py at the first commit (a FAIL with the deps installed, a skip without) and none at the
second (always a skip). prove.sh must report the second as ERROR and exit 1."""

import os
import shutil
import subprocess
import sys

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
PROVE = os.path.join(HERE, "harness", "prove.sh")
SCENARIO = "22_bot_bind_empty_tray_reply"


def _git(repo, *args):
    subprocess.run(["git", "-C", str(repo), "-c", "user.name=harness", "-c", "user.email=harness@example.invalid",
                    "-c", "commit.gpgsign=false", *args], check=True, capture_output=True)


@pytest.mark.skipif(shutil.which("git") is None or shutil.which("sh") is None, reason="needs git and sh")
def test_skipped_fix_run_is_error_not_proven(tmp_path):
    po = tmp_path / "print-ops"
    (po / "ui").mkdir(parents=True)
    _git(po, "init", "-q")
    (po / "ui" / "bot_bind.py").write_text("raise ImportError('broken on purpose')\n")
    _git(po, "add", "ui")
    _git(po, "commit", "-q", "-m", "pre")
    (po / "ui" / "bot_bind.py").unlink()
    (po / "ui" / "README").write_text("no bot_bind.py here: the scenario skips\n")
    _git(po, "add", "-A", "ui")
    _git(po, "commit", "-q", "-m", "fix")

    scratch = tmp_path / "tmp"
    scratch.mkdir()
    env = dict(os.environ, PROVE_PRINT_OPS=str(po), PYTHON=sys.executable, TMPDIR=str(scratch))
    env.pop("HARNESS_PRINT_OPS", None)
    r = subprocess.run(["sh", PROVE, SCENARIO, "HEAD~1", "HEAD"], env=env, capture_output=True, text=True, timeout=300)
    out = r.stdout + r.stderr
    fix_line = [ln for ln in out.splitlines() if ln.strip().startswith("fix ")]
    assert fix_line and fix_line[0].rstrip().endswith("ERROR"), out
    pre_line = [ln for ln in out.splitlines() if ln.strip().startswith("pre-fix ")]
    assert pre_line and pre_line[0].rstrip().endswith("ERROR"), out   # skip (no deps) or import crash: never FAIL
    assert "PROVEN: fails before the fix" not in out, out
    assert "NOT PROVEN" in out, out
    assert r.returncode == 1, out


@pytest.mark.skipif(shutil.which("git") is None or shutil.which("sh") is None, reason="needs git and sh")
def test_crash_at_pre_fix_ref_is_error_not_fail(tmp_path):
    """A pre-fix ref whose app code crashes while the scenario runs (pytest exit 1, like a real FAIL) must be ERROR:
    only the harness check finding mismatches is FAIL. A throwaway copy of this repo: the first commit's reconcile
    app raises in initialize, the second has the real apps (scenario 19 passes there). Old logic printed PROVEN."""
    root = os.path.dirname(HERE)
    repo = tmp_path / "fiq"
    shutil.copytree(os.path.join(root, "apps"), repo / "apps", ignore=shutil.ignore_patterns("__pycache__"))
    shutil.copytree(os.path.join(HERE, "harness"), repo / "tests" / "harness",
                    ignore=shutil.ignore_patterns("__pycache__"))
    for f in ("conftest.py", "test_consumption_harness.py"):
        shutil.copy(os.path.join(HERE, f), repo / "tests" / f)
    real = (repo / "apps" / "filament_iq" / "ams_rfid_reconcile.py").read_text()
    _git(repo, "init", "-q")
    # a crash while the scenario runs (pytest exit 1, "1 failed"), not at import (exit 2, already ERROR)
    (repo / "apps" / "filament_iq" / "ams_rfid_reconcile.py").write_text(
        real + "\n\ndef _crash(self, *a, **k):\n    raise RuntimeError('crash on purpose')\n\n\n"
        "AmsRfidReconcile.initialize = _crash\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "pre: crashes")
    (repo / "apps" / "filament_iq" / "ams_rfid_reconcile.py").write_text(real)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "fix: real apps")

    scratch = tmp_path / "tmp"
    scratch.mkdir()
    env = dict(os.environ, PYTHON=sys.executable, TMPDIR=str(scratch))
    for k in ("PROVE_PRINT_OPS", "HARNESS_PRINT_OPS", "FIQ_HARNESS_APPS"):
        env.pop(k, None)
    prove = str(repo / "tests" / "harness" / "prove.sh")
    r = subprocess.run(["sh", prove, "19_nonrfid_swap_leftover_tray", "HEAD~1", "HEAD"], env=env,
                       capture_output=True, text=True, timeout=300)
    out = r.stdout + r.stderr
    pre_line = [ln for ln in out.splitlines() if ln.strip().startswith("pre-fix ")]
    fix_line = [ln for ln in out.splitlines() if ln.strip().startswith("fix ")]
    assert pre_line and pre_line[0].rstrip().endswith("ERROR"), out
    assert fix_line and fix_line[0].rstrip().endswith("PASS"), out
    assert "PROVEN: fails before the fix" not in out, out
    assert r.returncode == 1, out
