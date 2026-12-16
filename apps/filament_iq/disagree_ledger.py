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
                   "spoolman_g": None, "reasons": [], "owed": [], "since": now_iso, "updated": now_iso,
                   "readings": [], "tracked": None}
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


    # ── 2b-3: evidence for the resolver ─────────────────────────────
    def add_reading(self, spool_id, now_iso, gauge_g, tray_uuid) -> None:
        """An idle gauge reading. Kept only 10+ min after the last kept one; a reading more than one step (1 % of a
        1 kg tray) off the run, or on another tray uuid, starts the run over (a new uuid also voids tracking)."""
        rec = self.get(spool_id)
        if rec is None or gauge_g is None:
            return
        if tray_uuid and rec.get("tray_uuid") and tray_uuid != rec["tray_uuid"]:
            rec["readings"], rec["tracked"] = [], None
        if tray_uuid:
            rec["tray_uuid"] = tray_uuid
        runs = rec.setdefault("readings", [])
        g = round(float(gauge_g), 1)
        if runs and abs(g - runs[-1][1]) > READING_STEP_G:
            runs.clear()
        if runs and _seconds(runs[-1][0], now_iso) < READING_MIN_APART_S:
            return
        runs.append([now_iso, g])
        del runs[:-READINGS_KEPT]
        rec["gauge_g"] = g
        self._save()

    def note_print(self, spool_id, now_iso, drop_g, slicer_g) -> bool:
        """A print on this spool finished: did its gauge drop track the slicer? Readings start over either way."""
        rec = self.get(spool_id)
        if rec is None or drop_g is None or not slicer_g:
            return False
        # The gauge must have moved: a frozen gauge (IN-1170) sits inside the 20 g floor on a small print and would
        # "track" it while proving nothing (the plan's rule: stability alone is never enough).
        ok = (float(drop_g) >= READING_STEP_G
              and abs(float(drop_g) - float(slicer_g)) <= max(TRACK_FRACTION * float(slicer_g), TRACK_FLOOR_G))
        rec["tracked"] = now_iso if ok else None
        rec["readings"] = []
        self._save()
        return ok

    def saw_spoolman(self, spool_id, spoolman_g, now_iso) -> None:
        """Spoolman's number after a write of ours (a /use), so R3 doesn't read our own charge as a weigh."""
        rec = self.get(spool_id)
        if rec is None or spoolman_g is None:
            return
        rec["spoolman_g"] = round(float(spoolman_g), 1)
        rec["updated"] = now_iso
        self._save()

    def close(self, spool_id):
        rec = self.records().pop(str(spool_id), None)
        if rec is not None:
            self._save()
        return rec


READING_MIN_APART_S = 600.0       # R1: idle readings at least 10 min apart ...
READING_SPAN_S = 1800.0           # ... spanning at least 30 min ...
READINGS_MIN = 3                  # ... at least 3 of them ...
READING_STEP_G = 10.0             # ... all within one gauge step (1 % of a 1 kg tray)
READINGS_KEPT = 12
TRACK_FRACTION = 0.15             # R1: the print's gauge drop within 15 % of its slicer grams ...
TRACK_FLOOR_G = 20.0              # ... or 20 g, whichever is larger (the gauge moves in 10 g steps)
BAND_FRACTION = 0.15              # R2: gauge back within 15 % of the tray of Spoolman (2a's disagreement band)
OUTSIDE_WRITE_G = 1.0             # R3: Spoolman moved more than this without a write of ours
R2_STABLE_FRACTION = 0.5          # R2: a charge above half of Spoolman's remaining also needs a stable run (Decide 2)


