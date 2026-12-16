"""IN-1805 2b-1: the Disagree + owed ledger.

One record per spool (never per slot: a record follows its spool when it moves or leaves the AMS) for a spool whose
two weight signals disagree, the RFID gauge and Spoolman, or whose print was charged against a Spoolman 0. Nothing in
a record is ever written to Spoolman by this module. The resolver (2b-3) closes records by rule, and the owed grams
are charged or dropped then, so a grams figure is never lost and never makes Spoolman go negative.

Record (JSON, `disagree.json` in the app's data_dir):
  {"<spool_id>": {"spool_id", "slot", "tray_uuid", "gauge_g", "spoolman_g", "reasons": [...],
                  "owed": [{"job": job_key, "g": grams, "at": iso}], "since": iso, "updated": iso,
                  "pushed": iso (only once the record's one push went out)}}

Owed entries are keyed by the print's job key, so a retried finish adds a print's grams once, not twice.
Pure: no Home Assistant, no Spoolman. The caller passes the clock and logs what it returns.
"""
import json
import os
import pathlib

REASON_GAUGE = "gauge_vs_spoolman"      # 2a: the post-print check found the gap past the band
REASON_ZERO = "spoolman_zero"           # a print on a spool Spoolman already shows at 0 (Decide 3A)
REASON_HELD = "depletion_held"          # IN-1575: a charge took Spoolman to 0 while the tray still reads filament
REASONS = (REASON_GAUGE, REASON_ZERO, REASON_HELD)


class DisagreeLedger:
    def __init__(self, path, dry_run=False):
        self.path = pathlib.Path(path) if path else None
        self.dry_run = bool(dry_run)
        self._records = None
        self.save_error = None
        self.dropped = []          # spool ids of records in the file that failed _valid (the caller logs them)

    # ── storage ─────────────────────────────────────────────────────
    def records(self) -> dict:
        if self._records is None:
            self._records = {}
            if self.path is not None:
                try:
                    data = json.loads(self.path.read_text())
                    if isinstance(data, dict):
                        self._records = {str(k): v for k, v in data.items() if _valid(v)}
                        self.dropped = sorted(str(k) for k in data if str(k) not in self._records)
                except (OSError, ValueError, TypeError):
                    pass
        return self._records

    def _save(self) -> bool:
        """False when the file could not be written (save_error says why). Dry run writes nothing (IN-1175)."""
        self.save_error = None
        if self.path is None or self.dry_run:
            return True
        try:
            tmp = pathlib.Path(str(self.path) + ".tmp")
            tmp.write_text(json.dumps(self.records(), sort_keys=True, indent=1))
            os.replace(tmp, self.path)
            return True
        except OSError as exc:
            self.save_error = str(exc)
            return False

    # ── reads ───────────────────────────────────────────────────────
    def get(self, spool_id):
        return self.records().get(str(spool_id))

    def owed_g(self, spool_id) -> float:
        rec = self.get(spool_id)
        return round(sum(float(o["g"]) for o in rec["owed"]), 2) if rec else 0.0

    # ── writes ──────────────────────────────────────────────────────
    def note(self, spool_id, reason, now_iso, slot=None, tray_uuid=None, gauge_g=None, spoolman_g=None):
        """Open the spool's record, or update the one already open. Returns (record, opened: bool)."""
        if reason not in REASONS:
            raise ValueError(f"unknown Disagree reason {reason!r}")
        key = str(int(spool_id))
        recs = self.records()
        rec = recs.get(key)
        opened = rec is None
        if opened:
            rec = {"spool_id": int(spool_id), "slot": None, "tray_uuid": None, "gauge_g": None,
                   "spoolman_g": None, "reasons": [], "owed": [], "since": now_iso, "updated": now_iso}
            recs[key] = rec
        if reason not in rec["reasons"]:
            rec["reasons"].append(reason)
        for field, value in (("slot", slot), ("tray_uuid", tray_uuid)):
            if value not in (None, ""):
                rec[field] = value
        if gauge_g is not None:
            rec["gauge_g"] = round(float(gauge_g), 1)
        if spoolman_g is not None:
            rec["spoolman_g"] = round(float(spoolman_g), 1)
        rec["updated"] = now_iso
        self._save()
        return rec, opened

    def mark_pushed(self, spool_id, now_iso) -> bool:
        """Record that the one push for this record went out. False when it already had (or there is no record)."""
        rec = self.get(spool_id)
        if rec is None or rec.get("pushed"):
            return False
        rec["pushed"] = now_iso
        self._save()
        return True

    def add_owed(self, spool_id, job_key, grams, now_iso, **seen):
        """Hold a print's grams against the spool's record (opening it, reason spoolman_zero).
        Returns (record, added: bool, opened: bool); added is False when this job's grams are already held."""
        rec, opened = self.note(spool_id, REASON_ZERO, now_iso, **seen)
        job = str(job_key or "")
        if job and any(o["job"] == job for o in rec["owed"]):
            return rec, False, opened
        rec["owed"].append({"job": job, "g": round(float(grams), 2), "at": now_iso})
        self._save()
        return rec, True, opened


def _number(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def _valid(rec) -> bool:
    """A record every later step can use without raising (#171 gate: a non-number would raise inside the writes)."""
    return (isinstance(rec, dict) and _number(rec.get("spool_id"))
            and isinstance(rec.get("owed"), list) and isinstance(rec.get("reasons"), list)
            and all(isinstance(o, dict) and "job" in o and _number(o.get("g")) for o in rec["owed"])
            and all(rec.get(f) is None or _number(rec.get(f)) for f in ("gauge_g", "spoolman_g")))
