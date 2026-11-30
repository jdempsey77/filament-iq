"""IN-1496: a tray's tray_uuid is a spool identity only when the tray has a readable tag. The AMS reports a run-out
or untagged tray as all zeros; read as a uuid, start '<real>' != end '000...0' looked like a spool swap, so the spool
was never set Empty and no depletion alert fired (harness scenarios 06 and 08)."""

import pytest

from filament_iq.ams_print_usage_sync import _tag_uuid

REAL = "0A1B2C3D4E5F60718293A4B5C6D7E8F9"


@pytest.mark.parametrize("raw", ["0" * 32, "0" * 16, "", None, "unknown", "unavailable", "None", "  "])
def test_a_tray_with_no_readable_tag_has_no_identity(raw):
    assert _tag_uuid(raw) == ""


def test_a_real_tag_keeps_its_identity_so_a_tag_to_tag_change_is_still_a_swap():
    other = "F" * 32
    assert _tag_uuid(f" {REAL} ") == REAL and _tag_uuid(other) == other and _tag_uuid(REAL) != _tag_uuid(other)