def evaluate(rec, now_iso, gauge_g, spoolman_g, tray_uuid, tray_weight=1000.0):
    """The rule that resolves this record now, or None. Pure: the caller applies it and closes the record.
    Returns {"rule", "set_remaining_g" (R1) or None, "charge_g" (R2) or 0.0, "dropped_owed_g", "why"}."""
    if rec is None or spoolman_g is None:
        return None
    owed = round(sum(float(o["g"]) for o in rec.get("owed", [])), 2)
    seen = rec.get("spoolman_g")
    if seen is not None and abs(float(spoolman_g) - float(seen)) > OUTSIDE_WRITE_G:
        return {"rule": "R3", "set_remaining_g": None, "charge_g": 0.0, "dropped_owed_g": owed,
                "why": f"Spoolman moved {seen} -> {spoolman_g} g without a write of ours (a weigh or an edit)"}
    if gauge_g is None:
        return None
    same_tray = not rec.get("tray_uuid") or not tray_uuid or tray_uuid == rec["tray_uuid"]
    runs = rec.get("readings") or []
    if same_tray and abs(float(gauge_g) - float(spoolman_g)) <= BAND_FRACTION * float(tray_weight):
        if float(spoolman_g) - owed <= 0:
            return None                                   # never resolve to 0: R1 or R3 must settle it
        # #173 gate (Decide 2): a charge above half of what Spoolman holds is destructive-size, so the in-band
        # reading needs the second signal: the same stable run of idle readings R1 uses.
        if owed > R2_STABLE_FRACTION * float(spoolman_g) and not _stable(runs, gauge_g):
            return None
        return {"rule": "R2", "set_remaining_g": None, "charge_g": owed, "dropped_owed_g": 0.0,
                "why": f"gauge {gauge_g} g is back within the band of Spoolman {spoolman_g} g"}
    # Never resolve to 0 (#173 round 3): a stored 0 g reading sits within one step of a gauge at 1 %, so every
    # reading in the run, not only the gauge now, must be above 0.
    if (same_tray and tray_uuid and float(gauge_g) > 0 and rec.get("tracked") and _stable(runs, gauge_g)
            and min(r[1] for r in runs) > 0):
        return {"rule": "R1", "set_remaining_g": round(float(runs[-1][1]), 1), "charge_g": 0.0,
                "dropped_owed_g": owed,
                "why": f"{len(runs)} idle readings over {_seconds(runs[0][0], runs[-1][0]) / 60:.0f} min agree at "
                       f"{runs[-1][1]} g and the gauge tracked a print ({rec['tracked']})"}
    return None


def waiting_on(rec) -> str:
    """What the record waits on, in words, for the dashboard chip (2b-4). R2 and R3 need no wait: they act when seen."""
    if rec.get("gauge_g") is None:
        return "no gauge on this spool: a weigh settles it"
    if not rec.get("tracked"):
        return "R1 waits for a print on this spool the gauge tracks; a weigh settles it now"
    runs = rec.get("readings") or []
    span_min = _seconds(runs[0][0], runs[-1][0]) / 60 if len(runs) > 1 else 0
    return (f"R1 has {min(len(runs), READINGS_MIN)} of {READINGS_MIN} idle readings over {span_min:.0f} of "
            f"{READING_SPAN_S / 60:.0f} min; a weigh settles it now")


def _stable(runs, gauge_g) -> bool:
    """At least 3 idle readings 10+ min apart, spanning 30+ min, within one gauge step, and the gauge still there."""
    return (len(runs) >= READINGS_MIN and _seconds(runs[0][0], runs[-1][0]) >= READING_SPAN_S
            and max(r[1] for r in runs) - min(r[1] for r in runs) <= READING_STEP_G
            and abs(float(gauge_g) - runs[-1][1]) <= READING_STEP_G)


def _seconds(a_iso, b_iso) -> float:
    import datetime
    return (datetime.datetime.fromisoformat(b_iso) - datetime.datetime.fromisoformat(a_iso)).total_seconds()


def _number(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def _valid(rec) -> bool:
    """A record every later step can use without raising (#171 gate: a non-number would raise inside the writes)."""
    return (isinstance(rec, dict) and _number(rec.get("spool_id"))
            and isinstance(rec.get("owed"), list) and isinstance(rec.get("reasons"), list)
            and all(isinstance(o, dict) and "job" in o and _number(o.get("g")) for o in rec["owed"])
            and all(rec.get(f) is None or _number(rec.get(f)) for f in ("gauge_g", "spoolman_g"))
            and isinstance(rec.get("readings", []), list)
            and all(isinstance(r, list) and len(r) == 2 and isinstance(r[0], str) and _number(r[1])
                    for r in rec.get("readings", [])))
