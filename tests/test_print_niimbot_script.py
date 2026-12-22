"""scripts/print_niimbot.sh: where it finds Spoolman (IN-1831).

The script used to fall back to a built-in LAN address when SPOOLMAN_URL was set
nowhere. This repo is public, so it carries no real address: with no setting the
script now stops before any request and says what to set.

Each test runs the real script with a fake HOME and a fake `curl` on PATH that
records the URL it was asked for and then fails, so nothing reaches a network and
no label is printed.
"""
import os
import re
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts" / "print_niimbot.sh"

FAKE_CURL = """#!/bin/sh
for a in "$@"; do last="$a"; done
printf '%s\\n' "$last" >> "$CURL_LOG"
exit 22
"""


@pytest.fixture
def run(tmp_path):
    home = tmp_path / "home"
    (home / ".config" / "filament_iq").mkdir(parents=True)
    bindir = tmp_path / "bin"
    bindir.mkdir()
    curl = bindir / "curl"
    curl.write_text(FAKE_CURL)
    curl.chmod(0o755)
    log = tmp_path / "curl.log"

    def go(config_text=None, env_url=None):
        if config_text is not None:
            (home / ".config" / "filament_iq" / "monitor-config.conf").write_text(config_text)
        env = {"HOME": str(home), "PATH": f"{bindir}:/usr/bin:/bin", "CURL_LOG": str(log)}
        if env_url is not None:
            env["SPOOLMAN_URL"] = env_url
        r = subprocess.run(["bash", str(SCRIPT), "42"], env=env, capture_output=True, text=True, timeout=30)
        asked = log.read_text().split() if log.exists() else []
        return r, asked

    return go


def test_with_spoolman_set_nowhere_it_stops_before_any_request_and_says_what_to_set(run):
    r, asked = run(config_text="# SPOOLMAN_URL=http://example.invalid:7912\nAMS_SLOTS=1\n")
    assert r.returncode != 0
    assert asked == []
    assert "SPOOLMAN_URL" in r.stderr
    assert "monitor-config.conf" in r.stderr


def test_without_any_config_file_it_also_stops_before_any_request(run):
    r, asked = run()
    assert r.returncode != 0
    assert asked == []


def test_it_asks_the_spoolman_named_in_the_monitor_config(run):
    r, asked = run(config_text="AMS_SLOTS=1\nSPOOLMAN_URL=http://spoolman.test:7912/\n")
    assert asked == ["http://spoolman.test:7912/api/v1/spool/42"]
    assert r.returncode != 0          # the fake curl fails: no label is made


def test_the_environment_wins_over_the_config(run):
    r, asked = run(config_text="SPOOLMAN_URL=http://from-config.test:7912\n", env_url="http://from-env.test:7912")
    assert asked == ["http://from-env.test:7912/api/v1/spool/42"]


PRIVATE_V4 = re.compile(r"(?<![\d.])(?:10\.\d{1,3}|192\.168|172\.(?:1[6-9]|2\d|3[01]))\.\d{1,3}\.\d{1,3}(?![\d.])")


def test_no_script_carries_a_private_network_address():
    hits = [f"{p.relative_to(ROOT)}:{n}"
            for p in sorted((ROOT / "scripts").rglob("*")) if p.is_file() and p.suffix in (".sh", ".py", "")
            for n, line in enumerate(p.read_text(errors="replace").splitlines(), 1) if PRIVATE_V4.search(line)]
    assert hits == []
