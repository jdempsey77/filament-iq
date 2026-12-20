"""IN-1876: an RFID tag names the exact Bambu product (filament_id GFA00). The RFID sig fallback's unenrolled search
must not pick a spool whose Spoolman external_id is a DIFFERENT Bambu filament id (GFA01, PLA Matte), even with the same
material and colour. Found by the IN-1871 harness (scenario 21; 21c is the control). Only Bambu-shaped ids narrow: a
spool with no external_id or another kind of id matches as before, and a non-RFID tray never narrows on its id."""

import pytest

import test_ams_rfid_reconcile as h

BLACK = "000000"


def _app():
    r = h.TestableReconcile(h.FakeSpoolman([], []), {}, args=h._DEFAULT_ARGS)
    r._is_spool_active_in_other_slot = lambda sid, slot: False
    return r


def _spool(sid, external_id):
    s = h._spool(sid, color_hex=BLACK, material="PLA", name="Bambu PLA", lot_nr="")
    if external_id is None:
        s["filament"].pop("external_id", None)
    else:
        s["filament"]["external_id"] = external_id
    return s


TRAY = {"type": "PLA", "color_hex": BLACK, "filament_id": "GFA00"}


@pytest.mark.parametrize("external_id, rfid_tray, kept", [
    ("GFA01", True, False),           # the bug: a different Bambu product on an RFID tray
    ("GFA00", True, True),            # the same product
    ("gfa01", True, False),           # case ignored
    (None, True, True),               # no external_id: material + colour, as before
    ("bambu_pla_black", True, True),  # not a Bambu id (SpoolmanDB style): as before
    ("GFL99", True, False),           # unchanged older rule: a Bambu-vendor spool with a generic id is never a candidate
    ("GFA01", False, True),           # non-RFID tray: its filament_id is only what was last set
])
def test_unenrolled_candidates_filament_id(external_id, rfid_tray, kept):
    r = _app()
    got = r._unenrolled_candidates_for_tray(dict(TRAY), [_spool(77, external_id)], 2, rfid_tray=rfid_tray)
    assert (got == [77]) is kept, got


def test_generic_tray_id_never_narrows():
    """A tray reading a generic id (GFL99) says nothing about the product: no narrowing even on an RFID tray."""
    r = _app()
    got = r._unenrolled_candidates_for_tray({"type": "PLA", "color_hex": BLACK, "filament_id": "GFL99"},
                                            [_spool(77, "GFA01")], 2, rfid_tray=True)
    assert got == [77]


def test_skip_is_logged():
    r = _app()
    logs = []
    r.log = lambda msg, level="INFO", *a, **k: logs.append(msg)
    r._unenrolled_candidates_for_tray(dict(TRAY), [_spool(77, "GFA01")], 2, rfid_tray=True)
    assert any("RFID_SIG_CANDIDATE_SKIPPED slot=2 spool_id=77 tray_filament_id=GFA00 spool_external_id=GFA01" in m
               for m in logs), logs
