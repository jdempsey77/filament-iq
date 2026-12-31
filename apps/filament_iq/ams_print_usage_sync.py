"""AMS Print Usage Sync — writes filament consumption to Spoolman after each print.

Entity naming: sensor.{prefix}_{sensor_name} where prefix = _build_entity_prefix().
See base.py for the pattern (printer_model + printer_serial lowercased).

Two write paths only — no estimation:
  Path A (RFID delta):  consumption = start_g - end_g from fuel gauge snapshots.
  Path B (3MF match):   slicer-exact per-filament consumption matched to a bound slot.
Slots with neither RFID delta nor 3MF match are logged and skipped (USAGE_NO_EVIDENCE).

Tray tracking:  AppDaemon listens to tray active attribute for diagnostics/logging.

Slot-to-spool mapping: input_text.ams_slot_{slot}_spool_id (reconciler-owned, read-only).
Spoolman write:         PUT /api/v1/spool/{id}/use {"use_weight": grams}
Dedup:                  job_key set persisted to disk (capped at 50 entries).
"""

import datetime
import glob
import json
import os
import pathlib
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import OrderedDict

import hassapi as hass

from .base import FilamentIQBase, build_slot_mappings, TERMINAL_PRINT_STATES
from .disagree_ledger import DisagreeLedger, REASON_GAUGE, REASON_HELD, evaluate as disagree_evaluate, waiting_on

DISAGREE_TICK_S = 600

try:
    from .threemf_parser import (
        color_distance,
        ftps_connect,
        ftps_download_3mf,
        ftps_download_native,
        ftps_list_cache,
        ftps_list_cache_native,
        find_best_3mf,
        match_filaments_to_slots,
        normalize_color_hex,
        normalize_material,
        parse_3mf_filaments,
        parse_3mf_metadata,
        parse_3mf_plates,
        plate_index_from_name,
        select_plate,
        parse_lot_nr_color,
        parse_slice_info_file,
        slicer_weight_mismatch,
    )
    THREEMF_AVAILABLE = True
except ImportError:
    THREEMF_AVAILABLE = False

_DEFAULT_DATA_DIR = "/addon_configs/a0d7b954_appdaemon/data/filament_iq"
SEEN_JOBS_PATH = os.path.join(_DEFAULT_DATA_DIR, "seen_job_keys.json")

_APP_VERSION = "1.10.2"

# 3MF match methods that pair by elimination, not by colour: only trusted from a 3MF fetched for this
# print (BUG-04 stale guard; IN-1160 added leftover_tray_material).
_ELIMINATION_METHODS = frozenset({"single_filament_force", "leftover_tray_material", "runout_chain_force"})

# Two spools the AMS can chain (auto-switch on runout) are the same filament: when Spoolman does not say so by
# filament id, their colours must be this close (RGB distance).
RUNOUT_CHAIN_COLOR_MAX = 30.0


def stale_elimination_slots(matched_slots, threemf_mtime, print_start_time):
    """Slots whose 3MF match rests on elimination and whose 3MF predates the print by over 30 s.

    matched_slots: {slot: (used_g, method)}. A file that old may be another print's, and only a
    colour match can vouch for it.
    """
    if (threemf_mtime or 0) >= (print_start_time or 0) - 30:
        return []
    return [s for s, (_g, method) in matched_slots.items() if method in _ELIMINATION_METHODS]

MAX_SEEN_JOBS = 50
ACTIVE_PRINT_FILE = pathlib.Path(_DEFAULT_DATA_DIR) / "active_print.json"
PRINT_HISTORY_DIR = pathlib.Path(_DEFAULT_DATA_DIR) / "print_history"
CANCEL_WAIT_S = 20   # IN-1572: how long a failed print's push waits for a late stop event
PRINT_HISTORY_MAX = 50

# IN-1805 2c: the engine's markers on a slicer charge for an RFID slot (consumption_engine._rfid_slicer).
_RFID_SLICER_REASONS = frozenset({
    "RFID_SLICER", "RFID_DELTA_ZERO_SLICER_FALLBACK", "RFID_DELTA_IMPLAUSIBLE_SLICER_FALLBACK",
})

# Notification display labels
_METHOD_LABELS = {
    "rfid_delta":              "RFID sensor",
    "rfid_delta_depleted":     "RFID sensor (depleted)",
    "3mf":                     "Slicer data",
    "3mf_depleted":            "Slicer data (depleted)",
    "3mf_empty_at_finish":     "Slicer data (spool lifted at finish)",
    "3mf_depletion_suspect":   "Slicer data (depletion doubtful)",
    "3mf_emptied_idle":        "Slicer data (spool pulled while idle)",
    "depleted_nonrfid":        "Depleted",
    "no_evidence":             "—",
    "runout_split":            "Recorded — runout split",
    "runout_split_depleted":   "Recorded — runout split",
}

_CONFIDENCE_SYMBOLS = {
    "high":   " \u2713",
    "medium": " ~",
    "low":    " ?",
    "none":   "",
}

# Per-slot labels for `no_evidence` decisions in the print-finish notification.
# Keyed by the prefix of `SlotDecision.skip_reason` produced by
# `consumption_engine._decide_slot` (see `consumption_engine.py`). Some reasons
# are emitted as `PREFIX: detail` (SANITY_CAP, BELOW_MIN, DATA_LOSS); others
# are bare literals from `_no_evidence_reason` (NO_3MF_AND_TRAY_NOT_EMPTY,
# DEPLETED_BUT_NO_SPOOLMAN_REMAINING, UNKNOWN).
#
# Note: there is no "ambiguous" key here because the consumption engine never
# emits an ambiguous skip_reason — it always picks one decision branch. Truly
# ambiguous matches surface from the RFID reconciler (`ams_rfid_reconcile.py`)
# on a separate lifecycle and notify via their own push.
_SKIP_REASON_LABELS = {
    "SANITY_CAP":                        "Estimate exceeded sanity limit",
    "BELOW_MIN":                         "Below minimum threshold",
    "DATA_LOSS":                         "Sensor data unavailable",
    "SPOOLMAN_CONTRADICTS_EMPTY":        "Spoolman record contradicts depletion signal",
    "NO_3MF_AND_TRAY_NOT_EMPTY":         "No slicer data",
    "DEPLETED_BUT_NO_SPOOLMAN_REMAINING": "Depleted, no Spoolman record",
    "UNKNOWN":                           "Unknown reason",
}
_SKIP_REASON_DEFAULT = "No data"


def _label_skip_reason(skip_reason):
    """Return the human-readable label for a SlotDecision.skip_reason.

    Handles both `PREFIX: detail` and literal forms. Falls back to
    `_SKIP_REASON_DEFAULT` for any value not in `_SKIP_REASON_LABELS`.
    """
    if not skip_reason:
        return _SKIP_REASON_DEFAULT
    key = str(skip_reason).split(":", 1)[0].strip()
    return _SKIP_REASON_LABELS.get(key, _SKIP_REASON_DEFAULT)

# RFID weight reconciler constants
TRAY_WEIGHT_MIN_G = 50.0    # Bambu AMS Lite spools are 250g; 50g gives safe headroom
TRAY_WEIGHT_MAX_G = 2000.0  # Largest Bambu spool is 1000g; 2000g catches factory/clone errors
RECONCILE_MIN_DELTA_G = 5.0 # remain% is integer 0-100; on 1000g spool, resolution = 10g
# IN-1805 2a: a gauge-vs-Spoolman gap over this share of the tray weight (150 g on 1 kg) is a disagreement
RFID_DISAGREE_FRACTION = 0.15
FULL_GAUGE_USED_MIN_G = 2.0  # IN-1170 B: a gauge at 100% while Spoolman shows more used than this is stuck

# tag_uid values that indicate non-RFID (no chip or empty)
EMPTY_TRAY_COLOR = "00000000"   # IN-1497: the colour ha-bambulab reports for a tray with no filament (RGBA, alpha 0)
EMPTY_TRAY_TYPE = "empty"       # IN-2072: the type a tray with no filament reports (S1/S3/S14/S21/S22), never blank
_INVALID_TAG_UIDS = frozenset({"", "0000000000000000", "unknown", "unavailable"})


def _days_since(iso, now) -> float:
    try:
        return (now - datetime.datetime.fromisoformat(str(iso))).total_seconds() / 86400.0
    except (TypeError, ValueError):
        return 0.0


def _tag_uuid(raw) -> str:
    """A tray's tray_uuid as a spool identity, or "" when the tray has no readable tag (IN-1496). The AMS reports an
    untagged or run-out tray as all zeros; that is no tag, not a different spool, so it must never compare unequal
    to the start uuid and read as a swap."""
    val = str(raw or "").strip()
    if not val or set(val) == {"0"} or val.lower() in ("unknown", "unavailable", "none"):
        return ""
    return val

# 3MF methods where finishing_share is authoritative even for RFID slots.
# On rehydrated prints the RFID delta is stale (start_g rebuilt from fuel
# gauge mid-print ≈ end_g), so the runout split result must take precedence.
_RUNOUT_SPLIT_METHODS = frozenset({"runout_split", "runout_split_depleted"})


WEIGHT_STALE_MARGIN_S = 60


def _parse_ha_ts(value):
    """HA ISO timestamp (or epoch number) -> epoch seconds, or None if unreadable."""
    if value in (None, "", "unknown", "unavailable"):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    try:
        text = str(value).strip().replace("Z", "+00:00")
        dt = datetime.datetime.fromisoformat(text)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=datetime.timezone.utc)
        return dt.timestamp()
    except (ValueError, TypeError):
        return None


def weight_is_stale(changed_ts, task_seen_ts):
    """True only when print_weight last changed > 60 s before this job's task was first seen.

    Unknown on either side = not stale (today's behaviour).
    """
    if changed_ts is None or task_seen_ts is None:
        return False
    return changed_ts < task_seen_ts - WEIGHT_STALE_MARGIN_S


class AmsPrintUsageSync(FilamentIQBase):
    def initialize(self):
        # Validate required config first
        self._validate_config(
            required_keys=["spoolman_url", "printer_serial"],
            typed_keys={
                "max_consumption_g": (float, 1000.0),
                "min_consumption_g": (float, 2.0),
                "min_tray_active_seconds": (float, 10.0),
                "nousage_alert_min_seconds": (float, 300.0),
                "printer_ftps_port": (int, 990),
                "dry_run": (bool, False),
                "data_dir": (str, ""),
            },
            range_keys={
                "max_consumption_g": (1.0, None),
                "min_consumption_g": (0.0, None),
                "min_tray_active_seconds": (0.0, None),
                "nousage_alert_min_seconds": (0.0, None),
                "printer_ftps_port": (1, 65535),
            },
        )
        self._check_spoolman_connectivity()

        self.enabled = bool(self.args.get("enabled", True))
        self.spoolman_base_url = str(
            self.args.get("spoolman_url", self.args.get("spoolman_base_url", ""))
        ).rstrip("/")
        self._dry_run_cfg = bool(self.args.get("dry_run", False))
        self.min_consumption_g = float(self.args.get("min_consumption_g", 2))
        self.max_consumption_g = float(self.args.get("max_consumption_g", 1000))
        self.auto_empty_spools = bool(self.args.get("auto_empty_spools", False))
        self.auto_archive_depleted_spools = bool(
            self.args.get("auto_archive_depleted_spools", False)
        )
        self.min_tray_active_seconds = float(self.args.get("min_tray_active_seconds", 10))
        # A failed/cancelled print raises "Consumption Not Recorded" for a slot
        # only when the slot fed for at least this long. Finished prints always
        # alert. Paused time counts as slot time.
        self.nousage_alert_min_seconds = float(
            self.args.get("nousage_alert_min_seconds", 300)
        )
        self.notify_service = str(self.args.get("notify_service", "") or "")   # unset: no push (IN-2056)
        _data_dir = str(self.args.get("data_dir", "")).strip().rstrip("/") or _DEFAULT_DATA_DIR
        self._seen_jobs_path = os.path.join(_data_dir, "seen_job_keys.json")
        self._active_print_file = pathlib.Path(_data_dir) / "active_print.json"
        self._print_history_dir = pathlib.Path(_data_dir) / "print_history"
        self._gauge_stuck_path = pathlib.Path(_data_dir) / "gauge_stuck.json"   # IN-1170
        self._gauge_owed_path = pathlib.Path(_data_dir) / "gauge_owed.json"     # IN-1493
        self._disagree_path = pathlib.Path(_data_dir) / "disagree.json"         # IN-1805 2b-1
        self._seen_job_keys = self._load_seen_job_keys()
        self._ensure_data_dir()

        # Slot mappings from config (printer_model, printer_serial, ams_units)
        prefix = self._build_entity_prefix()
        ams_units = self.args.get("ams_units")
        (
            self._tray_entity_by_slot,
            self._slot_by_tray_entity,
            self._ams_tray_to_slot,
            _,
        ) = build_slot_mappings(prefix, ams_units)

        self._active_tray_entity = f"sensor.{prefix}_active_tray"
        self._print_status_entity = f"sensor.{prefix}_print_status"
        self._task_name_entity = f"sensor.{prefix}_task_name"
        self._printer_start_time_entity = f"sensor.{prefix}_start_time"
        self._print_weight_entity = f"sensor.{prefix}_print_weight"
        self._print_progress_entity = f"sensor.{prefix}_print_progress"
        self._trays_used_entity = str(
            self.args.get(
                "trays_used_entity",
                "input_text.filament_iq_trays_used_this_print",
            )
        ).strip()

        # Tray activity tracking (replaces HA automation p1s_record_trays_used_during_print)
        self._trays_used = set()
        self._spool_id_snapshot = {}
        self._tray_active_times = {}
        self._current_active_slot = None
        self._print_active = False
        self._rehydrated = False

        # Phase 1: Print start lifecycle (absorbs automations A, B, C)
        self._lifecycle_phase1 = bool(self.args.get("lifecycle_phase1_enabled", False))
        self._job_key = ""
        # Task name the open job was started under. Used to tell a reconnect
        # of the same print from a different print starting over an open job.
        self._job_task_name = ""
        self._task_seen_ts = None
        self._print_start_time = None
        self._start_snapshot = {}  # {slot_int: grams_float}
        self._start_tray_uuid = {}  # {slot_int: str} tray_uuid at print start
        self._gauge_stuck = None  # IN-1170: {spool_id str: gauge remain% when marked}; loaded on first use
        # IN-1493: {spool_id str: {"gauge_g": gauge grams when charged, "g": grams charged}}; loaded on first use
        self._gauge_owed = None
        self._start_rfid_slots = set()  # slots with an RFID tag at print start (IN-1161 swap rule)
        self._fuel_gauge_pattern = str(
            self.args.get(
                "fuel_gauge_pattern",
                "sensor.p1s_tray_{slot}_fuel_gauge_remaining",
            )
        ).strip()
        self._ams_remaining_pattern = str(
            self.args.get(
                "ams_remaining_pattern",
                "sensor.ams_slot_{slot}_remaining_g",
            )
        ).strip()
        self._print_active_entity = str(
            self.args.get(
                "print_active_entity",
                "input_boolean.filament_iq_print_active",
            )
        ).strip()
        self._job_key_entity = str(
            self.args.get(
                "job_key_entity",
                "input_text.filament_iq_active_job_key",
            )
        ).strip()
        self._start_json_entity = str(
            self.args.get(
                "start_json_entity",
                "input_text.filament_iq_start_json",
            )
        ).strip()

        # Phase 2: Print finish lifecycle (absorbs automation D)
        self._lifecycle_phase2 = bool(self.args.get("lifecycle_phase2_enabled", False))
        self._last_processed_job_key = ""
        self._end_snapshot = {}  # {slot_int: grams_float}
        # (finish_wait state removed — 3MF fetch completes before finish)

        # Phase 3: Debug logging, swap detection, rehydrate (absorbs automations E, F, G)
        self._lifecycle_phase3 = bool(self.args.get("lifecycle_phase3_enabled", False))
        self._startup_suppress_until = (
            datetime.datetime.utcnow() + datetime.timedelta(seconds=90)
            if self.args.get("lifecycle_phase3_enabled", False) else None
        )
        self._needs_reconcile_entity = str(
            self.args.get(
                "needs_reconcile_entity",
                "input_boolean.filament_iq_needs_reconcile",
            )
        ).strip()

        # RFID weight reconciler
        self._weight_reconcile_enabled = bool(
            self.args.get("weight_reconcile_enabled", True)
        )

        # 3MF parsing config
        self.printer_ip = str(self.args.get("printer_ip", ""))
        self.printer_ftps_port = int(self.args.get("printer_ftps_port", 990))
        self.threemf_enabled = (
            bool(self.args.get("threemf_enabled", True)) and THREEMF_AVAILABLE
        )
        self.threemf_fetch_method = str(
            self.args.get("threemf_fetch_method", "native")
        ).strip().lower()
        self.spoolman_sensor_prefix = str(
            self.args.get("spoolman_sensor_prefix", "sensor.spoolman_spool_")
        ).strip()
        # ha-bambulab cache path for slice_info.config (primary 3MF source)
        self._bambulab_cache_path = str(
            self.args.get("bambulab_cache_path", "")
        ).strip().rstrip("/")
        prefix = self._build_entity_prefix()
        self._gcode_file_entity = str(
            self.args.get(
                "gcode_file_entity",
                f"sensor.{prefix}_gcode_file_downloaded",
            )
        ).strip()
        self._threemf_data = None
        self._threemf_source_mtime = 0.0
        self._threemf_filename = None
        self._threemf_from_disk_restore = False

        if self.threemf_enabled:
            self.log(
                f"3MF parsing enabled  3MF_FETCH_METHOD={self.threemf_fetch_method}",
                level="INFO",
            )
        elif not THREEMF_AVAILABLE:
            self.log(
                "3MF parsing disabled — threemf_parser module not found",
                level="WARNING",
            )

        if not self.enabled:
            self.log("AmsPrintUsageSync disabled via config", level="WARNING")
            return

        # P1S_PRINT_USAGE_READY event listener removed — lifecycle runs through
        # _on_print_status_change → _on_print_finish → _do_finish directly

        self.listen_state(
            self._on_active_tray_change,
            self._active_tray_entity,
        )

        self.listen_state(
            self._on_print_status_change,
            self._print_status_entity,
        )

        self.listen_state(
            self._on_task_name_change,
            self._task_name_entity,
        )

        # IN-1572: HA's print status reads "failed" for a user stop too; ha-bambulab tells them apart on the bus.
        self.listen_event(self._on_bambu_lab_event, "bambu_lab_event")
        self._send_held_push_after_restart()   # IN-1573: a push held when AppDaemon stopped
        # IN-1805 2b-3: open Disagree records resolve by rule; idle gauge readings every 10 min feed R1.
        self.run_every(self._disagree_tick, self.datetime() + datetime.timedelta(seconds=DISAGREE_TICK_S),
                       DISAGREE_TICK_S)
        self._publish_disagree()          # 2b-4: the chip has its sensor again after a restart

        # Phase 3: swap detection listeners + rehydration
        if self._lifecycle_phase3:
            for slot in sorted(self._tray_entity_by_slot.keys()):
                self.listen_state(
                    self._on_spool_id_change,
                    f"input_text.ams_slot_{slot}_spool_id",
                )
            self.listen_event(self._on_ha_start, "homeassistant_started")
            self._rehydrate_print_state()

        self.log(
            f"AmsPrintUsageSync initialized  dry_run={self.dry_run}  "
            f"min_consumption_g={self.min_consumption_g}  "
            f"spoolman={self.spoolman_base_url}",
            level="INFO",
        )

    def _get_max_slot(self):
        """Max slot number for validation (1..slot_count)."""
        return max(self._tray_entity_by_slot.keys()) if self._tray_entity_by_slot else 6

    # ── collect phase ────────────────────────────────────────────────

    def _spool_filament(self, spool_id: int, spools_cache: dict) -> dict:
        """The Spoolman filament record of a spool ({} when Spoolman does not answer)."""
        spool = (spools_cache or {}).get(spool_id)
        if not spool or not isinstance(spool.get("filament"), dict):
            spool = self._spoolman_get(f"/api/v1/spool/{spool_id}")
        fil = (spool or {}).get("filament")
        return fil if isinstance(fil, dict) else {}

    def _match_runout_chain(self, spools_cache: dict) -> dict:
        """IN-1405. {finishing_slot: (used_g, "runout_chain_force")} or {}."""
        return self._runout_chain_decision(spools_cache)[0]

    def _runout_chain_decision(self, spools_cache: dict):
        """IN-1405. (matched, exact_depleted) for this finish only; nothing is kept on the instance.

        matched is {finishing_slot: (used_g, "runout_chain_force")} or {}. exact_depleted holds the slots whose
        depletion was proved by segment order (IN-1725), to be charged their exact remaining.

        The slicer file names one filament and its colour matched no tray (sliced as one colour, printed with
        another), yet the print used exactly two bound trays: one reads Empty now (it ran out) and the other
        finished the print. The AMS only chains spools of the same filament, so the slicer weight belongs to
        that pair; _detect_runout_split then divides it. Fail closed on anything else: a stale 3MF, any tray
        count but two, no or two Empty trays, a tray that was never active, a spool Spoolman does not know,
        a material that differs from the slicer's, or two spools that are not the same filament.
        """
        active = [f for f in self._threemf_data if (f.get("used_g") or 0) > 0]
        if len(active) != 1 or len(self._trays_used) != 2:
            return {}, frozenset()
        fil = active[0]

        def skip(reason):
            self.log(f"RUNOUT_CHAIN_SKIP reason={reason} trays={sorted(self._trays_used)}", level="INFO")
            return {}, frozenset()

        exact_depleted = frozenset()
        empty, loaded = [], []
        for slot in sorted(self._trays_used):
            entity = self._tray_entity_by_slot.get(slot)
            state = str(self.get_state(entity) or "").strip() if entity else ""
            (empty if state == "Empty" else loaded).append(slot)
        if len(empty) == 2:
            # IN-1725: both read Empty at the finish, so tray state cannot tell them apart. The order the
            # trays were active in can.
            order = self._runout_order_by_segments(*empty)
            if order is None:
                return skip("both_empty_order_unclear")
            depleted_slot, finishing_slot = order
            exact_depleted = frozenset({depleted_slot})
        elif len(empty) == 1 and len(loaded) == 1:
            depleted_slot, finishing_slot = empty[0], loaded[0]
        else:
            return skip("need_one_empty_one_loaded")

        times = self._summarize_tray_times()
        if times.get(depleted_slot, 0.0) <= 0 or times.get(finishing_slot, 0.0) <= 0:
            return skip("a_tray_was_never_active")

        if (self._threemf_source_mtime or 0) < (self._print_start_time or 0) - 30:
            return skip("stale_3mf")

        want = normalize_material(fil.get("material") or "")
        records = []
        for slot in (depleted_slot, finishing_slot):
            spool_id = self._read_spool_id(slot)
            if spool_id <= 0:
                spool_id = self._spool_id_snapshot.get(slot, 0)
            rec = self._spool_filament(spool_id, spools_cache) if spool_id > 0 else {}
            if not rec:
                return skip(f"no_spoolman_filament_slot_{slot}")
            if not want or normalize_material(str(rec.get("material") or "")) != want:
                return skip(f"material_differs_slot_{slot}")
            records.append((spool_id, rec))
        (_, a), (finishing_spool_id, b) = records
        same = a.get("id") is not None and a.get("id") == b.get("id")
        if not same:
            ca = normalize_color_hex(str(a.get("color_hex") or ""))
            cb = normalize_color_hex(str(b.get("color_hex") or ""))
            same = bool(ca and cb) and color_distance(ca, cb) <= RUNOUT_CHAIN_COLOR_MAX
        if not same:
            return skip("spools_are_not_the_same_filament")

        used_g = float(fil["used_g"])
        self.log(
            f"3MF_MATCH slot={finishing_slot} spool_id={finishing_spool_id} used_g={used_g:.2f} "
            f"method=runout_chain_force depleted_slot={depleted_slot}",
            level="INFO",
        )
        return {finishing_slot: (used_g, "runout_chain_force")}, exact_depleted

    def _runout_order_by_segments(self, slot_a: int, slot_b: int):
        """IN-1725. (depleted_slot, finishing_slot) from when the two trays were active, or None if unclear.

        The depleted tray's last segment closed before the finishing tray's last segment opened, while the
        print went on. Overlapping segments, a missing segment, or both still open give None (fail closed).
        """
        last = {}
        for slot in (slot_a, slot_b):
            segs = self._tray_active_times.get(slot) or []
            if not segs or not segs[-1].get("start"):
                return None
            end = segs[-1].get("end")
            if end is not None and end <= segs[-1]["start"]:
                return None  # a zero-length or inverted segment proves nothing
            last[slot] = segs[-1]
        for first, second in ((slot_a, slot_b), (slot_b, slot_a)):
            end = last[first].get("end")
            if end is not None and end <= last[second]["start"]:
                return first, second
        return None

    def _spool_remaining_g(self, spool_id: int, spools_cache: dict) -> float:
        """Spoolman's remaining grams for a spool: from this finish's cache, else one read (0.0 if unreadable)."""
        cached = spools_cache.get(spool_id)
        if cached:
            return float(cached.get("remaining_weight") or 0)
        fetched = self._spoolman_get(f"/api/v1/spool/{spool_id}")
        return float(fetched.get("remaining_weight") or 0) if fetched else 0.0

    def _detect_runout_split(
        self,
        threemf_matched_slots: dict,
        spools_cache: dict,
        exact_depleted=frozenset(),
    ) -> dict:
        """Detect single-color multi-spool runout and redistribute 3MF consumption.

        When one spool depletes mid-print and Bambu auto-swaps to a second slot,
        the 3MF has one filament entry matched to the finishing slot only.
        This method detects that condition and injects a split entry for the
        depleted slot using remaining-based distribution.

        Returns updated threemf_matched_slots dict (may be unchanged).
        """
        self._runout_proved_slots = set()   # IN-1888: set below only when this print's run-out order is proved
        if len(self._trays_used) <= 1:
            return threemf_matched_slots
        if len(threemf_matched_slots) != 1:
            return threemf_matched_slots

        finishing_slot = next(iter(threemf_matched_slots))
        total_3mf_g, method = threemf_matched_slots[finishing_slot]

        depleted_slots = []
        for slot in self._trays_used:
            if slot == finishing_slot:
                continue
            entity = self._tray_entity_by_slot.get(slot)
            tray_state = str(self.get_state(entity) or "").strip() if entity else ""
            if tray_state != "Empty":
                continue
            spool_id = self._read_spool_id(slot)
            if spool_id <= 0:
                spool_id = self._spool_id_snapshot.get(slot, 0)
            if spool_id <= 0:
                continue
            depleted_slots.append((slot, spool_id))

        if not depleted_slots:
            return threemf_matched_slots

        if len(depleted_slots) != 1:
            self.log(
                f"RUNOUT_SPLIT_SKIP reason=multiple_depleted_slots "
                f"depleted={[s for s, _ in depleted_slots]}",
                level="WARNING",
            )
            return threemf_matched_slots

        depleted_slot, depleted_spool_id = depleted_slots[0]

        # Time-weighted split when active_times available for depleted slot.
        # Falls back to remaining-based when depleted slot has no post-restart timing
        # (common when spool depleted before AppDaemon restart).
        tray_times = self._summarize_tray_times()
        depleted_seconds = tray_times.get(depleted_slot, 0.0)
        finishing_seconds = tray_times.get(finishing_slot, 0.0)
        total_seconds = depleted_seconds + finishing_seconds

        # IN-1888: a run-out the segment order proves (the depleted tray's last segment closed before the
        # finishing tray's opened) emptied that spool. Its time share of the slicer grams is what it fed, but it
        # is charged at least everything Spoolman holds for it, so it ends at 0 (live 12-19: a 117 g share of a
        # spool Spoolman held at 132 g left 15 g on a spool that had run out). The finishing spool is charged its
        # own time share. IN-1725's exact order (both trays Empty) keeps its remaining-based split below.
        timed = depleted_seconds > 0 and finishing_seconds > 0 and depleted_slot not in exact_depleted
        proved = timed and (
            self._runout_order_by_segments(depleted_slot, finishing_slot) == (depleted_slot, finishing_slot))
        if proved:
            spoolman_remaining = self._spool_remaining_g(depleted_spool_id, spools_cache)
            time_share = round((depleted_seconds / total_seconds) * total_3mf_g, 2)
            depleted_share = round(max(time_share, spoolman_remaining), 2)
            finishing_share = round(total_3mf_g - time_share, 2)
            split_method = "runout_proved"
            self._runout_proved_slots = {depleted_slot, finishing_slot}
        elif timed:
            depleted_share = round((depleted_seconds / total_seconds) * total_3mf_g, 2)
            finishing_share = round(total_3mf_g - depleted_share, 2)
            split_method = "time_weighted"
            spoolman_remaining = depleted_share  # make max() in engine a no-op
        else:
            # Fallback: remaining-based
            spoolman_remaining = self._spool_remaining_g(depleted_spool_id, spools_cache)
            depleted_share = min(spoolman_remaining, total_3mf_g)
            finishing_share = total_3mf_g - depleted_share
            split_method = "remaining_based"

        self.log(
            f"RUNOUT_SPLIT_DETECTED "
            f"finishing_slot={finishing_slot} depleted_slot={depleted_slot} "
            f"total_3mf_g={total_3mf_g:.2f} "
            f"split_method={split_method} "
            f"depleted_seconds={depleted_seconds:.1f} "
            f"finishing_seconds={finishing_seconds:.1f} "
            f"spoolman_remaining={spoolman_remaining:.2f} "
            f"depleted_share={depleted_share:.2f} "
            f"finishing_share={finishing_share:.2f}",
            level="INFO",
        )

        updated = dict(threemf_matched_slots)
        updated[finishing_slot] = (finishing_share, "runout_split")
        updated[depleted_slot] = (depleted_share, "runout_split_depleted")
        return updated

    def _collect_print_inputs(
        self,
        trays_used: set,
        start_snapshot: dict,
        end_snapshot: dict,
        threemf_matched_slots: dict,
        spools_cache: dict,
        status: str = "",
    ) -> list:
        """
        Build SlotInput for every bound slot in trays_used.
        All HA/Spoolman I/O happens here. Returns list[SlotInput].
        3MF data is suppressed for RFID slots — hardware delta always wins.
        Spoolman remaining is only fetched for non-RFID depleted slots.
        """
        from .consumption_engine import SlotInput
        inputs = []
        self._gauge_owed_pending = {}      # IN-1539: {slot: owed plan}, committed only after that slot's write
        self._finish_tracking = {}         # IN-1805 2b-3: {spool_id: (slot, gauge drop g, slicer g)}

        filament_by_slot = self._filament_ids_by_slot(trays_used, spools_cache)
        for slot in sorted(trays_used):
            spool_id = self._read_spool_id(slot)
            if spool_id <= 0 and self._spool_id_snapshot.get(slot, 0) > 0:
                spool_id = self._spool_id_snapshot[slot]
                self.log(
                    f"SPOOL_ID_FROM_SNAPSHOT slot={slot} spool_id={spool_id} "
                    f"— live helper cleared (depleted slot)",
                    level="INFO",
                )
            if spool_id <= 0:
                tray_seconds = self._summarize_tray_times().get(slot, 0)
                if tray_seconds > 60:
                    self.log(
                        f"USAGE_SKIP slot={slot} reason=UNBOUND "
                        f"tray_seconds={tray_seconds:.0f} "
                        f"DATA_LOSS — significant activity unrecorded",
                        level="WARNING",
                    )
                else:
                    self.log(
                        f"USAGE_SKIP slot={slot} reason=UNBOUND",
                        level="INFO",
                    )
                continue

            is_rfid = self._is_rfid_slot(slot)
            entity = self._tray_entity_by_slot.get(slot)
            tray_state = str(self.get_state(entity) or "").strip() if entity else ""
            tray_empty = tray_state == "Empty"
            empty_age_s = self._tray_empty_age_s(entity) if tray_empty else None
            emptied_while_feeding = self._emptied_while_feeding(slot, empty_age_s) if tray_empty else None
            tray_active_seconds = self._summarize_tray_times().get(slot, 0.0)

            # RFID fuel gauge readings
            start_raw = float(
                start_snapshot.get(str(slot), start_snapshot.get(slot, -1))
            )
            start_g = start_raw if start_raw >= 0 else None
            end_raw = float(
                end_snapshot.get(str(slot), end_snapshot.get(slot, -1))
            )
            end_g = end_raw if end_raw >= 0 else None

            # 3MF data is always passed through, including for RFID slots. IN-1805 2c: where the 3MF covers an
            # RFID tray the engine charges the slicer grams; the gauge delta counts only for a tray it doesn't.
            threemf_used_g = None
            threemf_method = None
            if slot in threemf_matched_slots:
                threemf_used_g, threemf_method = threemf_matched_slots[slot]

            # Spoolman remaining — only for non-RFID depleted cases.
            # For runout_split_depleted slots, use threemf_used_g directly
            # as spoolman_remaining so the engine's max() is a no-op.
            spoolman_remaining = None
            if threemf_method in _RUNOUT_SPLIT_METHODS:
                # IN-1725: the finishing spool may read Empty at the finish too; its share is what it used, not
                # its whole remaining (IN-1575: Empty alone is not depletion).
                spoolman_remaining = threemf_used_g
            elif not is_rfid and tray_empty:
                cached = spools_cache.get(spool_id)
                if cached:
                    spoolman_remaining = float(cached.get("remaining_weight") or 0)
                else:
                    fetched = self._spoolman_get(f"/api/v1/spool/{spool_id}")
                    if fetched:
                        spoolman_remaining = float(
                            fetched.get("remaining_weight") or 0
                        )

            # For runout split on RFID slots, route through non-RFID engine
            # path so threemf_used_g (finishing_share) is used instead of the
            # stale RFID delta from a rehydrated start snapshot.
            effective_rfid = is_rfid and threemf_method not in _RUNOUT_SPLIT_METHODS
            if effective_rfid and start_g is not None and end_g is not None and threemf_used_g:
                # IN-1805 2b-3: applied after the writes, so a record this print opens counts it too.
                self._finish_tracking[spool_id] = (slot, start_g - end_g, threemf_used_g)
            if effective_rfid and start_g is not None:
                # IN-1493: grams already charged while the gauge stood at start_g are inside this delta.
                # IN-1539: the mark changes only once this slot's Spoolman write succeeds (_commit_gauge_owed_writes).
                plan = self._plan_gauge_owed(slot, spool_id, start_g, 0.0 if tray_empty else end_g)
                if plan is not None:
                    self._gauge_owed_pending[slot] = plan
                    start_g -= plan[1]

            threemf_shared = False
            if effective_rfid and threemf_used_g is not None and len(trays_used) > 1:
                mine = filament_by_slot.get(slot)
                threemf_shared = mine is None or any(
                    other != slot and fid in (None, mine) for other, fid in filament_by_slot.items()
                )
                if threemf_shared:
                    self.log(
                        f"RFID_SLICER_SHARED slot={slot} spool_id={spool_id} filament_id={mine} "
                        "— another tray in this print holds the same filament (or it can't be told), so the 3MF "
                        "figure isn't this tray's alone; the gauge delta stands",
                        level="INFO",
                    )

            inputs.append(SlotInput(
                slot=slot,
                spool_id=spool_id,
                is_rfid=effective_rfid,
                tray_empty=tray_empty,
                tray_active_seconds=tray_active_seconds,
                start_g=start_g,
                end_g=end_g,
                threemf_used_g=threemf_used_g,
                threemf_method=threemf_method,
                spoolman_remaining=spoolman_remaining,
                empty_age_s=empty_age_s,
                normal_finish=str(status or "").strip().lower() == "finish",
                emptied_while_feeding=emptied_while_feeding,
                threemf_shared=threemf_shared,
            ))

        return inputs

    def _filament_ids_by_slot(self, trays_used, spools_cache) -> dict:
        """IN-1805 2c: {slot: Spoolman filament id of its spool, or None when it can't be read}, for the trays this
        print used. None counts as shared, so an unreadable spool never lets a slicer figure be charged twice."""
        out = {}
        for slot in trays_used:
            spool_id = self._read_spool_id(slot)
            if spool_id <= 0:
                spool_id = self._spool_id_snapshot.get(slot, 0)
            spool = (spools_cache or {}).get(spool_id) if spool_id > 0 else None
            fid = ((spool or {}).get("filament") or {}).get("id")
            out[slot] = fid
        return out

    def _now_utc(self) -> datetime.datetime:
        return datetime.datetime.now(datetime.timezone.utc)

    # IN-1805 2b-2: on a real runout the AMS can switch to the backup slot a little before the empty tray reports.
    EMPTIED_WHILE_FEEDING_GRACE_S = 300.0

    def _emptied_while_feeding(self, slot, empty_age_s):
        """True when the slot was feeding (an active segment, plus the switch grace) at the moment its tray went
        Empty; False when it was not; None when that can't be known (no segments, no empty time)."""
        segments = (getattr(self, "_tray_active_times", None) or {}).get(slot) or []
        if empty_age_s is None or not segments:
            return None
        now = self._now_utc().replace(tzinfo=None)
        emptied_at = now - datetime.timedelta(seconds=float(empty_age_s))
        grace = datetime.timedelta(seconds=self.EMPTIED_WHILE_FEEDING_GRACE_S)
        try:
            for seg in segments:
                start, end = seg.get("start"), seg.get("end") or now
                if start is not None and start <= emptied_at <= end + grace:
                    return True
        except TypeError:
            return None
        self.log(f"TRAY_EMPTIED_WHILE_IDLE slot={slot} empty_age_s={float(empty_age_s):.0f} — not a runout: "
                 f"another slot was feeding when this tray went Empty", level="INFO")
        return False

    def _tray_empty_age_s(self, entity):
        """Seconds since the tray entity last changed (to Empty); None if unknown."""
        if not entity:
            return None
        try:
            raw = self.get_state(entity, attribute="last_changed")
            if not raw:
                return None
            changed = datetime.datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
            if changed.tzinfo is None:
                changed = changed.replace(tzinfo=datetime.timezone.utc)
            age = (self._now_utc() - changed).total_seconds()
        except (TypeError, ValueError):
            return None
        return age if age >= 0 else None

    # ── execute phase ────────────────────────────────────────────────

    def _execute_writes(self, decisions: list, job_key: str) -> tuple:
        """
        Execute Spoolman /use writes for all non-no_evidence decisions.
        Fills decision.post_write_remaining and decision.depleted in place.
        Returns (decisions, patched_count, failed_count).
        """
        patched = 0
        failed = 0

        for decision in decisions:
            if decision.method == "no_evidence":
                continue

            if self.dry_run:
                self.log(
                    f"WOULD_PATCH slot={decision.slot} spool_id={decision.spool_id} "
                    f"use_weight={decision.consumption_g:.1f} "
                    f"method={decision.method} job_key={job_key}",
                    level="INFO",
                )
                patched += 1
                continue

            # FIX A1: Pre-write depletion guard.
            # Fetch current remaining_weight before writing; skip if already <= 0.
            # Fail open: if the fetch fails, proceed with the write.
            _pre_spool = None
            try:
                _pre_spool = self._spoolman_get(f"/api/v1/spool/{decision.spool_id}")
                if _pre_spool is None:
                    raise ValueError("fetch_returned_none")
            except Exception as _e:
                self.log(
                    f"USAGE_DEPLETED_CHECK_FAILED slot={decision.slot} "
                    f"spool_id={decision.spool_id} error={_e}",
                    level="WARNING",
                )
            else:
                _pre_remaining = float(_pre_spool.get("remaining_weight", 0))
                if _pre_remaining <= 0:
                    self.log(
                        f"USAGE_DEPLETED_SKIP slot={decision.slot} "
                        f"spool_id={decision.spool_id} remaining={_pre_remaining} "
                        f"method={decision.method} "
                        f"would_have_consumed={decision.consumption_g}",
                        level="WARNING",
                    )
                    # IN-1805 3A: a print on a spool Spoolman already shows at 0 is owed, not dropped.
                    self._disagree_outside_check(decision.spool_id, _pre_remaining)
                    self._hold_owed(decision, job_key, _pre_remaining)
                    continue
                self._disagree_outside_check(decision.spool_id, _pre_remaining)

            result = self._spoolman_use(decision.spool_id, decision.consumption_g)
            if result:
                decision.post_write_remaining = float(
                    result.get("remaining_weight", 0)
                )
                # IN-1805 2b-3: our own charge, so R3 never reads it as a weigh.
                self._disagree_ledger().saw_spoolman(decision.spool_id, decision.post_write_remaining,
                                                     self._now_utc().isoformat())
                decision.depleted = decision.post_write_remaining <= 0
                # IN-1575: an RFID tray that still reads filament is not empty, whatever Spoolman says. Keep the
                # spool bound and located. IN-1805: nothing resets Spoolman to the gauge any more (2a); the hold
                # opens a Disagree record, and its later prints are held as owed until the record resolves.
                if decision.depleted and self._is_rfid_slot(decision.slot):
                    _gauge_now = self._read_fuel_gauge(decision.slot)
                    _tray_entity = self._tray_entity_by_slot.get(decision.slot)
                    _tray_state = str(self.get_state(_tray_entity) or "").strip().lower() if _tray_entity else ""
                    # Gate follow-up on #159: a tray whose own state says Empty is empty, whatever its tag and
                    # gauge entities kept.
                    if _gauge_now > 0 and _tray_state not in ("", "empty", "unknown", "unavailable"):
                        decision.depleted = False
                        self.log(
                            f"USAGE_DEPLETION_HELD slot={decision.slot} spool_id={decision.spool_id} "
                            f"spoolman_remaining={decision.post_write_remaining:.1f} tray_gauge_g={_gauge_now:.1f} "
                            f"— tray still reads filament; not marking the spool Empty",
                            level="WARNING",
                        )
                        # IN-1805 2b-1: the 0 and the gauge disagree; the record keeps it open until a rule settles it.
                        self._note_disagree(decision.spool_id, REASON_HELD, slot=decision.slot,
                                            gauge_g=_gauge_now, spoolman_g=decision.post_write_remaining)
                self.log(
                    f"USAGE_PATCHED slot={decision.slot} "
                    f"spool_id={decision.spool_id} "
                    f"consumption_g={decision.consumption_g:.2f} "
                    f"method={decision.method} "
                    f"remaining={decision.post_write_remaining:.1f} "
                    f"job_key={job_key}",
                    level="INFO",
                )
                patched += 1

                if (
                    decision.method == "depleted_nonrfid"
                    and not decision.depleted
                ):
                    try:
                        self._spoolman_patch(
                            decision.spool_id, {"location": "Empty"}
                        )
                        self.log(
                            f"NONRFID_DEPLETED_LOCATION_SET "
                            f"slot={decision.slot} "
                            f"spool_id={decision.spool_id} "
                            f"location=Empty",
                            level="INFO",
                        )
                    except Exception as e:
                        self.log(
                            f"NONRFID_DEPLETED_LOCATION_FAILED "
                            f"slot={decision.slot} "
                            f"spool_id={decision.spool_id}: {e}",
                            level="WARNING",
                        )

                if decision.depleted:
                    self._spoolman_patch(
                        decision.spool_id, {"location": "Empty"}
                    )
                    self.log(
                        f"USAGE_SPOOL_DEPLETED slot={decision.slot} "
                        f"spool_id={decision.spool_id} "
                        f"remaining={decision.post_write_remaining:.1f} "
                        f"— location → Empty",
                        level="WARNING",
                    )
                    if self.auto_archive_depleted_spools:
                        try:
                            self._spoolman_patch(
                                decision.spool_id, {"archived": True}
                            )
                            self.log(
                                f"SPOOL_ARCHIVED slot={decision.slot} "
                                f"spool_id={decision.spool_id} "
                                f"remaining={decision.post_write_remaining:.1f}",
                                level="INFO",
                            )
                        except Exception as e:
                            self.log(
                                f"SPOOL_ARCHIVE_FAILED slot={decision.slot} "
                                f"spool_id={decision.spool_id}: {e}",
                                level="WARNING",
                            )
                    # FIX A2: Always clear slot helper and notify on depletion.
                    self.call_service(
                        "input_text/set_value",
                        entity_id=f"input_text.ams_slot_{decision.slot}_spool_id",
                        value="",
                    )
                    self.log(
                        f"SLOT_HELPER_CLEARED_ON_DEPLETION slot={decision.slot} "
                        f"spool_id={decision.spool_id}",
                        level="INFO",
                    )
                    # IN-1575: a bell entry only. The finish push already says DEPLETED and to bind a new spool.
                    try:
                        self.fiq_notify(
                            f"Spool depleted — slot {decision.slot}",
                            (
                                f"Spool #{decision.spool_id} is empty. "
                                f"Load a new spool and bind it to slot {decision.slot} "
                                f"to resume tracking."
                            ),
                            notification_id=f"fiq_spool_depleted_slot_{decision.slot}",
                        )
                    except Exception as e:
                        self.log(
                            f"SLOT_HELPER_NOTIFY_FAILED slot={decision.slot} "
                            f"spool_id={decision.spool_id} error={e}",
                            level="WARNING",
                        )
                    if (
                        self.auto_empty_spools
                        and not self._is_tray_physically_present(decision.slot)
                    ):
                        self.call_service(
                            "input_text/set_value",
                            entity_id=f"input_text.ams_slot_{decision.slot}_spool_id",
                            value="0",
                        )
                        self.call_service(
                            "input_text/set_value",
                            entity_id=(
                                f"input_text.ams_slot_{decision.slot}_unbound_reason"
                            ),
                            value="UNBOUND_TRAY_EMPTY",
                        )
                        self.log(
                            f"USAGE_SLOT_UNBOUND slot={decision.slot}",
                            level="INFO",
                        )
            else:
                self.log(
                    f"USAGE_PATCH_FAILED slot={decision.slot} "
                    f"spool_id={decision.spool_id}",
                    level="ERROR",
                )
                decision.write_failed = True
                failed += 1

        return decisions, patched, failed

    def _report_end_of_print_empties(self, decisions, slot_inputs, status) -> None:
        """IN-1045/IN-1048: say when a tray reading Empty at the finish was NOT charged as a runout.

        Runs after _execute_writes, so every message states what was actually written
        (post_write_remaining is set only when the Spoolman write succeeded).
        3mf_empty_at_finish: an INFO line and a bell entry (no push): the slot stays bound.
        3mf_depletion_suspect: a WARNING line and a push, so a doubtful depletion is never silent.
        """
        from .consumption_engine import depletion_suspect_limit
        inputs_by_slot = {i.slot: i for i in slot_inputs}
        for d in decisions:
            inp = inputs_by_slot.get(d.slot)
            if inp is None or d.method not in self._NOT_RUN_OUT_METHODS:
                continue
            written = d.post_write_remaining is not None
            if written:
                outcome = (
                    f"Recorded {d.consumption_g:.1f} g (slicer); Spoolman now shows "
                    f"{d.post_write_remaining:.0f} g."
                )
            else:
                outcome = (
                    f"The Spoolman write of {d.consumption_g:.1f} g FAILED; nothing was "
                    "recorded for this slot."
                )
            if d.method == "3mf_empty_at_finish":
                age = inp.empty_age_s if inp.empty_age_s is not None else -1.0
                self.log(
                    f"RUNOUT_AT_FINISH_IGNORED slot={d.slot} spool_id={d.spool_id} "
                    f"empty_age_s={age:.1f} used_g={d.consumption_g:.2f} "
                    f"spoolman_remaining={inp.spoolman_remaining} written={written} "
                    f"status={status} job_key={self._job_key}",
                    level="INFO",
                )
                try:
                    # Bell only: a spool lifted at the end is normal; this keeps a real
                    # last-minute runout from leaving the slot bound to an empty spool silently.
                    self.fiq_notify(
                        f"Slot {d.slot} read Empty at finish",
                        (
                            f"Slot {d.slot} (spool {d.spool_id}) read Empty when the print "
                            f"finished, so it was not treated as a runout. {outcome} "
                            "If the spool really ran out, mark it empty."
                        ),
                        notification_id=f"fiq_empty_at_finish_slot_{d.slot}",
                    )
                except Exception as e:
                    self.log(
                        f"RUNOUT_AT_FINISH_NOTIFY_FAILED slot={d.slot}: {e}",
                        level="WARNING",
                    )
            else:
                self.log(
                    f"DEPLETION_SUSPECT slot={d.slot} spool_id={d.spool_id} "
                    f"used_g={d.consumption_g:.2f} "
                    f"spoolman_remaining={inp.spoolman_remaining} "
                    f"limit_g={depletion_suspect_limit(d.consumption_g):.1f} "
                    f"empty_age_s={inp.empty_age_s} written={written} "
                    f"status={status} job_key={self._job_key} "
                    f"— the slicer figure, not the remainder",
                    level="WARNING",
                )
                try:
                    self.fiq_notify(
                        "Check Spool Weight",
                        (
                            f"Slot {d.slot} (spool {d.spool_id}) read Empty at the end of "
                            f"the print, but Spoolman had {inp.spoolman_remaining:.0f} g left "
                            f"and the slicer used {d.consumption_g:.1f} g. {outcome} "
                            "Weigh the spool and correct Spoolman if it really ran out."
                        ),
                        push=True,
                        push_service=self.notify_service,
                        tag=f"fiq-depletion-suspect-slot-{d.slot}",
                    )
                except Exception as e:
                    self.log(
                        f"DEPLETION_SUSPECT_NOTIFY_FAILED slot={d.slot}: {e}",
                        level="WARNING",
                    )

    # Methods that mean "the spool did not run out": never zeroed by the ran_out boolean.
    _NOT_RUN_OUT_METHODS = frozenset({"3mf_empty_at_finish", "3mf_depletion_suspect", "3mf_emptied_idle"})

    def _apply_runout_zero_overrides(self, decisions: list) -> None:
        """After _execute_writes, zero out Spoolman remaining for slots whose spool ran out.

        Fires only when input_boolean.ams_slot_N_ran_out is on AND post-write
        remaining is still above 0 (consumption estimate undershot reality).
        No-op if remaining is already 0 or if the boolean is off.
        """
        for decision in decisions:
            if decision.method == "no_evidence":
                continue
            if decision.method in self._NOT_RUN_OUT_METHODS:
                continue
            ran_out_entity = f"input_boolean.ams_slot_{decision.slot}_ran_out"
            if self.get_state(ran_out_entity) != "on":
                continue
            post_remaining = decision.post_write_remaining
            if post_remaining is None or post_remaining <= 0:
                continue
            self.log(
                f"RUNOUT_ZERO_OVERRIDE slot={decision.slot} "
                f"spool_id={decision.spool_id} "
                f"pre_patch_remaining={post_remaining:.1f}",
                level="INFO",
            )
            self._spoolman_patch(decision.spool_id, {"remaining_weight": 0})
            self._disagree_ledger().saw_spoolman(decision.spool_id, 0.0, self._now_utc().isoformat())

    # ── print history ──────────────────────────────────────────────────

    def _write_print_history(
        self, decisions: list, task_name: str, status: str, print_weight_g: float,
    ) -> None:
        """Write per-print decision record to data/print_history/{job_key}.json."""
        if not self._job_key:
            return
        try:
            self._print_history_dir.mkdir(parents=True, exist_ok=True)
            written = [d for d in decisions if d.method != "no_evidence"]
            record = {
                "job_key": self._job_key,
                "task_name": task_name,
                "print_status": status,
                "finished_at": datetime.datetime.utcnow().isoformat() + "Z",
                "threemf_file": self._threemf_filename,
                "slicer_estimate_g": round(print_weight_g, 1),
                "total_consumed_g": round(
                    sum(d.consumption_g for d in written), 1
                ),
                "slots": {
                    str(d.slot): {
                        "spool_id": d.spool_id,
                        "method": d.method,
                        "consumption_g": round(d.consumption_g, 2),
                        "confidence": d.confidence,
                        "post_write_remaining": (
                            round(d.post_write_remaining, 1)
                            if d.post_write_remaining is not None else None
                        ),
                        "depleted": d.depleted,
                        "skip_reason": d.skip_reason,
                    }
                    for d in decisions
                },
            }
            path = self._print_history_dir / f"{self._job_key}.json"
            tmp = path.with_suffix(".tmp")
            tmp.write_text(json.dumps(record, indent=2))
            tmp.replace(path)
            files = sorted(
                self._print_history_dir.glob("*.json"),
                key=lambda f: f.stat().st_mtime,
            )
            for old in files[:-PRINT_HISTORY_MAX]:
                old.unlink(missing_ok=True)
            self.log(
                f"PRINT_HISTORY_WRITTEN job_key={self._job_key}",
                level="DEBUG",
            )
        except Exception as exc:
            self.log(f"PRINT_HISTORY_WRITE_FAILED: {exc}", level="WARNING")

    # ── notification ───────────────────────────────────────────────────

    def _on_bambu_lab_event(self, event_name, data, kwargs):
        """IN-1572: remember a user stop for the print running now.

        The printer reports a stop as gcode_state FAILED, so the print status alone says "failed". ha-bambulab fires
        `bambu_lab_event` type `event_print_canceled` for a stop (print_error 50348044) and `event_print_failed` only
        for a real fault. Only the push title reads this; what is charged and when the push is sent don't change.
        """
        if not isinstance(data, dict) or data.get("type") != "event_print_canceled":
            return
        # the running job, or (when HA delivered "failed" first) the job whose failed push is being held
        job_key = self._job_key or getattr(self, "_held_failed_job_key", "")
        if not job_key:
            return
        self._user_cancel_job_key = job_key
        self.log(f"PRINT_STOPPED_BY_USER job_key={job_key}", level="INFO")
        held = self._read_held_push()
        if held and held.get("job_key") == job_key:   # IN-1573: a restart inside the hold keeps the stop
            held["stopped"] = True
            self._write_held_push(held)

    def _result_title(self, status: str, job_key: str) -> str:
        if status in ("finish", "finished", "completed"):
            return "\u2705 Print Complete"
        user_stopped = bool(job_key) and getattr(self, "_user_cancel_job_key", "") == job_key
        if status in ("failed", "error") and not user_stopped:
            return "\u274c Print Failed"
        return "\u26a0\ufe0f Print Cancelled"

    def _push_result(self, title: str, message: str) -> None:
        try:
            # IN-1571: the print result push opens result_tap_url (apps.yaml; print ops) when set, else today's link.
            self.fiq_notify(
                title, message, push=True, push_service=self.notify_service,
                tag="fiq-print-result",
                url=str(self.args.get("result_tap_url") or "").strip() or None,
            )
        except Exception as exc:
            self.log(f"USAGE_NOTIFY_FAILED: {exc}", level="WARNING")

    def _send_held_failed_push(self, kwargs):
        """The held 'failed' push: titled now, so a stop event that came just after the status still counts."""
        job_key = kwargs.get("job_key", "")
        if getattr(self, "_held_failed_job_key", "") == job_key:
            self._held_failed_job_key = ""
        self._push_result(self._result_title(kwargs.get("status", "failed"), job_key), kwargs.get("message", ""))
        held = self._read_held_push()
        if held and held.get("job_key") == job_key:
            self._drop_held_push()

    # ── IN-1573: a held push survives an AppDaemon restart ─────────────

    def _held_push_file(self) -> pathlib.Path:
        return self._active_print_file.with_name("held_push.json")

    def _read_held_push(self) -> dict:
        try:
            data = json.loads(self._held_push_file().read_text())
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    def _write_held_push(self, record: dict) -> None:
        """Best effort: a write that fails never stops the push itself (it is still held in memory)."""
        try:
            path = self._held_push_file()
            tmp = path.with_suffix(".tmp")
            tmp.write_text(json.dumps(record))
            tmp.replace(path)
        except Exception as exc:
            self.log(f"HELD_PUSH_WRITE_FAILED: {exc}", level="WARNING")

    def _drop_held_push(self) -> None:
        try:
            self._held_push_file().unlink(missing_ok=True)
        except Exception as exc:
            self.log(f"HELD_PUSH_DROP_FAILED: {exc}", level="WARNING")

    def _send_held_push_after_restart(self) -> None:
        """On start: a push that was held when AppDaemon stopped goes out now (once), titled as it would have been."""
        held = self._read_held_push()
        if not held.get("job_key"):
            return
        job_key = str(held["job_key"])
        if held.get("stopped"):
            self._user_cancel_job_key = job_key
        self._push_result(self._result_title(str(held.get("status", "failed")), job_key), str(held.get("message", "")))
        self._drop_held_push()
        self.log(f"HELD_PUSH_SENT_AFTER_RESTART job_key={job_key} stopped={bool(held.get('stopped'))}", level="INFO")

    def _send_notification(
        self, decisions: list, task_name: str, status: str,
        print_weight_g: float, job_key: str,
    ) -> None:
        """Build and send print completion notification."""
        _NOTIFY_STATES = {
            "finish", "finished", "completed",
            "failed", "error", "cancelled", "canceled",
        }
        if status not in _NOTIFY_STATES:
            return

        if getattr(self, "_print_start_time", None) is not None:
            elapsed = time.time() - self._print_start_time
            hours, remainder = divmod(int(elapsed), 3600)
            minutes = remainder // 60
            duration_str = f"{hours}h {minutes}m" if hours > 0 else f"{minutes}m"
        else:
            duration_str = "unknown"

        job_label = (
            task_name.replace(".gcode.3mf", "").replace(".3mf", "").strip()
        )
        lines = [f"Job: {job_label}", f"Duration: {duration_str}", ""]

        written = [d for d in decisions if d.method != "no_evidence"]
        skipped = [d for d in decisions if d.method == "no_evidence"]

        for d in written:
            spool_name = self._get_spool_display_name(d.spool_id)
            remaining_str = (
                f"{d.post_write_remaining:.0f}g remaining"
                if d.post_write_remaining is not None
                else "remaining unknown"
            )
            confidence_sym = _CONFIDENCE_SYMBOLS.get(d.confidence, "")
            method_label = _METHOD_LABELS.get(d.method, d.method)
            depleted_tag = (
                f" \U0001faa3 DEPLETED: load a new spool and bind slot {d.slot}" if d.depleted else ""
            )
            lines.append(
                f"Slot {d.slot} ({spool_name}): "
                f"-{d.consumption_g:.1f}g \u2192 {remaining_str} "
                f"[{method_label}{confidence_sym}]{depleted_tag}"
            )

        if skipped:
            lines.append("")
            for d in skipped:
                label = _label_skip_reason(d.skip_reason)
                lines.append(f"\u2022 Slot {d.slot}: {label}")

        if not written:
            lines.append("No filament consumption recorded.")

        lines.append("")
        total_consumed = sum(d.consumption_g for d in written)
        lines.append(
            f"Total: {total_consumed:.1f}g | Estimate: {print_weight_g:.1f}g"
        )
        message = "\n".join(lines)

        # IN-1572 (gate on #157): HA can deliver the "failed" status before ha-bambulab's stop event. A failed push
        # (and only that one) is held a few seconds so a stop that arrives just after is still titled Cancelled.
        wait_s = int(getattr(self, "cancel_wait_s", CANCEL_WAIT_S))
        if status in ("failed", "error") and wait_s > 0 and job_key \
                and getattr(self, "_user_cancel_job_key", "") != job_key:
            self._held_failed_job_key = job_key
            self._write_held_push({"job_key": job_key, "status": status, "message": message, "stopped": False})
            self.run_in(self._send_held_failed_push, wait_s, job_key=job_key, status=status, message=message)
            return
        self._push_result(self._result_title(status, job_key), message)

    # ── legacy _handle_usage_event removed — lifecycle runs through
    # _on_print_status_change → _on_print_finish → _do_finish

    # ── tray activity tracking ────────────────────────────────────────

    _PAUSE_STATES = frozenset({"pause", "paused"})

    def _on_print_status_change(self, entity, attribute, old, new, kwargs):
        # Debug logging (replaces automation E)
        self.log(f"PRINT_STATUS_TRANSITION from={old} to={new}", level="DEBUG")

        if new in ("running", "printing") and old not in ("running", "printing", "pause", "paused"):
            if self._job_key:
                if not self._is_different_job():
                    self.log(
                        f"PRINT_STATUS_SPURIOUS_SKIP job_key={self._job_key} "
                        f"old={old!r} new={new!r} — skipping reset, job already active",
                        level="INFO",
                    )
                    # Same print coming back (printer dropout, AppDaemon/HA
                    # blip). Keep the job, but switch tray tracking back on:
                    # the running → offline edge turned it off.
                    self._resume_tray_tracking()
                    return
                # A different print started while the old job was still open
                # (its finish was never seen). Close the old job so the new
                # print gets its own key and start snapshot.
                self._supersede_open_job()
            self._trays_used = set()
            self._spool_id_snapshot = {}
            self._tray_active_times = {}
            self._current_active_slot = None
            self._print_active = True
            self._rehydrated = False
            self._seed_active_trays()
            self.run_in(self._delayed_seed, 5)
            self.run_in(self._delayed_seed, 15)
            self.log(
                f"TRAY_TRACKING_START trays_used={self._trays_used}",
                level="INFO",
            )
            if self.threemf_enabled:
                self.run_in(self._fetch_3mf_background, 10)
            if self._lifecycle_phase1:
                self._on_print_start()
            self.run_in(self._check_unbound_trays, 10)
        elif old in ("running", "printing") and new not in ("running", "printing", "pause", "paused"):
            self._end_tray_tracking()
            # Set-once invariant: only fire end-of-print teardown for
            # terminal states. Transient blips (prepare/unknown/unavailable/
            # idle) leave `_job_key` and `_print_start_time` intact so the
            # IN-transition's set-once guard preserves print identity.
            if new in self._TERMINAL_STATES:
                if self._lifecycle_phase2:
                    self._on_print_finish(new)
                elif self._lifecycle_phase1:
                    self._on_print_end()
            else:
                self.log(
                    f"PRINT_END_SUPPRESSED: transient status={new}, "
                    f"preserving job_key={self._job_key}",
                    level="DEBUG",
                )
        elif (
            new in self._TERMINAL_STATES
            and old not in self._TERMINAL_STATES
            and self._job_key
        ):
            # A terminal state reached from pause/paused/offline/unknown/
            # unavailable (pause then cancel; a print that ends while the
            # printer is offline). The job is still open: close it through the
            # normal finish path. Runs once — the finish path clears the job
            # key, so a repeated terminal event finds no open job.
            self.log(
                f"PRINT_FINISH_FROM_NON_RUNNING job_key={self._job_key} "
                f"old={old!r} new={new!r}",
                level="INFO",
            )
            self._end_tray_tracking()
            if self._lifecycle_phase2:
                self._on_print_finish(new)
            elif self._lifecycle_phase1:
                self._on_print_end()

    def _end_tray_tracking(self) -> None:
        """Stop tray tracking: close the open segment, publish trays used."""
        self._print_active = False
        if self._current_active_slot is not None:
            self._close_active_segment(self._current_active_slot)
            self._current_active_slot = None
        self.log(
            f"TRAY_TRACKING_END trays_used={self._trays_used} "
            f"active_times={self._summarize_tray_times()}",
            level="INFO",
        )
        try:
            trays_str = ",".join(str(s) for s in sorted(self._trays_used))
            self.call_service(
                "input_text/set_value",
                entity_id=self._trays_used_entity,
                value=trays_str,
            )
        except Exception as e:
            self.log(
                f"TRAY_TRACKING: Failed to update HA helper: {e}",
                level="WARNING",
            )

    _LATE_TASK_NAME_WINDOW_S = 300

    def _on_task_name_change(self, entity, attribute, old, new, kwargs):
        """Follow the task-name sensor while a job is open and tracking is on.

        The task name can arrive after the print status flips to running, in
        which case the job recorded the previous print's name. Adopting the
        late value keeps `_is_different_job` from mistaking a later reconnect
        of this same print for a new one. Never while tracking is off: during
        a dropout a changed name is exactly the evidence of a different print.
        """
        if not self._job_key or not self._print_active:
            return
        name = str(new or "").strip()
        if name in ("", "unknown", "unavailable"):
            return
        if name == self._job_task_name:
            return
        # Only a name that lands shortly after the start is "late". With no
        # known start time, or outside the window, a changed name is a
        # different print: keep the recorded name so the next return to
        # running supersedes the open job instead of absorbing the new print.
        start = self._print_start_time
        if start is None or (time.time() - start) > self._LATE_TASK_NAME_WINDOW_S:
            self.log(
                f"JOB_TASK_NAME_NOT_ADOPTED job_key={self._job_key} "
                f"recorded={self._job_task_name!r} new={name!r} "
                f"reason={'no_start_time' if start is None else 'outside_window'}",
                level="INFO",
            )
            return
        self.log(
            f"JOB_TASK_NAME_UPDATED job_key={self._job_key} "
            f"old={self._job_task_name!r} new={name!r}",
            level="INFO",
        )
        self._job_task_name = name
        self._task_seen_ts = self._task_first_seen_ts()

    def _task_first_seen_ts(self):
        """When this job's task name was first seen, on Home Assistant's own clock: the task
        entity's last_changed. Unreadable = None (unknown: the weight is never called stale),
        so the staleness rule compares two HA timestamps and AppDaemon/HA clock skew can't
        flip it (IN-1178 review)."""
        try:
            full = self.get_state(self._task_name_entity, attribute="all")
        except Exception:
            full = None
        if not isinstance(full, dict):
            return None
        return _parse_ha_ts(full.get("last_changed"))

    def _is_different_job(self) -> bool:
        """True when the printer is now running a different task than the open job.

        Rule: the task-name sensor is readable AND the open job recorded a task
        name AND the two differ. Anything else (sensor unavailable, no recorded
        name) is treated as the same print — a false "new job" would discard a
        live print's state, which is the worse error. The gcode-file sensor is
        deliberately not used: it lags the print start by minutes and still
        names the previous print when an early dropout ends.
        """
        open_task = str(getattr(self, "_job_task_name", "") or "").strip()
        if not open_task:
            return False
        current_task = str(self.get_state(self._task_name_entity) or "").strip()
        if current_task in ("", "unknown", "unavailable"):
            return False
        return current_task != open_task

    def _supersede_open_job(self) -> None:
        """Close an open job whose finish was never seen. Nothing is written
        for it (its end state is unknown); one alert says so."""
        old_job = self._job_key
        old_task = self._job_task_name
        new_task = str(self.get_state(self._task_name_entity) or "").strip()
        self.log(
            f"PRINT_JOB_SUPERSEDED old_job_key={old_job} old_task={old_task!r} "
            f"new_task={new_task!r} — finish never seen, usage not recorded",
            level="WARNING",
        )
        try:
            self.fiq_notify(
                "Consumption Not Recorded",
                (
                    f"Print '{old_task}' never reported a finish before "
                    f"'{new_task}' started. Its filament use was not recorded "
                    "in Spoolman."
                ),
                push=True,
                push_service=self.notify_service,
                tag="fiq-nousage-job",
            )
        except Exception as e:
            self.log(f"PRINT_JOB_SUPERSEDED_NOTIFY_FAILED: {e}", level="WARNING")
        self._on_print_end()
        self._clear_active_print()

    def _resume_tray_tracking(self) -> None:
        """Switch tray tracking back on for the job that is already open.

        Keeps the job key, start snapshot, slots and times gathered so far.
        Re-seeds the active tray so a slot that was never seeded (dropout in
        the first seconds) or changed during the dropout is picked up, and a
        new timing segment opens for the slot now feeding.
        """
        was_active = self._print_active
        self._print_active = True
        seeded = self._seed_resumed_tray()
        if not seeded and self._current_active_slot is None:
            # Active tray not readable yet (integration still reconnecting).
            self.run_in(self._delayed_resume_seed, 5)
            self.run_in(self._delayed_resume_seed, 15)
        if not was_active or seeded:
            self.log(
                f"TRAY_TRACKING_RESUMED job_key={self._job_key} "
                f"trays_used={self._trays_used} active_slot={self._current_active_slot}",
                level="INFO",
            )

    def _seed_resumed_tray(self) -> bool:
        """Seed the active tray on resume. Returns True if a slot became active."""
        if self._current_active_slot is not None:
            return False
        before = set(self._trays_used)
        self._seed_active_trays()
        slot = self._current_active_slot
        if slot is None:
            return False
        if slot not in before:
            if self._lifecycle_phase1:
                self._seed_slot_start_grams(slot)
            self._persist_active_print()
        return True

    def _delayed_resume_seed(self, kwargs):
        if not self._print_active or not self._job_key:
            return
        if self._seed_resumed_tray():
            self.log(
                f"TRAY_TRACKING_RESUMED job_key={self._job_key} "
                f"trays_used={self._trays_used} active_slot={self._current_active_slot} "
                f"(delayed seed)",
                level="INFO",
            )

    def _resolve_active_tray_slot(self):
        try:
            ams_idx = self.get_state(self._active_tray_entity, attribute="ams_index")
            tray_idx = self.get_state(self._active_tray_entity, attribute="tray_index")
            if ams_idx is None or tray_idx is None:
                return None
            return self._ams_tray_to_slot.get((int(ams_idx), int(tray_idx)))
        except (TypeError, ValueError):
            return None

    def _seed_active_trays(self):
        state = self.get_state(self._active_tray_entity)
        if not state or state in ("none", "unknown", "unavailable"):
            return
        slot = self._resolve_active_tray_slot()
        if slot is not None:
            self._trays_used.add(slot)
            self._open_active_segment(slot)
            self._current_active_slot = slot
            self.log(
                f"TRAY_TRACKING_SEED slot={slot} state={state}",
                level="INFO",
            )

    def _delayed_seed(self, kwargs):
        if not self._print_active:
            return
        if self._trays_used:
            return
        self._seed_active_trays()
        self.log(
            f"TRAY_SEED_DELAYED trays_used={self._trays_used}",
            level="INFO",
        )

    def _on_active_tray_change(self, entity, attribute, old, new, kwargs):
        if not self._print_active:
            return

        slot = self._resolve_active_tray_slot()

        if new in ("none", "unknown", "unavailable") or slot is None:
            if self._current_active_slot is not None:
                self._close_active_segment(self._current_active_slot)
                self._current_active_slot = None
            return

        if self._current_active_slot is not None and self._current_active_slot != slot:
            self._close_active_segment(self._current_active_slot)

        # Persist the active-print snapshot only when a NEW slot enters
        # _trays_used (e.g. a runout switch to a continuation slot). This keeps
        # the disk snapshot eventually consistent without writing on every tray
        # event. Existing slots re-activating do not change the set.
        slot_is_new = slot not in self._trays_used
        self._trays_used.add(slot)
        if slot_is_new:
            self._persist_active_print()
        self._open_active_segment(slot)
        self._current_active_slot = slot
        if self._lifecycle_phase1:
            self._seed_slot_start_grams(slot)
        self.log(
            f"TRAY_TRACKING_ACTIVE slot={slot} trays_used={self._trays_used}",
            level="DEBUG",
        )

    def _open_active_segment(self, slot):
        if slot not in self._tray_active_times:
            self._tray_active_times[slot] = []
        segments = self._tray_active_times[slot]
        if segments and segments[-1].get("end") is None:
            return
        segments.append({"start": datetime.datetime.utcnow(), "end": None})

    def _close_active_segment(self, slot):
        segments = self._tray_active_times.get(slot, [])
        if segments and segments[-1].get("end") is None:
            segments[-1]["end"] = datetime.datetime.utcnow()

    # ── Phase 1: print start lifecycle ──────────────────────────────

    def _read_fuel_gauge(self, slot):
        """Read fuel gauge for a slot, with ams_remaining fallback. Returns grams or -1."""
        fg_entity = self._fuel_gauge_pattern.format(slot=slot)
        try:
            raw = self.get_state(fg_entity)
            if not raw or str(raw).strip().lower() in ("unavailable", "unknown", ""):
                fg = -999.0
            else:
                fg = float(raw)
        except (TypeError, ValueError):
            fg = -999.0
        if fg >= -5:
            return fg
        ams_entity = self._ams_remaining_pattern.format(slot=slot)
        try:
            ams = float(self.get_state(ams_entity) or -1)
        except (TypeError, ValueError):
            ams = -1.0
        return ams if ams >= 0 else -1.0

    def _build_start_snapshot(self):
        """Read fuel gauge for all slots, return {slot_int: grams} for slots with valid readings."""
        snapshot = {}
        self._start_tray_uuid = {}
        self._start_rfid_slots = set()
        for slot in sorted(self._tray_entity_by_slot.keys()):
            grams = self._read_fuel_gauge(slot)
            if grams < 0:
                continue
            grams = max(0.0, round(grams, 1))
            # Only RFID slots have hardware fuel gauges — 0.0 on an RFID spool
            # with a loaded tray is implausible (stale/uninitialized gauge).
            # Non-RFID slots use a Spoolman fallback which may legitimately
            # return 0.0 during startup.
            if grams == 0.0 and self._is_rfid_slot(slot):
                spool_id = self._read_spool_id(slot)
                if spool_id > 0 and self._is_tray_physically_present(slot):
                    self.log(
                        f"SNAPSHOT_IMPLAUSIBLE slot={slot} spool_id={spool_id} "
                        f"fuel_gauge=0.0 — excluding from snapshot "
                        f"(fuel gauge stale or uninitialized)",
                        level="WARNING",
                    )
                    continue
            snapshot[slot] = grams
            if self._is_rfid_slot(slot):
                self._start_rfid_slots.add(slot)
            entity_id = self._tray_entity_by_slot.get(slot)
            if entity_id:
                tray_uuid = _tag_uuid(self.get_state(entity_id, attribute="tray_uuid"))
                if tray_uuid:
                    self._start_tray_uuid[slot] = tray_uuid
        return snapshot

    def _snapshot_to_json_dict(self, snapshot):
        """Convert {slot_int: grams} to {slot_str: grams} matching automation D's start_json format."""
        return {str(slot): grams for slot, grams in snapshot.items()}

    def _write_start_json_helper(self):
        """Write self._start_snapshot to the HA start_json helper (bridge for automation D)."""
        try:
            json_dict = self._snapshot_to_json_dict(self._start_snapshot)
            self.call_service(
                "input_text/set_value",
                entity_id=self._start_json_entity,
                value=json.dumps(json_dict),
            )
        except Exception as e:
            self.log(f"LIFECYCLE: Failed to write start_json helper: {e}", level="WARNING")

    @staticmethod
    def _new_job_key(task_name):
        """A print's job key: its task name with spaces as _, then _<start epoch>."""
        return f"{task_name.replace(' ', '_')}_{int(time.time())}"

    @staticmethod
    def _job_key_is_for_task(job_key, task_name):
        """True when `job_key` was built for `task_name`: the key is the task part alone
        (the empty-helper fallback) or the task part, '_', then an epoch."""
        task_part = task_name.replace(" ", "_")
        if job_key == task_part:
            return True
        return job_key.startswith(task_part + "_") and job_key[len(task_part) + 1:].isdigit()

    def _on_print_start(self):
        """Phase 1 print start handler: job key, start snapshot, HA helpers.

        Set-once per logical print: if `_print_start_time` or `_job_key` is
        already populated, this is a re-fire from a transient HA status blip
        (e.g. running → prepare/unknown/unavailable → running). Skip the reset
        so the original print identity and duration baseline survive.
        """
        if self._print_start_time is not None or self._job_key:
            self.log(
                f"PRINT_START_SUPPRESSED: already have "
                f"start_time={self._print_start_time}, job_key={self._job_key} "
                f"— ignoring re-fire",
                level="WARNING",
            )
            return
        self._print_start_time = time.time()
        self._threemf_filename = None
        self._write_threemf_sensor()
        self._write_makerworld_sensors()
        task_name = str(self.get_state(self._task_name_entity) or "")
        self._job_key = self._new_job_key(task_name)
        self._job_task_name = task_name.strip()
        self._task_seen_ts = self._task_first_seen_ts()
        self._start_snapshot = self._build_start_snapshot()

        # Write HA helpers (bridge for automation D)
        try:
            self.call_service(
                "input_boolean/turn_on",
                entity_id=self._print_active_entity,
            )
        except Exception as e:
            self.log(f"LIFECYCLE: Failed to set print_active: {e}", level="WARNING")
        self._write_job_key_helper()
        self._write_start_json_helper()

        self._spool_id_snapshot = {}
        for slot in sorted(self._tray_entity_by_slot.keys()):
            val = self.get_state(f"input_text.ams_slot_{slot}_spool_id")
            if val and str(val).isdigit() and int(val) > 0:
                self._spool_id_snapshot[slot] = int(val)
        self.log(
            f"PRINT_START_CAPTURED job_key={self._job_key} "
            f"start_snapshot={self._start_snapshot} "
            f"spool_ids={len(self._spool_id_snapshot)}",
            level="INFO",
        )
        self._persist_active_print()

    def _check_unbound_trays(self, kwargs):
        """Warn if any actively-used tray is unbound (delayed check)."""
        if not self._print_active:
            return
        if not self._trays_used:
            self.log("UNBOUND_CHECK_SKIPPED reason=no_trays_yet", level="DEBUG")
            return
        unbound = []
        for slot in sorted(self._trays_used):
            spool_id = str(
                self.get_state(f"input_text.ams_slot_{slot}_spool_id") or ""
            ).strip()
            if not spool_id or spool_id in ("0", "unknown", "unavailable"):
                reason = str(
                    self.get_state(f"input_text.ams_slot_{slot}_unbound_reason") or ""
                ).strip()
                if reason not in ("", "unknown", "unavailable", "UNBOUND_TRAY_EMPTY"):
                    unbound.append((slot, reason))
        if not unbound:
            return
        slots_str = ", ".join(f"slot {s} ({r})" for s, r in unbound)
        self.log(
            f"PRINT_UNBOUND_WARNING slots=[{slots_str}]", level="WARNING",
        )
        try:
            msg = f"Print started with unbound active slot: {slots_str}"
            self.fiq_notify(
                "Print With Unbound Slot", msg,
                push=True, push_service=self.notify_service,
                tag="fiq-print-unbound",
            )
        except Exception as e:
            self.log(f"UNBOUND_WARN_NOTIFY_FAILED: {e}", level="WARNING")

    def _seed_slot_start_grams(self, slot):
        """Write-once: seed start grams for a newly-active slot during print."""
        if slot in self._start_snapshot and self._start_snapshot[slot] >= 0:
            return  # already seeded
        grams = self._read_fuel_gauge(slot)
        if grams < 0:
            return
        self._start_snapshot[slot] = max(0.0, round(grams, 1))
        if self._is_rfid_slot(slot):
            self._start_rfid_slots.add(slot)
        entity_id = self._tray_entity_by_slot.get(slot)
        if entity_id:
            tray_uuid = _tag_uuid(self.get_state(entity_id, attribute="tray_uuid"))
            if tray_uuid:
                self._start_tray_uuid[slot] = tray_uuid
        self._write_start_json_helper()
        self.log(
            f"TRAY_START_SEEDED slot={slot} grams={self._start_snapshot[slot]}",
            level="INFO",
        )

    def _on_print_end(self):
        """Phase 1 print end handler: clear snapshot, set print_active off."""
        self._print_start_time = None
        self._start_snapshot = {}
        self._start_tray_uuid = {}
        self._start_rfid_slots = set()
        self._job_key = ""
        self._job_task_name = ""
        self._task_seen_ts = None
        self._threemf_filename = None
        self._threemf_data = None
        self._threemf_source_mtime = 0.0
        self._threemf_from_disk_restore = False
        self.log("3MF_STATE_CLEARED — ready for next print", level="DEBUG")
        self._write_threemf_sensor()
        try:
            self.call_service(
                "input_boolean/turn_off",
                entity_id=self._print_active_entity,
            )
        except Exception as e:
            self.log(f"LIFECYCLE: Failed to clear print_active: {e}", level="WARNING")

    # ── Phase 2: print finish lifecycle ──────────────────────────────

    _SUCCESS_STATES = frozenset({"finish"})
    _FAILED_STATES = frozenset({"failed", "error"})
    # IN-1493: a print that stopped part way still used filament up to its last progress reading.
    _PARTIAL_STATES = frozenset({"failed", "error", "cancelled", "canceled"})
    # Terminal states: anything outside this set on running→X is a transient blip
    # and must NOT clear print identity (preserves set-once invariant for job_key).
    _TERMINAL_STATES = TERMINAL_PRINT_STATES

    def _build_end_snapshot(self):
        """Read fuel gauge for slots present in start_snapshot. Returns ({slot: grams}, {slot: uuid})."""
        snapshot = {}
        end_tray_uuid = {}
        for slot in sorted(self._start_snapshot.keys()):
            entity_id = self._tray_entity_by_slot.get(slot)
            grams = self._read_fuel_gauge(slot)
            if grams >= 0:
                snapshot[slot] = max(0.0, round(grams, 1))
            if entity_id:
                end_tray_uuid[slot] = _tag_uuid(self.get_state(entity_id, attribute="tray_uuid"))
        return snapshot, end_tray_uuid

    def _on_print_finish(self, new_status):
        """Phase 2 print finish handler: non-blocking 3MF wait, then _do_finish."""
        status = str(new_status).strip().lower()

        # Guard: no start data — let event listener handle as fallback
        if not self._job_key:
            self.log(
                "PRINT_FINISH_SKIP reason=no_job_key (AppDaemon restart mid-print?)",
                level="WARNING",
            )
            self._on_print_end()
            return
        if not self._start_snapshot:
            self.log(
                f"PRINT_FINISH_SKIP reason=no_start_snapshot job_key={self._job_key}",
                level="WARNING",
            )
            self._on_print_end()
            return

        # Dedup guard
        if self._job_key == self._last_processed_job_key:
            self.log(
                f"PRINT_FINISH_DEDUP_SKIP job_key={self._job_key}",
                level="INFO",
            )
            self._on_print_end()
            return

        # 3MF was fetched at print start — it is either cached or it is not.
        # If not in memory, attempt disk recovery before proceeding.
        if self.threemf_enabled and self._threemf_data is None:
            restored = self._load_active_print(self._job_key)
            if restored is not None:
                self._threemf_data = restored["threemf_data"]
                self._threemf_source_mtime = 0.0
                if self._threemf_data is not None:
                    self._threemf_from_disk_restore = True
                    fname = restored.get("threemf_file")
                    if fname:
                        self._threemf_filename = fname
                        self._write_threemf_sensor()
                        self.log(
                            f"REHYDRATE_THREEMF_FILENAME filename={fname}",
                            level="INFO",
                        )
                        _3mf_fname = fname.replace(".slice_info.config", ".3mf") if fname.endswith(".slice_info.config") else fname
                        _cache_path = self._find_cache_file(_3mf_fname)
                        if _cache_path:
                            _mw_meta = parse_3mf_metadata(_cache_path)
                            self._write_makerworld_sensors(
                                makerworld_url=_mw_meta.get("makerworld_url"),
                                title=_mw_meta.get("title"),
                            )
                            self.log(f"MW_RESULT url={_mw_meta.get('makerworld_url')} title={_mw_meta.get('title')}", level="INFO")
                        else:
                            self.log(f"MW_SKIP file={_3mf_fname} bambulab={bool(self._bambulab_cache_path)} exists=False", level="INFO")
                # Only restore trays_used from disk on a rehydrated print.
                # During a continuous run the live _trays_used is authoritative
                # (it has been accumulating runout slot switches); overwriting it
                # with the print-start snapshot would discard continuation slots.
                if restored["trays_used"] and self._rehydrated:
                    self._trays_used = restored["trays_used"]
                if restored["spool_id_snapshot"]:
                    self._spool_id_snapshot = restored["spool_id_snapshot"]
                if restored.get("task_seen_ts") is not None and self._task_seen_ts is None:
                    self._task_seen_ts = restored["task_seen_ts"]
                if restored.get("print_start_time") is not None:
                    if self._print_start_time is None:
                        self._print_start_time = restored["print_start_time"]
                        self.log(
                            f"REHYDRATE_PRINT_START_TIME t={self._print_start_time:.0f}",
                            level="DEBUG",
                        )
                    else:
                        self.log(
                            "REHYDRATE_SUPPRESSED: live start_time already set, "
                            "ignoring disk value",
                            level="DEBUG",
                        )
                self.log("3MF_RECOVERED_FROM_DISK", level="INFO")
            # Try cache as last resort before declaring 3MF unavailable
            if self._threemf_data is None:
                if self._try_cache_3mf():
                    self.log("3MF_CACHE_REHYDRATE_HIT", level="INFO")
            if self._threemf_data is None:
                self.log(
                    "3MF_UNAVAILABLE_AT_FINISH — RFID slots unaffected, "
                    "non-RFID without Empty signal will be no_evidence",
                    level="WARNING",
                )
        self._do_finish(status)

    _RFID_RECONCILE_DELAY_S = 60

    def _schedule_rfid_weight_reconcile(self) -> None:
        """Run the RFID weight reconciler 60 s after a finish. Called from the
        full finish and from both NO_ACTIVE_SLOTS exits, so RFID spool totals
        are brought back to the fuel gauge even when nothing was written."""
        self.run_in(
            self._reconcile_rfid_weights_deferred, self._RFID_RECONCILE_DELAY_S
        )
        self.log(
            f"RFID_WEIGHT_RECONCILE_DEFERRED job_key={self._job_key} "
            f"delay={self._RFID_RECONCILE_DELAY_S}s",
            level="INFO",
        )

    def _nousage_alert_due(self, slot, status) -> tuple:
        """Should a not-recorded slot on this print be reported? Returns
        (due, active_seconds).

        Finished prints: always. Failed/cancelled prints: only when the slot
        fed for at least `nousage_alert_min_seconds` — a cancel in the first
        seconds uses next to nothing. A rehydrated print has no valid tray
        timing, so it is reported rather than silently dropped. Paused time
        counts as slot time.
        """
        active_s = float(self._summarize_tray_times().get(slot, 0.0) or 0.0)
        if str(status).strip().lower() in self._SUCCESS_STATES:
            return True, active_s
        if self._rehydrated:
            return True, active_s
        return active_s >= self.nousage_alert_min_seconds, active_s

    def _notify_no_active_slots(self, status, task_name, print_weight_g) -> None:
        """One alert when a print that finished successfully tracked no slot
        although a spool was bound: real filament was used and nothing was
        recorded. Failed/cancelled prints and printers with nothing bound stay
        log-only (a cancel in the first seconds legitimately has no slot)."""
        if str(status).strip().lower() not in self._SUCCESS_STATES:
            return
        bound = bool(self._spool_id_snapshot) or any(
            self._read_spool_id(s) > 0 for s in self._tray_entity_by_slot
        )
        if not bound:
            return
        self.log(
            f"USAGE_NO_SLOTS_FINISHED job_key={self._job_key} status={status} "
            f"slicer_estimate_g={print_weight_g:.1f} — finished print tracked no "
            f"slot, nothing recorded",
            level="WARNING",
        )
        sent = self.fiq_notify(       # IN-2056: never raises; says whether the push went out
            "Consumption Not Recorded",
            (
                f"Print '{task_name}' finished but no filament slot was "
                f"tracked (slicer estimate {print_weight_g:.0f} g). Nothing "
                "was recorded in Spoolman."
            ),
            push=True,
            push_service=self.notify_service,
            tag="fiq-nousage-job",
        )
        if sent:
            self.log(f"USAGE_NO_SLOTS_NOTIFY job_key={self._job_key}", level="INFO")
        else:
            self.log(f"USAGE_NO_SLOTS_NOTIFY_FAILED job_key={self._job_key}: not sent", level="WARNING")

    def _do_finish(self, status: str) -> None:
        """Orchestrate the five phases of print finish processing."""
        try:
            self._do_finish_phases(status)
        finally:
            self._finish_tracking = {}      # #173 re-gate: a finish that stops early leaves no tracking behind

    def _do_finish_phases(self, status: str) -> None:

        # ── COLLECT ──────────────────────────────────────────────────────
        self._end_snapshot, end_tray_uuid = self._build_end_snapshot()
        spools_cache = self._fetch_spools_cache()
        task_name = str(self.get_state(self._task_name_entity) or "")
        try:
            print_weight_g = float(
                self.get_state(self._print_weight_entity) or 0
            )
        except (TypeError, ValueError):
            print_weight_g = 0.0

        # Filter brief tray activations
        filtered_trays = self._filter_trays_by_duration(self._trays_used)
        if filtered_trays != self._trays_used:
            removed = self._trays_used - filtered_trays
            self.log(
                f"TRAY_FILTER_REMOVED slots={removed} "
                f"reason=below_{self.min_tray_active_seconds}s_threshold",
                level="INFO",
            )
        self._trays_used = filtered_trays

        # Narrow active slots to intersection of trays_used and start_snapshot.
        # Slots in spool_id_snapshot were confirmed bound at print start —
        # admit them even if absent from start_snapshot (non-RFID slots
        # have no fuel gauge entry).
        snapshot_slots = set(self._spool_id_snapshot.keys()) & self._trays_used
        active_slots = (self._trays_used & set(self._start_snapshot.keys())) | snapshot_slots
        if active_slots != self._trays_used:
            self.log(
                f"ACTIVE_SLOTS_NARROWED from={sorted(self._trays_used)} "
                f"to={sorted(active_slots)} "
                f"snapshot_slots={sorted(snapshot_slots)}",
                level="INFO",
            )
        if not active_slots:
            if self._rehydrated:
                self.log(
                    f"USAGE_SKIP reason=NO_ACTIVE_SLOTS job_key={self._job_key} "
                    f"rehydrated=True — tray tracking lost across restart",
                    level="WARNING",
                )
            else:
                self.log(
                    f"USAGE_SKIP reason=NO_ACTIVE_SLOTS job_key={self._job_key}",
                    level="INFO",
                )
            self._notify_no_active_slots(status, task_name, print_weight_g)
            self._schedule_rfid_weight_reconcile()
            self._on_print_end()
            self._clear_active_print()
            return
        self._trays_used = active_slots

        # Build 3MF match dict — only on success
        threemf_matched_slots = {}
        exact_depleted = frozenset()  # IN-1725: this finish only
        if (
            self._threemf_data
            and self.threemf_enabled
            and status in self._SUCCESS_STATES
        ):
            slot_data = self._build_slot_data(spools_cache=spools_cache)
            # Rehydrated prints have incomplete _trays_used (tray tracking
            # lost across restart). Pass None to disable the slot filter
            # and let color/material matching work across all candidates.
            # active_slots still gates which slots enter _collect_print_inputs.
            _matcher_trays = None if self._rehydrated else (self._trays_used or None)
            matches, unmatched = match_filaments_to_slots(
                self._threemf_data,
                slot_data,
                trays_used=_matcher_trays,
            )
            for m in matches:
                threemf_matched_slots[m["slot"]] = (m["used_g"], m["method"])
                self.log(
                    f"3MF_MATCH slot={m['slot']} spool_id={m['spool_id']} "
                    f"used_g={m['used_g']:.2f} method={m['method']}",
                    level="INFO",
                )
            if unmatched:
                unmatched_total = sum(f["used_g"] for f in unmatched)
                self.log(
                    f"3MF_UNMATCHED count={len(unmatched)} "
                    f"total_g={unmatched_total:.2f}",
                    level="WARNING",
                )
            # BUG-04: discard matches from a stale 3MF that rest on elimination, not colour:
            # single_filament_force and (IN-1160) leftover_tray_material.
            stale_slots = stale_elimination_slots(
                threemf_matched_slots, self._threemf_source_mtime, self._print_start_time
            )
            if stale_slots:
                self.log(
                    f"3MF_STALE_FORCE: {sorted({threemf_matched_slots[s][1] for s in stale_slots})} "
                    f"matched but 3MF mtime "
                    f"{self._threemf_source_mtime:.0f} predates print_start "
                    f"{self._print_start_time:.0f} by "
                    f"{self._print_start_time - self._threemf_source_mtime:.0f}s "
                    f"— discarding slots {stale_slots}",
                    level="WARNING",
                )
                for slot in stale_slots:
                    del threemf_matched_slots[slot]
            # For rehydrated prints, active_slots narrowing ran before matching
            # and may have excluded slots active pre-restart. Re-admit any slot
            # the 3MF matcher identified as having real consumption.
            if self._rehydrated and matches:
                readmitted = set()
                for m in matches:
                    if m["slot"] not in self._trays_used:
                        self._trays_used.add(m["slot"])
                        readmitted.add(m["slot"])
                if readmitted:
                    self.log(
                        f"REHYDRATE_READMIT_SLOTS slots={sorted(readmitted)} "
                        f"trays_used={sorted(self._trays_used)}",
                        level="INFO",
                    )
        elif status not in self._SUCCESS_STATES:
            self.log(
                f"3MF_SUPPRESSED_NON_SUCCESS status={status} "
                f"job_key={self._job_key} — falling back to RFID delta only",
                level="WARNING",
            )

        self.log(
            f"PRINT_FINISH_CAPTURED job_key={self._job_key} "
            f"end_snapshot={self._end_snapshot} status={status}",
            level="INFO",
        )

        # Filter phantom slots — a slot with no bound spool (spool_id=0) can
        # never have consumed filament regardless of recorded active_time. An
        # AMS handoff artifact can leave active_time on an unbound external slot
        # (e.g. slot 8); honoring it would wrongly pull it into attribution.
        # Binding is resolved the same way as _collect_print_inputs: live helper
        # read first, then the print-start snapshot fallback for depleted slots
        # whose live helper has been cleared.
        def _slot_bound(s):
            sid = self._read_spool_id(s)
            if sid <= 0:
                sid = self._spool_id_snapshot.get(s, 0)
            return sid > 0

        phantom_slots = {s for s in self._trays_used if not _slot_bound(s)}
        if phantom_slots:
            tray_times = self._summarize_tray_times()
            for s in sorted(phantom_slots):
                self.log(
                    f"PHANTOM_SLOT_FILTERED slot={s} spool_id=0 "
                    f"active_time={tray_times.get(s, 0.0):.1f}s",
                    level="WARNING",
                )
            self._trays_used = {s for s in self._trays_used if _slot_bound(s)}

        # Multi-slot finish context: when more than one bound slot was active
        # and a slot depletes, the runout split path — not 3mf_depleted — is the
        # correct handler. Captured here as a safety net for Change 4 below.
        multi_slot_context = len(self._trays_used) > 1

        # IN-1405: a one-filament print whose slicer colour matched no tray, but that ran one spool out and
        # finished on its twin. Pin the filament to the finishing tray so the runout split below can run.
        if (
            self._threemf_data
            and self.threemf_enabled
            and status in self._SUCCESS_STATES
            and not threemf_matched_slots
        ):
            threemf_matched_slots, exact_depleted = self._runout_chain_decision(spools_cache)

        # Detect and handle single-color multi-spool runout
        if self._threemf_data and len(threemf_matched_slots) > 0:
            threemf_matched_slots = self._detect_runout_split(
                threemf_matched_slots, spools_cache, exact_depleted
            )

        # Dedup guard
        if self._job_key and self._job_key in self._seen_job_keys:
            self.log(f"DEDUP_SKIP job_key={self._job_key}", level="INFO")
            self._on_print_end()
            return

        # ── SWAP DETECTION ───────────────────────────────────────────────
        # Detect mid-print spool swap: primary signal is tray_uuid mismatch;
        # fallback is large negative delta (new spool reads much higher than
        # the depleted spool started at). When detected, record start_g as
        # full consumption of the depleted spool and exclude from normal path.
        swapped_slots = {}  # {slot: start_g} for slots where swap detected
        # IN-1888: a PROVED run-out split already accounts for both trays. The depleted tray's end reading is no
        # gauge after it ran out (live 12-19: 60 g at start, 132 g at the finish), so it must not be re-read here as
        # a swap. Other splits (time-weighted with an unclear order, remaining-based, both-Empty) keep swap
        # detection as before (gate follow-up on #197): a real swap there is still caught.
        split_slots = {s for s, (_, m) in threemf_matched_slots.items() if m in _RUNOUT_SPLIT_METHODS} & set(
            getattr(self, "_runout_proved_slots", ()) or ())
        for slot in sorted(self._trays_used - split_slots):
            start_uuid = self._start_tray_uuid.get(slot, "")
            end_uuid = end_tray_uuid.get(slot, "")
            start_g = self._start_snapshot.get(slot, 0.0)
            end_g = self._end_snapshot.get(slot, 0.0)
            raw_delta = start_g - end_g

            uuid_swapped = bool(start_uuid and end_uuid and start_uuid != end_uuid)
            # IN-1161: the negative-delta fallback trusts the start/end readings as a gauge. Only an RFID
            # tray has one. A non-RFID slot's "gauge" is HA's Spoolman sensor, which lags a direct Spoolman
            # edit: on 11-13 it read 297 at start (pre-correction) and 424 at end, and this branch charged
            # spool 119 the whole 297 g for a 2.13 g print.
            # RFID at start OR now: a tagged spool swapped for an untagged one mid-print still counts
            # (gate follow-up on #130); start-time tags aren't persisted, so a restart falls back to now.
            had_gauge = slot in self._start_rfid_slots or self._is_rfid_slot(slot)
            # IN-1800: the same tray uuid at start and finish IS the same spool. A gauge that rose on it is the AMS
            # re-estimating (12-15: 340 -> 420 g on one tag, and this branch charged spool 99 the whole 340 g).
            # The negative-delta fallback is only for when a uuid is missing at one end (e.g. after a restart).
            same_tag = bool(start_uuid and end_uuid and start_uuid == end_uuid)
            delta_swapped = raw_delta < -50.0 and had_gauge and not same_tag
            if raw_delta < -50.0 and not delta_swapped and not uuid_swapped:
                why = ("same_tray_uuid — the AMS re-estimated the same spool"
                       if same_tag else "non_rfid_reading_rose — a Spoolman correction or refill")
                self.log(
                    f"SPOOL_SWAP_IGNORED slot={slot} reason={why}, not a swap; no swap charge "
                    f"start_g={start_g} end_g={end_g} raw_delta={raw_delta:.1f}",
                    level="WARNING",
                )

            if uuid_swapped or delta_swapped:
                signal = "tray_uuid_mismatch" if uuid_swapped else "negative_delta"
                self.log(
                    f"SPOOL_SWAP_DETECTED slot={slot} signal={signal} "
                    f"start_uuid={start_uuid} end_uuid={end_uuid} "
                    f"start_g={start_g} end_g={end_g} raw_delta={raw_delta:.1f} "
                    f"recording consumption_g={start_g} as rfid_delta_swapped",
                    level="WARNING",
                )
                swapped_slots[slot] = start_g

        if swapped_slots:
            self._trays_used -= set(swapped_slots.keys())
            for slot, consumption_g in sorted(swapped_slots.items()):
                spool_id = self._spool_id_snapshot.get(slot, 0)
                if spool_id <= 0:
                    self.log(
                        f"SPOOL_SWAP_NO_SPOOL_ID slot={slot} — cannot patch Spoolman",
                        level="WARNING",
                    )
                    continue
                result = self._spoolman_use(spool_id, consumption_g)
                if result:
                    remaining = float(result.get("remaining_weight", 0))
                    # #173 gate: our own charge, so R3 never reads it as a weigh.
                    self._disagree_ledger().saw_spoolman(spool_id, remaining, self._now_utc().isoformat())
                    self.log(
                        f"USAGE_PATCHED slot={slot} spool_id={spool_id} "
                        f"consumption_g={consumption_g:.2f} "
                        f"method=rfid_delta_swapped "
                        f"remaining={remaining:.1f} "
                        f"job_key={self._job_key}",
                        level="INFO",
                    )

        # IN-1493 / IN-1805 2c: a failed or cancelled RFID print is charged its 3MF grams times its last progress
        # (print 57: 139.25 g at 80%). Added after the runout and swap handling, which stay success-only.
        if status in self._PARTIAL_STATES and not threemf_matched_slots:
            threemf_matched_slots = self._partial_print_matches(spools_cache, status)

        slot_inputs = self._collect_print_inputs(
            trays_used=self._trays_used,
            start_snapshot=self._start_snapshot,
            end_snapshot=self._end_snapshot,
            threemf_matched_slots=threemf_matched_slots,
            spools_cache=spools_cache,
            status=status,
        )

        if not slot_inputs:
            self.log(
                f"USAGE_SKIP reason=NO_ACTIVE_SLOTS job_key={self._job_key}",
                level="INFO",
            )
            self._schedule_rfid_weight_reconcile()
            self._on_print_end()
            self._clear_active_print()
            return

        # ── DECIDE ───────────────────────────────────────────────────────
        from .consumption_engine import decide_consumption
        all_decisions = decide_consumption(
            slot_inputs,
            min_consumption_g=self.min_consumption_g,
            max_consumption_g=self.max_consumption_g,
        )
        # IN-1170: an RFID slot whose gauge moved < min while the slicer says it used >= min has a stuck gauge
        # (spool 98, 11-13: 1000 g at start and end of a 65.5 g print). The deferred RFID-wins reconcile must not
        # reset Spoolman to that gauge, or it undoes this print's charge and every hand correction.
        for d in all_decisions:
            if d.skip_reason == "RFID_DELTA_ZERO_SLICER_FALLBACK":
                self._mark_gauge_stuck(d.slot, d.spool_id)

        # Change 4 safety net: a 3mf_depleted decision in a multi-slot finish
        # context means a depleted slot is about to claim the full slicer
        # estimate instead of its split share. The runout split path is the
        # correct handler; surface this so the misattribution is visible even
        # if upstream gating did not fully prevent the scenario.
        if multi_slot_context:
            for d in all_decisions:
                if d.method == "3mf_depleted":
                    self.log(
                        f"3MF_DEPLETED_MULTI_SLOT_DETECTED slot={d.slot} "
                        f"— write proceeds; verify runout split fired upstream",
                        level="WARNING",
                    )

        # Surface RFID zero/below-min → slicer fallbacks (engine marks them via
        # skip_reason on a 3mf decision). Coarse fuel gauge produced no usable
        # delta; the slicer estimate was used instead.
        _input_by_slot = {inp.slot: inp for inp in slot_inputs}
        for d in all_decisions:
            if d.skip_reason == "RFID_SLICER":
                _inp = _input_by_slot.get(d.slot)
                self.log(
                    f"RFID_SLICER_CHARGED slot={d.slot} spool_id={d.spool_id} slicer_g={d.consumption_g:.1f} "
                    f"start_g={getattr(_inp, 'start_g', None)} end_g={getattr(_inp, 'end_g', None)} "
                    "— RFID tray covered by the 3MF: the slicer grams are charged, the gauge is only compared",
                    level="INFO",
                )
            if d.skip_reason == "RFID_DELTA_IMPLAUSIBLE_SLICER_FALLBACK":
                _inp = _input_by_slot.get(d.slot)
                self.log(
                    f"RFID_DELTA_IMPLAUSIBLE_SLICER_FALLBACK slot={d.slot} spool_id={d.spool_id} "
                    f"start_g={getattr(_inp, 'start_g', None)} end_g={getattr(_inp, 'end_g', None)} "
                    f"threemf_used_g={d.consumption_g:.1f} — gauge delta far above the slicer; charging the slicer",
                    level="WARNING",
                )
            if d.skip_reason == "RFID_DELTA_ZERO_SLICER_FALLBACK":
                _inp = _input_by_slot.get(d.slot)
                if (
                    _inp is not None
                    and _inp.start_g is not None
                    and _inp.end_g is not None
                ):
                    _rfid_delta = _inp.start_g - _inp.end_g
                else:
                    _rfid_delta = 0.0
                self.log(
                    f"RFID_DELTA_ZERO_SLICER_FALLBACK slot={d.slot} "
                    f"rfid_delta={_rfid_delta:.1f} "
                    f"threemf_used_g={d.consumption_g:.1f}",
                    level="WARNING",
                )

        for d in all_decisions:
            if d.method == "no_evidence":
                self.log(
                    f"USAGE_NO_EVIDENCE slot={d.slot} spool_id={d.spool_id} "
                    f"reason={d.skip_reason}",
                    level="INFO",
                )
                _slot_is_rfid = self._is_rfid_slot(d.slot)
                _alert_due, _active_s = self._nousage_alert_due(d.slot, status)
                if (
                    _slot_is_rfid
                    and str(d.skip_reason or "").startswith("BELOW_MIN")
                    and _alert_due
                ):
                    # RFID fuel gauge showed no usable delta and there was no
                    # slicer weight to fall back on. Not a push: the RFID
                    # weight reconciler puts the spool total right after the
                    # finish. One WARNING line so it can be counted.
                    self.log(
                        f"RFID_ZERO_DELTA_NO_SLICER slot={d.slot} "
                        f"spool_id={d.spool_id} status={status} "
                        f"active_s={_active_s:.0f} "
                        f"slicer_estimate_g={print_weight_g:.1f} "
                        f"job_key={self._job_key}",
                        level="WARNING",
                    )
                if (
                    d.skip_reason == "NO_3MF_AND_TRAY_NOT_EMPTY"
                    and not _slot_is_rfid
                    and d.spool_id is not None
                    and not _alert_due
                ):
                    self.log(
                        f"USAGE_NO_EVIDENCE_NOTIFY_SKIPPED slot={d.slot} "
                        f"spool_id={d.spool_id} status={status} "
                        f"active_s={_active_s:.0f} "
                        f"min_s={self.nousage_alert_min_seconds:.0f}",
                        level="INFO",
                    )
                if (
                    d.skip_reason == "NO_3MF_AND_TRAY_NOT_EMPTY"
                    and not _slot_is_rfid
                    and d.spool_id is not None
                    and _alert_due
                ):
                    sent = self.fiq_notify(       # IN-2056: never raises; says whether the push went out
                        "Consumption Not Recorded",
                        (
                            f"Slot {d.slot} (spool {d.spool_id}) used filament "
                            "but no slicer data or RFID delta was available to "
                            "record consumption in Spoolman."
                        ),
                        push=True,
                        push_service=self.notify_service,
                        tag=f"fiq-nousage-slot-{d.slot}",
                    )
                    if sent:
                        self.log(f"USAGE_NO_EVIDENCE_NOTIFY slot={d.slot} spool_id={d.spool_id}", level="INFO")
                    else:
                        self.log(f"USAGE_NO_EVIDENCE_NOTIFY_FAILED slot={d.slot} spool_id={d.spool_id}: not sent",
                                 level="WARNING")

        # ── EXECUTE ──────────────────────────────────────────────────────
        all_decisions, patched, failed = self._execute_writes(
            all_decisions, self._job_key
        )
        self._report_end_of_print_empties(all_decisions, slot_inputs, status)
        self._commit_gauge_owed_writes(all_decisions)
        # IN-1493 / IN-1805 2c: the part of a slicer charge the gauge didn't show is owed by the gauge; a later
        # gauge-only delta from that reading has it inside, so it comes off once.
        for d in all_decisions:
            if d.skip_reason in _RFID_SLICER_REASONS and (d.post_write_remaining is not None or self.dry_run):
                _inp = _input_by_slot.get(d.slot)
                if _inp is None or _inp.end_g is None or _inp.end_g <= 0:
                    continue
                _shown = max(0.0, _inp.start_g - _inp.end_g) if _inp.start_g is not None else 0.0
                self._record_gauge_owed(d.slot, d.spool_id, _inp.end_g, round(d.consumption_g - _shown, 2))
        self._apply_runout_zero_overrides(all_decisions)
        for _sid, (_slot, _drop, _slicer) in (getattr(self, "_finish_tracking", None) or {}).items():
            self._disagree_note_print(_slot, _sid, _drop, _slicer)
        self._finish_tracking = {}

        # ── FINALIZE ─────────────────────────────────────────────────────
        if self._job_key and failed == 0:
            self._seen_job_keys[self._job_key] = True
            while len(self._seen_job_keys) > MAX_SEEN_JOBS:
                self._seen_job_keys.popitem(last=False)
            self._persist_seen_job_keys()

        written = [d for d in all_decisions if d.method != "no_evidence"]
        total_consumed = sum(d.consumption_g for d in written)
        self.log(
            f"USAGE_SUMMARY job_key={self._job_key} task={task_name} "
            f"status={status} patched={patched} failed={failed} "
            f"total_consumed_g={total_consumed:.1f} "
            f"slicer_estimate_g={print_weight_g:.1f}",
            level="INFO",
        )

        self._write_print_history(all_decisions, task_name, status, print_weight_g)

        # Schedule RFID reconciler (60s defer)
        self._schedule_rfid_weight_reconcile()

        if status not in self._FAILED_STATES:
            self._last_processed_job_key = self._job_key

        # ── NOTIFY ───────────────────────────────────────────────────────
        self._send_notification(
            all_decisions, task_name, status, print_weight_g,
            job_key=self._job_key,
        )

        self._print_start_time = None
        self._end_snapshot = {}
        self._on_print_end()
        self._clear_active_print()

    # ── Phase 3: debug logging, swap detection, rehydrate ──────────

    def _on_spool_id_change(self, entity, attribute, old, new, kwargs):
        """Log spool mapping changes during active print for diagnostics."""
        if not self._lifecycle_phase3:
            return
        if not self._print_active:
            return
        # Startup suppression
        if self._startup_suppress_until and datetime.datetime.utcnow() < self._startup_suppress_until:
            return
        # Log for diagnostics only — Bambu P1S does not support mid-print
        # spool changes, so any spool_id helper change during print is a
        # reconciler correction, not a physical swap.
        self.log(
            f"SPOOL_ID_CHANGED_DURING_PRINT entity={entity} old={old} "
            f"new={new} (no action — reconciler correction, not physical swap)",
            level="DEBUG",
        )

    def _rehydrate_print_state(self):
        """Restore print-active state if printer is mid-print (replaces automation G).

        Also: a print that ENDED (any terminal state) while AppDaemon was down leaves print_active on and the job
        open, and no status change will ever arrive for it. When the printer reads a terminal state and
        print_active is still on, restore the job the same way and close it once through the same steps as a
        terminal state reached from a non-running state (seen_job_keys dedups a job that was already written)."""
        try:
            current_status = str(self.get_state(self._print_status_entity) or "").strip().lower()
        except Exception:
            return
        finished_while_down = False
        if current_status not in ("running", "printing", "pause", "paused"):
            if current_status not in self._TERMINAL_STATES or not self._helper_print_active():
                return
            finished_while_down = True
        self._print_active = True
        if finished_while_down:
            self.log(f"REHYDRATE_FINISHED_WHILE_DOWN status={current_status} — closing the open job",
                     level="WARNING")
        else:
            self.log(f"REHYDRATE_PRINT_ACTIVE status={current_status}", level="INFO")
            try:
                self.call_service(
                    "input_boolean/turn_on",
                    entity_id=self._print_active_entity,
                )
            except Exception as e:
                self.log(f"REHYDRATE: Failed to set print_active: {e}", level="WARNING")
        # Phase 1: rebuild start snapshot
        recovered = False   # start weights came from the helper (taken at print start), not rebuilt now
        if self._lifecycle_phase1:
            task_name = str(self.get_state(self._task_name_entity) or "")
            helper_key = str(self.get_state(self._job_key_entity) or "").strip()
            # IN-1698: the helpers can still hold the previous print's job (the apps were
            # blind when this print started). Then neither its key nor its start weights apply.
            helper_stale = self._helper_job_is_stale(helper_key, task_name)
            if not helper_stale and self._helper_key_predates_print(helper_key, task_name):
                # IN-1749: same file name, but the key was minted before this print started.
                helper_stale = True
            # Try to recover from HA helper first
            if not helper_stale:
                recovered = self._recover_start_snapshot_from_helper()
            if not recovered:
                self._start_snapshot = self._build_start_snapshot()
                self._write_start_json_helper()
                self.log(
                    f"REHYDRATE_START_SNAPSHOT_REBUILT from fuel gauges: {self._start_snapshot}",
                    level="INFO",
                )
            # Seed active trays — _trays_used starts empty, populated by tray change events
            self._seed_active_trays()
            self._rehydrated = True
            self.log("REHYDRATE_FLAG_SET reason=tray_timing_invalid", level="INFO")

            # Read full job_key from HA helper — it holds the timestamp-suffixed key
            # and survives AppDaemon restarts. Only fall back to task_name if empty.
            # IMPORTANT: do NOT overwrite the helper when it already has the correct key.
            if self._job_key:
                self.log(
                    "REHYDRATE_SUPPRESSED: live job_key already set "
                    f"({self._job_key}), ignoring helper value",
                    level="DEBUG",
                )
            elif helper_stale:
                self._job_key = self._new_job_key(task_name)
                self.log(
                    f"REHYDRATE_JOB_KEY_MISMATCH helper={helper_key} live={task_name.strip()} "
                    f"— new job_key={self._job_key}",
                    level="WARNING",
                )
                self._write_job_key_helper()
            elif helper_key and helper_key not in ("unknown", "unavailable"):
                self._job_key = helper_key
                self.log(
                    f"REHYDRATE_JOB_KEY_FROM_HELPER job_key={self._job_key}",
                    level="INFO",
                )
            else:
                self._job_key = task_name.replace(" ", "_")
                self.log(
                    f"REHYDRATE_JOB_KEY_FROM_TASK_NAME job_key={self._job_key}",
                    level="INFO",
                )
                self._write_job_key_helper()
            # Record the open job's task name (used by _is_different_job) only
            # when the restored key really belongs to the task now printing.
            _task = task_name.strip()
            if (
                not self._job_task_name
                and _task not in ("", "unknown", "unavailable")
                and self._job_key.startswith(_task.replace(" ", "_"))
            ):
                self._job_task_name = _task
            restored = self._load_active_print(self._job_key)
            if restored is not None:
                # Rehydrate mid-print (AppDaemon restart): keep the stale-weight anchor (IN-1178).
                if restored.get("task_seen_ts") is not None and getattr(self, "_task_seen_ts", None) is None:
                    self._task_seen_ts = restored["task_seen_ts"]
                self._threemf_data = restored["threemf_data"]
                self._threemf_source_mtime = 0.0
                if self._threemf_data is not None:
                    self._threemf_from_disk_restore = True
                    fname = restored.get("threemf_file")
                    if fname:
                        self._threemf_filename = fname
                        self._write_threemf_sensor()
                        self.log(
                            f"REHYDRATE_THREEMF_FILENAME filename={fname}",
                            level="INFO",
                        )
                        _3mf_fname = fname.replace(".slice_info.config", ".3mf") if fname.endswith(".slice_info.config") else fname
                        _cache_path = self._find_cache_file(_3mf_fname)
                        if _cache_path:
                            _mw_meta = parse_3mf_metadata(_cache_path)
                            self._write_makerworld_sensors(
                                makerworld_url=_mw_meta.get("makerworld_url"),
                                title=_mw_meta.get("title"),
                            )
                            self.log(f"MW_RESULT url={_mw_meta.get('makerworld_url')} title={_mw_meta.get('title')}", level="INFO")
                        else:
                            self.log(f"MW_SKIP file={_3mf_fname} bambulab={bool(self._bambulab_cache_path)} exists=False", level="INFO")
                # Union (not replace) so any live tray tracking that occurred
                # before this rehydrate is preserved alongside the disk snapshot.
                if restored["trays_used"]:
                    self._trays_used |= set(restored["trays_used"])
                if restored["spool_id_snapshot"]:
                    self._spool_id_snapshot = restored["spool_id_snapshot"]
                if restored.get("print_start_time") is not None:
                    if self._print_start_time is None:
                        self._print_start_time = restored["print_start_time"]
                        self.log(
                            f"REHYDRATE_PRINT_START_TIME t={self._print_start_time:.0f}",
                            level="DEBUG",
                        )
                    else:
                        self.log(
                            "REHYDRATE_SUPPRESSED: live start_time already set, "
                            "ignoring disk value",
                            level="DEBUG",
                        )
            # Try cache for 3MF if disk restore didn't have it
            if self.threemf_enabled and self._threemf_data is None:
                if self._try_cache_3mf():
                    self.log("3MF_CACHE_REHYDRATE_HIT", level="INFO")
                else:
                    self.log("3MF_CACHE_REHYDRATE_MISS", level="INFO")
        if finished_while_down:
            # Let HA's entities settle after the restart, then finish through the normal path.
            # IN-1236: say whether the start weights survived; a snapshot rebuilt now reads the gauges AFTER the print.
            self.run_in(self._finish_after_rehydrate, 10, status=current_status, start_recovered=recovered)

    def _helper_job_is_stale(self, helper_key, task_name) -> bool:
        """True when the job-key helper holds a key, the live task name is readable, and the
        key was not built for that task: the helper is left over from an earlier print.
        An unreadable task name proves nothing, so the helper is trusted as before."""
        task = task_name.strip()
        if not helper_key or helper_key in ("unknown", "unavailable"):
            return False
        if task in ("", "unknown", "unavailable"):
            return False
        return not self._job_key_is_for_task(helper_key, task)

    # Key epochs are taken by AppDaemon a moment after the printer's own start; allow for that and clock skew.
    _KEY_START_TOLERANCE_S = 300

    def _printer_start_epoch(self):
        """The printer's reported start of the live print as epoch seconds; None when unreadable."""
        try:
            raw = str(self.get_state(self._printer_start_time_entity) or "").strip()
            if not raw or raw in ("unknown", "unavailable", "none", "None"):
                return None
            dt = datetime.datetime.fromisoformat(raw.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=datetime.timezone.utc)
            return dt.timestamp()
        except Exception:
            return None

    def _helper_key_predates_print(self, helper_key, task_name) -> bool:
        """IN-1749: True when the key's epoch suffix is clearly earlier than the live print's
        start, so a same-name key left from an earlier print is not reused. Only a key minted by
        _new_job_key counts: exactly '<task part>_<10 digits>'. The empty-helper fallback key
        (task part alone, e.g. 'Bracket_Plate_1'), any other key, or an unreadable printer
        start proves nothing and is trusted as before."""
        prefix = task_name.replace(" ", "_") + "_"
        if not helper_key.startswith(prefix):
            return False
        suffix = helper_key[len(prefix):]
        if len(suffix) != 10 or not (suffix.isascii() and suffix.isdigit()):
            return False
        start = self._printer_start_epoch()
        if start is None:
            return False
        return int(suffix) < start - self._KEY_START_TOLERANCE_S

    def _recover_start_snapshot_from_helper(self) -> bool:
        """Load the start weights saved in the start-JSON helper at print start. True when loaded."""
        try:
            raw = str(self.get_state(self._start_json_entity) or "").strip()
            if not raw or raw in ("{}", "unknown", "unavailable"):
                return False
            parsed = json.loads(raw)
            if not isinstance(parsed, dict) or not parsed:
                return False
            self._start_snapshot = {int(k): float(v) for k, v in parsed.items()}
        except Exception as e:
            self.log(f"REHYDRATE: Failed to recover start_json: {e}", level="WARNING")
            return False
        self.log(
            f"REHYDRATE_START_SNAPSHOT_RECOVERED from helper: {self._start_snapshot}",
            level="INFO",
        )
        # Only RFID slots — non-RFID Spoolman fallback of 0.0
        # is valid (startup race), not implausible.
        implausible = [
            slot for slot, g in self._start_snapshot.items()
            if g == 0.0
            and self._is_rfid_slot(slot)
            and self._read_spool_id(slot) > 0
            and self._is_tray_physically_present(slot)
        ]
        for slot in implausible:
            self.log(
                f"SNAPSHOT_IMPLAUSIBLE_REHYDRATE slot={slot} "
                f"spool_id={self._read_spool_id(slot)} "
                f"— removed from recovered snapshot "
                f"(fuel gauge stale in helper)",
                level="WARNING",
            )
            del self._start_snapshot[slot]
        return True

    def _write_job_key_helper(self):
        """Write self._job_key to the HA job-key helper (survives AppDaemon restarts)."""
        try:
            self.call_service(
                "input_text/set_value",
                entity_id=self._job_key_entity,
                value=self._job_key,
            )
        except Exception as e:
            self.log(f"LIFECYCLE: Failed to write job_key helper: {e}", level="WARNING")

    def _helper_print_active(self) -> bool:
        try:
            return str(self.get_state(self._print_active_entity) or "").strip().lower() == "on"
        except Exception:
            return False

    def _finish_after_rehydrate(self, kwargs):
        """The deferred close for a print that ended while AppDaemon was down: the same steps as the
        PRINT_FINISH_FROM_NON_RUNNING branch (end tray tracking, then phase 2 finish or phase 1 end). Skips if a new
        print began meanwhile (that path closes the old job itself) or the job was already closed."""
        status = str(kwargs.get("status") or "").strip().lower()
        try:
            now = str(self.get_state(self._print_status_entity) or "").strip().lower()
        except Exception:
            now = ""
        if not self._print_active or now not in self._TERMINAL_STATES:
            self.log(f"REHYDRATE_FINISH_SKIP status_now={now!r} print_active={self._print_active}", level="INFO")
            return
        self.log(f"REHYDRATE_FINISH_RUN status={status} job_key={self._job_key}", level="INFO")
        self._end_tray_tracking()
        if self._lifecycle_phase2 and not kwargs.get("start_recovered"):
            # IN-1236: no start weights from print start. A finish now would compare post-print gauges with
            # themselves and write ~0 g as if the job were done. Close the job without a Spoolman write instead.
            self.log(f"REHYDRATE_FINISH_NO_START_WEIGHTS job_key={self._job_key} status={status} "
                     "— closing without a usage write", level="WARNING")
            self._on_print_end()
        elif self._lifecycle_phase2:
            self._on_print_finish(status)
        elif self._lifecycle_phase1:
            self._on_print_end()

    def _on_ha_start(self, event_name, data, kwargs):
        """Handle HA restart while AppDaemon is running (replaces automation G)."""
        self._rehydrate_print_state()

    def _summarize_tray_times(self):
        result = {}
        for slot, segments in self._tray_active_times.items():
            total = 0.0
            for seg in segments:
                start = seg.get("start")
                end = seg.get("end")
                if start and end:
                    total += (end - start).total_seconds()
            if total > 0:
                result[slot] = round(total, 1)
        return result

    def _filter_trays_by_duration(self, trays_used):
        """Filter trays_used to only include slots with total active time >= threshold.

        Brief activations during filament load/purge sequences (< min_tray_active_seconds)
        are excluded to prevent phantom consumption tracking.
        Slots with no recorded segments (e.g. seeded at start) are always kept.
        """
        if not self._tray_active_times:
            return trays_used
        if self._rehydrated:
            self.log("TRAY_FILTER_SKIPPED reason=rehydrated_print", level="INFO")
            return trays_used
        filtered = set()
        for slot in trays_used:
            segments = self._tray_active_times.get(slot, [])
            if not segments:
                # No timing data — slot was seeded at start, keep it
                filtered.add(slot)
                continue
            total = sum(
                (s["end"] - s["start"]).total_seconds()
                for s in segments if s.get("end") and s.get("start")
            )
            if total >= self.min_tray_active_seconds:
                filtered.add(slot)
        return filtered

    def _get_access_code(self):
        # Only from the app's args (AppDaemon secrets). Never read an HA helper:
        # a code kept in HA state is readable by every HA user (IN-1197).
        code = str(self.args.get("printer_access_code", "")).strip()
        return code or None

    def _cache_search_dirs(self) -> list:
        """Directories ha-bambulab writes print files to, in lookup order.

        Two layouts exist and both must keep working:
          old: <bambulab_cache_path>/<n>-<task>.{gcode,3mf,slice_info.config}
          new: <parent of bambulab_cache_path>/<n>-<task>.gcode.{gcode,3mf,slice_info.config}
        The new layout drops the trailing ``cache/`` directory, so the parent
        of the configured path is searched second. No config change needed.
        """
        cache_path = str(self._bambulab_cache_path or "").strip()
        if not cache_path:
            return []
        normalized = cache_path.rstrip("/") or cache_path
        dirs = [normalized]
        parent = os.path.dirname(normalized)
        if parent and parent != normalized:
            dirs.append(parent)
        return dirs

    def _find_cache_file(self, filename: str) -> str:
        """Return the full path of `filename` in the ha-bambulab cache, or ""."""
        if not filename:
            return ""
        for directory in self._cache_search_dirs():
            candidate = os.path.join(directory, filename)
            if os.path.exists(candidate):
                return candidate
        return ""

    def _try_cache_3mf(self) -> bool:
        """Attempt to read slice_info.config from ha-bambulab local cache.

        Handles both ha-bambulab layouts (see `_cache_search_dirs`):
          old: gcode `<n>-<task>.gcode`       → `<n>-<task>.slice_info.config`
          new: gcode `<n>-<task>.gcode.gcode` → `<n>-<task>.gcode.slice_info.config`

        Returns True and sets self._threemf_data on cache hit.
        Returns False on any miss or error — caller must fall through to FTPS.
        """
        try:
            if not self._cache_search_dirs():
                return False

            gcode_file = str(
                self.get_state(self._gcode_file_entity) or ""
            ).strip()
            if gcode_file in ("", "unavailable", "unknown"):
                self.log("3MF_CACHE_MISS reason=gcode_entity_unavailable", level="INFO")
                return False

            if not gcode_file.endswith(".gcode"):
                self.log(f"3MF_CACHE_MISS reason=unexpected_gcode_format file={gcode_file}", level="INFO")
                return False
            stem = gcode_file[:-6]  # strip ".gcode"

            dash_idx = stem.find("-")
            if dash_idx == -1:
                self.log(f"3MF_CACHE_MISS reason=no_plate_id_prefix file={gcode_file}", level="INFO")
                return False
            cached_task = stem[dash_idx + 1:]

            current_task = str(
                self.get_state(self._task_name_entity) or ""
            ).strip()
            if current_task in ("", "unavailable", "unknown"):
                self.log("3MF_CACHE_MISS reason=task_name_unavailable", level="INFO")
                return False

            # New layout: the gcode file is `<n>-<task>.gcode.gcode`, so the
            # stem still carries one ".gcode" after the task name.
            task_candidates = {cached_task}
            if cached_task.endswith(".gcode"):
                task_candidates.add(cached_task[:-6])
            if current_task not in task_candidates:
                self.log(
                    f"3MF_CACHE_MISS reason=task_mismatch "
                    f"cached={cached_task!r} current={current_task!r}",
                    level="INFO",
                )
                return False

            slice_filename = stem + ".slice_info.config"
            full_path = self._find_cache_file(slice_filename)

            if not full_path:
                self.log(
                    f"3MF_CACHE_MISS reason=file_not_found file={slice_filename} "
                    f"searched={self._cache_search_dirs()}",
                    level="INFO",
                )
                return False
            # Siblings (other plates) live next to the file that was found.
            cache_path = os.path.dirname(full_path)

            file_mtime = os.path.getmtime(full_path)
            start_time = getattr(self, "_print_start_time", None) or 0
            if file_mtime < start_time - 60:
                self.log(
                    f"3MF_CACHE_MISS reason=stale "
                    f"mtime={file_mtime:.0f} print_start={start_time:.0f}",
                    level="INFO",
                )
                return False

            filaments = parse_slice_info_file(full_path)
            if not filaments:
                self.log(f"3MF_CACHE_MISS reason=no_filaments path={full_path}", level="INFO")
                return False

            # Glob for additional plates in the same job — multi-plate prints produce
            # one slice_info.config per plate; merge all within the mtime window.
            # Use the project-ID prefix from the gcode filename to scope sibling search
            # to files belonging to the same project upload. The task name alone is
            # unreliable because MakerWorld uploads commonly share generic profile names
            # like "0.2mm layer, 2 walls, 15% infill".
            prefix = stem[:dash_idx]  # everything before the first dash in the gcode stem
            pattern = os.path.join(cache_path, f"{glob.escape(prefix)}-*.slice_info.config")
            candidates = glob.glob(pattern)
            additional_paths = [
                p for p in candidates
                if os.path.abspath(p) != os.path.abspath(full_path)
                and os.path.getmtime(p) >= start_time - 60
            ]
            merged = list(filaments)
            for extra_path in additional_paths:
                try:
                    extra_filaments = parse_slice_info_file(extra_path)
                except Exception as e:
                    self.log(
                        f"3MF_CACHE_SIBLING_PARSE_ERROR path={extra_path} err={e!r}",
                        level="WARNING",
                    )
                    continue
                if not extra_filaments:
                    continue
                for ef in extra_filaments:
                    idx = ef.get("tray_info_idx", "")
                    existing = next((m for m in merged if m.get("tray_info_idx", "") == idx), None)
                    if existing is None:
                        merged.append(ef)
                    elif ef["used_g"] > existing["used_g"]:
                        merged[merged.index(existing)] = ef
            if additional_paths:
                plate_paths = [os.path.basename(full_path)] + [os.path.basename(p) for p in additional_paths]
                self.log(
                    f"3MF_CACHE_MULTI_PLATE plate_count={len(plate_paths)} "
                    f"paths={plate_paths}",
                    level="INFO",
                )

            self._threemf_data = merged
            self._threemf_source_mtime = os.path.getmtime(full_path)
            self._threemf_filename = os.path.basename(full_path)
            self._write_threemf_sensor()
            _3mf_path = full_path.replace(".slice_info.config", ".3mf") if full_path.endswith(".slice_info.config") else full_path
            mw_meta = parse_3mf_metadata(_3mf_path) if THREEMF_AVAILABLE and os.path.exists(_3mf_path) else {}
            self._write_makerworld_sensors(
                makerworld_url=mw_meta.get("makerworld_url"),
                title=mw_meta.get("title"),
            )
            self._threemf_from_disk_restore = False
            total_g = sum(f["used_g"] for f in merged)
            self.log(
                f"3MF_CACHE_HIT path={full_path} filaments={len(merged)} "
                f"total_g={total_g:.2f}",
                level="INFO",
            )
            self._persist_active_print()
            return True

        except Exception as e:
            self.log(f"3MF_CACHE_ERROR reason={e}", level="WARNING")
            return False

    def _fetch_3mf_background(self, kwargs):
        """Gather state on event loop, dispatch FTPS work to background thread."""
        attempt = kwargs.get("attempt", 1)
        cache_retry = kwargs.get("cache_retry", False)
        max_attempts = 4

        # Double-write guard: if _threemf_data was set externally, skip everything.
        # Exception: if data came from a single-plate disk restore, allow cache
        # re-check to merge any additional plates found since the restore.
        if self._threemf_data is not None:
            if self._threemf_from_disk_restore:
                self.log("3MF_CACHE_DISK_RESTORE_RECHECK — running cache check", level="INFO")
                if self._try_cache_3mf():
                    return
                # Cache miss: fall through to FTPS
            else:
                self.log("3MF_CACHE_ALREADY_SET — skipping FTPS", level="INFO")
                return

        if attempt == 1:
            # Try ha-bambulab cache (local file, zero network)
            if self._try_cache_3mf():
                return
            if not cache_retry:
                # First call: schedule one cache retry at t=30 before FTPS
                self.log("3MF_CACHE_MISS — scheduling cache retry in 20s", level="INFO")
                self.run_in(self._fetch_3mf_background, 20, cache_retry=True)
                return
            # cache_retry=True: second attempt also missed — proceed to FTPS
            self._threemf_data = None
            self._threemf_source_mtime = 0.0
            self._threemf_filename = None
            self._write_threemf_sensor()

        access_code = self._get_access_code()
        if not access_code:
            self.log("3MF_FETCH: No access code available", level="ERROR")
            return

        task_name = str(self.get_state(self._task_name_entity) or "")

        if not self.printer_ip:
            self.log("3MF_FETCH: printer_ip not configured", level="WARNING")
            return

        method = self.threemf_fetch_method
        self.log(
            f"3MF_FETCH: attempt {attempt}/{max_attempts} method={method} "
            f"for task={task_name}",
            level="INFO",
        )

        t = threading.Thread(
            target=self._fetch_3mf_thread,
            kwargs={
                "attempt": attempt,
                "access_code": access_code,
                "task_name": task_name,
                "printer_ip": self.printer_ip,
                "ftps_port": self.printer_ftps_port,
                "method": method,
                "job_key": self._job_key,
                "plate_hint": self._plate_hint(),
            },
            daemon=True,
            name=f"3mf-fetch-{attempt}",
        )
        t.start()

    def _plate_hint(self):
        """Plate number the printer says it is printing (plate_<n> in the gcode path), or None."""
        try:
            return plate_index_from_name(self.get_state(self._gcode_file_entity))
        except Exception:
            return None

    def _fetch_3mf_thread(self, attempt, access_code, task_name,
                           printer_ip, ftps_port, method, job_key, plate_hint=None):
        """Background thread: blocking FTPS I/O + parse.

        No AppDaemon API calls (get_state, call_service, log) — those are
        not thread-safe.  Delivers result to event loop via run_in.
        """
        result = {
            "job_key": job_key,
            "attempt": attempt,
            "status": None,
            "filaments": None,
            "filename": None,
            "found_dir": None,
            "file_count": 0,
            "task_name": task_name,
            "plate_hint": plate_hint,
            "plates": [],
            "file_list": [],
            "error": None,
            "timing": {},
        }

        t0 = time.monotonic()
        conn = None
        try:
            if method == "native":
                conn = ftps_connect(printer_ip, access_code, ftps_port)
                t_connect = time.monotonic()
                result["timing"]["connect"] = t_connect - t0

                file_list, found_dir = ftps_list_cache_native(conn)
                t_list = time.monotonic()
                result["timing"]["list"] = t_list - t_connect
                result["file_count"] = len(file_list)
                result["file_list"] = file_list

                if not file_list:
                    result["status"] = "no_files"
                    return

                best_file = find_best_3mf(file_list, task_name)
                if not best_file:
                    result["status"] = "no_match"
                    return

                result["filename"] = best_file
                result["found_dir"] = found_dir

                with tempfile.TemporaryDirectory() as tmp_dir:
                    local_path = ftps_download_native(
                        conn, found_dir, best_file,
                        os.path.join(tmp_dir, best_file),
                    )
                    t_download = time.monotonic()
                    result["timing"]["download"] = t_download - t_list

                    if not local_path:
                        result["status"] = "download_failed"
                        return

                    filaments = parse_3mf_filaments(local_path)
                    result["plates"] = parse_3mf_plates(local_path)
                    result["mw_meta"] = parse_3mf_metadata(local_path)
                    result["threemf_mtime"] = os.path.getmtime(local_path)
                    result["timing"]["parse"] = time.monotonic() - t_download

                if not filaments:
                    result["status"] = "no_filaments"
                    return

                result["status"] = "success"
                result["filaments"] = filaments

            else:
                # curl subprocess path
                file_list, found_dir = ftps_list_cache(
                    printer_ip, access_code, ftps_port
                )
                t_list = time.monotonic()
                result["timing"]["list"] = t_list - t0
                result["file_count"] = len(file_list)
                result["file_list"] = file_list

                if not file_list:
                    result["status"] = "no_files"
                    return

                best_file = find_best_3mf(file_list, task_name)
                if not best_file:
                    result["status"] = "no_match"
                    return

                result["filename"] = best_file
                result["found_dir"] = found_dir

                with tempfile.TemporaryDirectory() as tmp_dir:
                    local_path = ftps_download_3mf(
                        printer_ip, access_code, best_file,
                        tmp_dir, ftps_port, directory=found_dir,
                    )
                    t_download = time.monotonic()
                    result["timing"]["download"] = t_download - t_list

                    if not local_path:
                        result["status"] = "download_failed"
                        return

                    filaments = parse_3mf_filaments(local_path)
                    result["plates"] = parse_3mf_plates(local_path)
                    result["mw_meta"] = parse_3mf_metadata(local_path)
                    result["threemf_mtime"] = os.path.getmtime(local_path)
                    result["timing"]["parse"] = time.monotonic() - t_download

                if not filaments:
                    result["status"] = "no_filaments"
                    return

                result["status"] = "success"
                result["filaments"] = filaments

        except Exception as e:
            result["status"] = "error"
            result["error"] = str(e)
        finally:
            result["timing"]["total"] = time.monotonic() - t0
            if conn is not None:
                try:
                    conn.quit()
                except Exception:
                    try:
                        conn.close()
                    except Exception:
                        pass
            # Deliver result to event loop
            self.run_in(self._on_3mf_fetched, 0, fetch_result=result)

    def _on_3mf_fetched(self, kwargs):
        """Event loop callback: process 3MF fetch result from background thread."""
        result = kwargs.get("fetch_result", {})
        job_key = result.get("job_key")
        attempt = result.get("attempt", 1)
        status = result.get("status")
        task_name = result.get("task_name", "")
        max_attempts = 4
        retry_delays = [15, 45, 90]

        # Stale job check — a new print may have started during fetch
        if job_key != self._job_key:
            self.log(
                f"3MF_FETCH_STALE fetched_for={job_key} "
                f"current={self._job_key} — discarding",
                level="INFO",
            )
            return

        # Log timing
        timing = result.get("timing", {})
        file_count = result.get("file_count", 0)
        t_parts = []
        for key in ("connect", "list", "download", "parse"):
            if key in timing:
                t_parts.append(f"{key}={timing[key]:.1f}s")
        total = timing.get("total", 0)
        self.log(
            f"3MF_TIMING {' '.join(t_parts)} total={total:.1f}s "
            f"files={file_count} status={status} attempt={attempt}",
            level="INFO",
        )

        if status == "success":
            filaments = result["filaments"]
            best_file = result["filename"]
            found_dir = result["found_dir"]
            mw_meta = result.get("mw_meta", {})
            # IN-1159: a file whose total is far from the printer's own weight for this job is
            # not this print's. Drop it, so the finish-time cache lookup can find the right one.
            # print_weight state and last_changed are read together. Stale = it last changed
            # more than 60 s before this job's task name was first seen (IN-1178).
            _pw = self.get_state(self._print_weight_entity, attribute="all")
            if isinstance(_pw, dict):
                _pw_raw, _pw_changed = _pw.get("state"), _parse_ha_ts(_pw.get("last_changed"))
            else:
                _pw_raw, _pw_changed = _pw, None
            try:
                print_weight_g = float(_pw_raw or 0)
            except (TypeError, ValueError):
                print_weight_g = 0.0
            task_seen = getattr(self, "_task_seen_ts", None)
            weight_stale = weight_is_stale(_pw_changed, task_seen)
            if weight_stale:
                self.log(
                    f"3MF_WEIGHT_STALE print_weight={print_weight_g:g} "
                    f"changed={_pw_changed:.0f} task_seen={task_seen:.0f}",
                    level="INFO",
                )
                # The task/file-name match stays mandatory: no task name = no proof = discard.
                if not task_name or not find_best_3mf([best_file], task_name):
                    self.log(
                        f"3MF_NAME_MISMATCH file={best_file} task={task_name} "
                        f"— weight stale and name differs, discarding",
                        level="WARNING",
                    )
                    self._persist_active_print(threemf_unavailable=True)
                    return
            # Multi-plate file: use only the plate being printed (explicit index, else the
            # one plate whose weight fits). Stale weight: explicit index only.
            plates = result.get("plates") or []
            plate, plate_reason = select_plate(
                plates, 0 if weight_stale else print_weight_g, result.get("plate_hint")
            )
            if plate is not None and plate["filaments"]:
                filaments = plate["filaments"]
                self.log(
                    f"PLATE_SELECTED plate={plate['index']} reason={plate_reason} "
                    f"file={best_file} plate_total_g={plate['total_g']:.2f}",
                    level="INFO",
                )
            if weight_stale:
                if len(plates) > 1 and plate is None:
                    self.log(
                        f"3MF_WEIGHT_MISMATCH file={best_file} task={task_name} "
                        f"multi-plate, stale weight and no plate hint "
                        f"— not this print's file, discarding",
                        level="WARNING",
                    )
                    self._persist_active_print(threemf_unavailable=True)
                    return
                mismatch = ""
            else:
                mismatch = slicer_weight_mismatch(
                    sum(f["used_g"] for f in filaments), print_weight_g
                )
            if mismatch:
                self.log(
                    f"3MF_WEIGHT_MISMATCH file={best_file} task={task_name} {mismatch} "
                    f"— not this print's file, discarding",
                    level="WARNING",
                )
                self._persist_active_print(threemf_unavailable=True)
                return
            self._threemf_data = filaments
            self._threemf_source_mtime = result.get("threemf_mtime", 0.0)
            self._threemf_filename = best_file
            self._write_threemf_sensor()
            self._write_makerworld_sensors(
                makerworld_url=mw_meta.get("makerworld_url"),
                title=mw_meta.get("title"),
            )
            self._threemf_from_disk_restore = False
            total_g = sum(f["used_g"] for f in filaments)
            self.log(
                f"3MF_PARSED file={best_file} dir={found_dir} "
                f"filaments={len(filaments)} total_g={total_g:.2f} "
                f"breakdown="
                f"{[(f['index'], f['used_g'], f['color_hex'], f['material']) for f in filaments]}",
                level="INFO",
            )
            self._persist_active_print()
            return

        # ── failure paths ────────────────────────────────────────────
        if status == "no_files":
            if attempt < max_attempts:
                delay = retry_delays[attempt - 1]
                self.log(
                    f"3MF_FETCH: No .3mf files found (attempt {attempt}), "
                    f"retrying in {delay}s",
                    level="WARNING",
                )
                self.run_in(
                    self._fetch_3mf_background, delay, attempt=attempt + 1
                )
                return
            self.log(
                "3MF_FETCH: No .3mf files found after all retries",
                level="WARNING",
            )
            self._persist_active_print(threemf_unavailable=True)

        elif status == "no_match":
            file_list = result.get("file_list", [])
            self.log(
                f"3MF_FETCH: No match for task={task_name} "
                f"in {len(file_list)} files (first: {file_list[:5]})",
                level="WARNING",
            )
            self._persist_active_print(threemf_unavailable=True)

        elif status == "download_failed":
            best_file = result.get("filename", "")
            if attempt < max_attempts:
                delay = retry_delays[attempt - 1]
                self.log(
                    f"3MF_FETCH: Download failed (attempt {attempt}), "
                    f"retrying in {delay}s",
                    level="WARNING",
                )
                self.run_in(
                    self._fetch_3mf_background, delay, attempt=attempt + 1
                )
                return
            self.log(
                f"3MF_FETCH: Download failed for {best_file} "
                f"after all retries",
                level="ERROR",
            )
            self._persist_active_print(threemf_unavailable=True)

        elif status == "no_filaments":
            best_file = result.get("filename", "")
            self.log(
                f"3MF_FETCH: No filament data in {best_file}",
                level="WARNING",
            )
            self._persist_active_print(threemf_unavailable=True)

        elif status == "error":
            error = result.get("error", "unknown")
            self.log(
                f"3MF_FETCH_ERROR attempt={attempt} error={error}",
                level="ERROR",
            )
            if attempt < max_attempts:
                delay = retry_delays[attempt - 1]
                self.log(
                    f"3MF_FETCH: Connection failed (attempt {attempt}), "
                    f"retrying in {delay}s",
                    level="WARNING",
                )
                self.run_in(
                    self._fetch_3mf_background, delay, attempt=attempt + 1
                )
            else:
                self.log(
                    "3MF_FETCH: All attempts failed",
                    level="ERROR",
                )
                self._persist_active_print(threemf_unavailable=True)

    def _fetch_spools_cache(self):
        """Batch-fetch all spools from Spoolman. Returns {spool_id: spool_dict}."""
        try:
            raw = self._spoolman_get("/api/v1/spool?limit=1000")
            if isinstance(raw, list):
                spools = raw
            elif isinstance(raw, dict):
                spools = raw.get("items", raw.get("results", []))
            else:
                return {}
            return {int(s.get("id", 0)): s for s in spools if s.get("id")}
        except Exception as e:
            self.log(f"SPOOLMAN_BATCH_FETCH_FAILED: {e}", level="WARNING")
            return {}

    def _tray_reads_empty(self, entity):
        """True when the tray sensor says the tray holds no filament (state Empty or attribute empty)."""
        if str(self.get_state(entity) or "").strip().lower() == "empty":
            return True
        return self.get_state(entity, attribute="empty") is True

    def _build_slot_data(self, spools_cache=None):
        slot_data = {}
        for slot, entity in self._tray_entity_by_slot.items():
            try:
                spool_id = self._read_spool_id(slot)

                # IN-1497: a tray that reads Empty (a run-out) may report colour #00000000. That is the empty-tray
                # placeholder, not its spool's colour (it normalises to black), so it is not read as one: the bound
                # spool's Spoolman colour stands in, and the matcher prefers a live tray. A real colour an empty
                # tray still reports is kept.
                empty = self._tray_reads_empty(entity)
                tray_color = self.get_state(entity, attribute="color") or ""
                if empty and str(tray_color).strip().lstrip("#") == EMPTY_TRAY_COLOR:
                    tray_color = ""
                tray_type = self.get_state(entity, attribute="type") or ""
                # IN-2072: likewise its type. A removed tray reads type "Empty", never blank (README "Tray states").
                # "Empty" is no material: read as one it blocks the Spoolman fallback, and the 3MF can't match the slot.
                if str(tray_type).strip().lower() == EMPTY_TRAY_TYPE:
                    tray_type = ""
                color = normalize_color_hex(tray_color)
                material = normalize_material(tray_type)

                if not color and spool_id > 0:
                    try:
                        spoolman_color = (
                            self.get_state(
                                f"{self.spoolman_sensor_prefix}{spool_id}",
                                attribute="color_hex",
                            )
                            or ""
                        )
                        color = normalize_color_hex(spoolman_color)
                    except Exception:
                        pass
                if not material and spool_id > 0:
                    try:
                        spoolman_mat = (
                            self.get_state(
                                f"{self.spoolman_sensor_prefix}{spool_id}",
                                attribute="material",
                            )
                            or ""
                        )
                        material = normalize_material(spoolman_mat)
                    except Exception:
                        pass

                # Extract lot_nr color for fallback matching
                lot_nr_color = ""
                if spool_id > 0:
                    try:
                        cached = (spools_cache or {}).get(spool_id)
                        if cached:
                            lot_nr = str(cached.get("lot_nr", "") or "")
                            lot_nr_color = parse_lot_nr_color(lot_nr)
                    except Exception:
                        pass

                slot_data[slot] = {
                    "color_hex": color,
                    "material": material,
                    "spool_id": spool_id,
                    "lot_nr_color": lot_nr_color,
                    "empty": empty,
                }
            except Exception as e:
                self.log(
                    f"3MF_SLOT_DATA: Error reading slot {slot}: {e}",
                    level="WARNING",
                )
        return slot_data

    # ── dedup persistence ─────────────────────────────────────────────

    def _load_seen_job_keys(self):
        try:
            with open(self._seen_jobs_path, "r", encoding="utf-8") as f:
                raw = json.load(f)
            if isinstance(raw, list):
                keys = [str(k) for k in raw if k]
            elif isinstance(raw, dict):
                keys = [str(k) for k in raw if k]
            else:
                keys = []
            if len(keys) > MAX_SEEN_JOBS:
                keys = keys[-MAX_SEEN_JOBS:]
            return OrderedDict.fromkeys(keys, True)
        except FileNotFoundError:
            return OrderedDict()
        except (json.JSONDecodeError, TypeError, OSError) as e:
            self.log(
                f"AmsPrintUsageSync: could not load seen_job_keys from {self._seen_jobs_path}: {e}. Starting empty.",
                level="WARNING",
            )
            return OrderedDict()

    def _ensure_data_dir(self):
        try:
            dir_path = os.path.dirname(self._seen_jobs_path)
            os.makedirs(dir_path, exist_ok=True)
            if not os.path.isfile(self._seen_jobs_path):
                with open(self._seen_jobs_path, "w", encoding="utf-8") as f:
                    json.dump([], f)
        except OSError as e:
            self.log(
                f"AmsPrintUsageSync: could not ensure data dir {os.path.dirname(self._seen_jobs_path)}: {e}",
                level="WARNING",
            )

    def _persist_seen_job_keys(self):
        try:
            dir_path = os.path.dirname(self._seen_jobs_path)
            os.makedirs(dir_path, exist_ok=True)
            keys = list(self._seen_job_keys.keys())
            tmp_path = self._seen_jobs_path + ".tmp"
            with open(tmp_path, "w", encoding="utf-8") as f:
                json.dump(keys, f, indent=None)
            os.replace(tmp_path, self._seen_jobs_path)
        except Exception as e:
            self.log(
                f"PERSIST_JOB_KEYS_FAILED: {e}",
                level="ERROR",
            )
            try:
                os.unlink(self._seen_jobs_path + ".tmp")
            except OSError:
                pass

    # ── active print persistence ────────────────────────────────────

    def _persist_active_print(self, threemf_unavailable: bool = False) -> None:
        """Atomic write of active print state to disk."""
        if not self._job_key:
            return
        if self._print_active and not self._spool_id_snapshot:
            self.log(
                "PERSIST_SNAPSHOT_SKIPPED — spool_id_snapshot is empty during "
                "active print, not committing to disk",
                level="WARNING",
            )
            return
        task_name = str(self.get_state(self._task_name_entity) or "")
        data = {
            "job_key": self._job_key,
            "task_name": task_name,
            "print_start_time": getattr(self, "_print_start_time", None),
            "task_seen_ts": getattr(self, "_task_seen_ts", None),
            "start_snapshot": self._start_snapshot,
            "trays_used": sorted(self._trays_used) if self._trays_used else [],
            "spool_id_snapshot": self._spool_id_snapshot if hasattr(self, "_spool_id_snapshot") else {},
            "threemf_data": self._threemf_data,
            "threemf_file": self._threemf_filename,
            "threemf_source_mtime": self._threemf_source_mtime or 0.0,
            "threemf_fetched_at": (
                datetime.datetime.utcnow().isoformat() + "Z"
                if self._threemf_data else None
            ),
            "threemf_unavailable": threemf_unavailable,
        }
        try:
            tmp = self._active_print_file.with_suffix(".tmp")
            tmp.write_text(json.dumps(data))
            tmp.replace(self._active_print_file)
            self.log(
                f"ACTIVE_PRINT_PERSISTED job_key={self._job_key} "
                f"has_3mf={self._threemf_data is not None} "
                f"threemf_unavailable={threemf_unavailable}",
                level="INFO",
            )
        except Exception as e:
            self.log(f"ACTIVE_PRINT_PERSIST_FAILED: {e}", level="WARNING")

    def _load_active_print(self, job_key):
        """Read active_print.json on rehydrate. Returns dict with threemf_data, trays_used, spool_id_snapshot."""
        try:
            if not self._active_print_file.exists():
                return None
            data = json.loads(self._active_print_file.read_text())
            if data.get("job_key") != job_key:
                self.log(
                    f"ACTIVE_PRINT_STALE persisted={data.get('job_key')} "
                    f"current={job_key}",
                    level="INFO",
                )
                return None
            raw_snapshot = data.get("spool_id_snapshot", {})
            mtime = data.get("threemf_source_mtime", 0.0)
            self._threemf_source_mtime = mtime
            restored = {
                "threemf_data": data.get("threemf_data"),
                "threemf_file": data.get("threemf_file"),
                "threemf_source_mtime": mtime,
                "trays_used": set(data.get("trays_used", [])),
                "spool_id_snapshot": {int(k): int(v) for k, v in raw_snapshot.items()},
                "print_start_time": data.get("print_start_time"),
                "task_seen_ts": data.get("task_seen_ts"),
            }
            self.log(
                f"ACTIVE_PRINT_RESTORED job_key={job_key} "
                f"has_3mf={restored['threemf_data'] is not None} "
                f"trays_used={len(restored['trays_used'])} "
                f"spool_ids={len(restored['spool_id_snapshot'])} "
                f"threemf_source_mtime={mtime:.0f}",
                level="INFO",
            )
            self.log(
                f"ACTIVE_PRINT_RESTORED threemf_source_mtime={mtime:.0f}",
                level="DEBUG",
            )
            return restored
        except Exception as e:
            self.log(f"ACTIVE_PRINT_LOAD_FAILED: {e}", level="WARNING")
            return None

    def _clear_active_print(self):
        """Delete active_print.json after print finish."""
        try:
            if self._active_print_file.exists():
                self._active_print_file.unlink()
                self.log("ACTIVE_PRINT_CLEARED", level="DEBUG")
        except Exception as e:
            self.log(f"ACTIVE_PRINT_CLEAR_FAILED: {e}", level="WARNING")

    def _write_threemf_sensor(self) -> None:
        """Write _threemf_filename to a HA sensor for card consumption."""
        value = self._threemf_filename if self._threemf_filename else "unknown"
        self.set_state(
            "sensor.filament_iq_threemf_filename",
            state=value,
            attributes={"friendly_name": "Filament IQ 3MF Filename"},
        )

    def _write_makerworld_sensors(self, makerworld_url=None, title=None) -> None:
        """Write Makerworld metadata sensors for card consumption."""
        self.set_state(
            "sensor.filament_iq_makerworld_url",
            state=makerworld_url if makerworld_url else "unknown",
            attributes={"friendly_name": "Filament IQ Makerworld URL"},
        )
        self.set_state(
            "sensor.filament_iq_model_title",
            state=title if title else "unknown",
            attributes={"friendly_name": "Filament IQ Model Title"},
        )

    # ── helpers ───────────────────────────────────────────────────────

    def _coerce_json_field(self, data, field):
        raw = data.get(field, {})
        if isinstance(raw, dict):
            return raw
        raw_str = str(raw).strip()
        if not raw_str:
            return {}
        try:
            parsed = json.loads(raw_str)
        except (json.JSONDecodeError, TypeError):
            self.log(
                f"USAGE_SKIP reason=JSON_PARSE_ERROR field={field} "
                f"raw={raw_str!r}",
                level="ERROR",
            )
            return None
        return parsed if isinstance(parsed, dict) else {}

    def _read_spool_id(self, slot):
        raw = self.get_state(f"input_text.ams_slot_{slot}_spool_id")
        try:
            return int(raw or 0)
        except (TypeError, ValueError):
            return 0

    def _is_rfid_slot(self, slot):
        entity = self._tray_entity_by_slot.get(slot)
        if not entity:
            return False
        try:
            tag_uid = self.get_state(entity, attribute="tag_uid")
            val = str(tag_uid or "").strip()
            return val not in _INVALID_TAG_UIDS
        except Exception:
            return False

    def _is_tray_physically_present(self, slot):
        """Check if a spool is physically present in the tray via tag_uid or tray state."""
        entity = self._tray_entity_by_slot.get(slot)
        if not entity:
            return False
        try:
            tag_uid = str(self.get_state(entity, attribute="tag_uid") or "").strip()
            if tag_uid and tag_uid not in _INVALID_TAG_UIDS:
                return True
            tray_state = str(self.get_state(entity) or "").strip().lower()
            if tray_state and tray_state not in ("", "empty", "unknown", "unavailable"):
                return True
        except Exception:
            pass
        return False

    def _spoolman_get(self, path):
        url = f"{self.spoolman_base_url}{path}"
        try:
            req = urllib.request.Request(url)
            with urllib.request.urlopen(req, timeout=10) as resp:
                return json.loads(resp.read().decode())
        except Exception:
            return None

    def _get_spool_display_name(self, spool_id, spools_cache=None):
        try:
            data = (spools_cache or {}).get(spool_id)
            if not data:
                data = self._spoolman_get(f"/api/v1/spool/{spool_id}")
            if data:
                f = data.get("filament", {})
                vendor = (
                    f.get("vendor", {}).get("name", "")
                    if f.get("vendor")
                    else ""
                )
                name = f.get("name", "")
                material = f.get("material", "")
                return f"{vendor} {name} {material}".strip()
        except Exception:
            pass
        return f"spool {spool_id}"

    def _get_spool_remaining(self, spool_id, spools_cache=None):
        try:
            data = (spools_cache or {}).get(spool_id)
            if not data:
                data = self._spoolman_get(f"/api/v1/spool/{spool_id}")
            if data:
                return float(data.get("remaining_weight", 0))
        except Exception:
            pass
        return 0.0

    def _spoolman_patch(self, spool_id, data):
        if self.fiq_write_blocked("PATCH", f"spool/{spool_id}", data):
            return None
        url = f"{self.spoolman_base_url}/api/v1/spool/{spool_id}"
        try:
            payload = json.dumps(data).encode("utf-8")
            req = urllib.request.Request(url, data=payload, method="PATCH")
            req.add_header("Content-Type", "application/json")
            with urllib.request.urlopen(req, timeout=10) as resp:
                return json.loads(resp.read().decode())
        except Exception as e:
            self.log(
                f"SPOOLMAN_PATCH_FAILED spool={spool_id}: {e}",
                level="ERROR",
            )
            return None

    def _reconcile_rfid_weights_deferred(self, kwargs):
        """Deferred reconcile callback — called via run_in after print finish."""
        if self._print_active:
            self.log(
                "RFID_WEIGHT_RECONCILE_DEFERRED_PRINT_ACTIVE "
                "— new print active, re-deferring 60s",
                level="INFO",
            )
            self.run_in(self._reconcile_rfid_weights_deferred, 60)
            return
        try:
            self._reconcile_rfid_weights()
        except Exception as exc:
            self.log(
                f"RFID_WEIGHT_RECONCILE_ERROR unhandled: {exc}",
                level="ERROR",
            )

    def _reconcile_rfid_weights(self):
        """After print finish, correct Spoolman remaining_weight using RFID ground truth."""
        if not self._weight_reconcile_enabled:
            return
        for slot in sorted(self._tray_entity_by_slot.keys()):
            try:
                self._reconcile_rfid_weight_slot(slot)
            except Exception as exc:
                self.log(
                    f"RFID_WEIGHT_RECONCILE_SLOT_ERROR slot={slot}: {exc}",
                    level="WARNING",
                )

    # ── IN-1170: stuck RFID gauges ──────────────────────────────────────
    # A spool is marked when a finish fell back to the slicer because its gauge moved < min (the gauge read the same
    # before and after a print that used it). The mark is per spool and persisted, so it holds across later finishes
    # that don't use that slot and across AppDaemon restarts. It is dropped as soon as the gauge reading changes
    # (the AMS re-read the tag, or the spool moved), so RFID wins again from then on. A swapped-in spool has its own
    # id and no mark. The reconcile also marks a spool whose gauge reads exactly 100% while Spoolman shows more than
    # FULL_GAUGE_USED_MIN_G used (IN-1170 B): that catches a stuck gauge with no fallback finish on record, e.g.
    # after a hand correction. It can't catch a spool RFID-wins already reset to full (Spoolman then shows 0 used):
    # correct that spool once and the next reconcile marks it.
    def _gauge_remain(self, slot):
        entity = self._tray_entity_by_slot.get(slot)
        if not entity:
            return None
        try:
            return float(self.get_state(entity, attribute="remain"))
        except (TypeError, ValueError):
            return None

    def _gauge_marks(self) -> dict:
        if self._gauge_stuck is None:
            self._gauge_stuck = {}
            path = getattr(self, "_gauge_stuck_path", None)
            if path is not None:
                try:
                    data = json.loads(pathlib.Path(path).read_text())
                    if isinstance(data, dict):
                        self._gauge_stuck = {str(k): float(v) for k, v in data.items()}
                except (OSError, ValueError, TypeError):
                    pass
        return self._gauge_stuck

    def _save_gauge_marks(self) -> None:
        path = getattr(self, "_gauge_stuck_path", None)
        if path is None:
            return
        if self.dry_run:
            # IN-1175 (gate on hac#76): dry run writes nothing, local state included. The mark still holds in
            # memory for this run, so its decisions match what a real run would do.
            self.log("RFID_GAUGE_STUCK_DRYRUN marks not saved (dry_run)", level="INFO")
            return
        try:
            tmp = pathlib.Path(str(path) + ".tmp")
            tmp.write_text(json.dumps(self._gauge_marks(), sort_keys=True))
            os.replace(tmp, path)
        except OSError as exc:
            self.log(f"RFID_GAUGE_STUCK_SAVE_FAILED {exc}", level="WARNING")

    def _mark_gauge_stuck(self, slot, spool_id) -> None:
        remain = self._gauge_remain(slot)
        if remain is None or not spool_id or spool_id <= 0:
            return
        self._gauge_marks()[str(spool_id)] = remain
        self._save_gauge_marks()
        self.log(f"RFID_GAUGE_STUCK_MARKED slot={slot} spool_id={spool_id} remain={remain}", level="INFO")

    def _gauge_still_stuck(self, slot, spool_id) -> bool:
        marks = self._gauge_marks()
        key = str(spool_id)
        if key not in marks:
            return False
        remain = self._gauge_remain(slot)
        if remain is not None and remain == marks[key]:
            return True
        del marks[key]                       # the gauge moved (or can't be read): RFID wins again
        self._save_gauge_marks()
        self.log(f"RFID_GAUGE_STUCK_CLEARED slot={slot} spool_id={spool_id} remain={remain}", level="INFO")
        return False

    # IN-1493: grams charged from the slicer while a spool's gauge did not move are owed by the gauge. The next
    # print on that spool that starts from the same reading has them inside its delta, so they come off it once.
    _OWED_SAME_READING_G = 0.5

    def _gauge_owed_marks(self) -> dict:
        if getattr(self, "_gauge_owed", None) is None:
            self._gauge_owed = {}
            path = getattr(self, "_gauge_owed_path", None)
            if path is not None:
                try:
                    data = json.loads(pathlib.Path(path).read_text())
                    if isinstance(data, dict):
                        self._gauge_owed = {
                            str(k): {"gauge_g": float(v["gauge_g"]), "g": float(v["g"])} for k, v in data.items()
                        }
                except (OSError, ValueError, TypeError, KeyError):
                    pass
        return self._gauge_owed

    def _save_gauge_owed(self) -> None:
        path = getattr(self, "_gauge_owed_path", None)
        if path is None or self.dry_run:      # dry run writes nothing, local state included (IN-1175)
            return
        try:
            tmp = pathlib.Path(str(path) + ".tmp")
            tmp.write_text(json.dumps(self._gauge_owed_marks(), sort_keys=True))
            os.replace(tmp, path)
        except OSError as exc:
            self.log(f"RFID_GAUGE_OWED_SAVE_FAILED {exc}", level="WARNING")

    def _record_gauge_owed(self, slot, spool_id, gauge_g, grams) -> None:
        if gauge_g is None or not spool_id or spool_id <= 0 or grams <= 0:
            return
        marks = self._gauge_owed_marks()
        key = str(spool_id)
        prev = marks.get(key)
        if prev and abs(prev["gauge_g"] - gauge_g) <= self._OWED_SAME_READING_G:
            grams += prev["g"]                # still the same reading: the gauge owes both
        marks[key] = {"gauge_g": round(float(gauge_g), 1), "g": round(float(grams), 2)}
        self._save_gauge_owed()
        self.log(
            f"RFID_GAUGE_OWED_RECORDED slot={slot} spool_id={spool_id} gauge_g={gauge_g:.1f} owed_g={grams:.2f}",
            level="INFO",
        )

    def _plan_gauge_owed(self, slot, spool_id, start_g, end_g):
        """(spool_id, grams to take off this print's RFID delta, mark to leave or None, log line), or None when
        nothing is owed. Changes nothing: _commit_gauge_owed applies it (IN-1539)."""
        owed = self._gauge_owed_marks().get(str(spool_id))
        if owed is None or start_g is None or end_g is None:
            return None
        if abs(start_g - owed["gauge_g"]) > self._OWED_SAME_READING_G:
            return (spool_id, 0.0, None,
                    f"RFID_GAUGE_OWED_DROPPED slot={slot} spool_id={spool_id} owed_g={owed['g']:.2f} "
                    f"charged_at_g={owed['gauge_g']:.1f} start_g={start_g:.1f} — the gauge moved before this print")
        take = round(min(owed["g"], max(0.0, start_g - end_g)), 2)
        rest = round(owed["g"] - take, 2)
        # The gauge hasn't shown all of it yet (or hasn't moved at all): the rest is owed from where it reads now.
        after = {"gauge_g": round(float(end_g), 1), "g": rest} if rest > 0 and end_g > 0 else None
        return (spool_id, take, after,
                f"RFID_GAUGE_OWED_APPLIED slot={slot} spool_id={spool_id} owed_g={owed['g']:.2f} taken_g={take:.2f} "
                f"start_g={start_g:.1f} end_g={end_g:.1f} — already charged while the gauge stood still")

    def _commit_gauge_owed(self, plan) -> None:
        spool_id, _, after, line = plan
        marks = self._gauge_owed_marks()
        if after is None:
            marks.pop(str(spool_id), None)
        else:
            marks[str(spool_id)] = after
        self._save_gauge_owed()
        self.log(line, level="INFO")

    def _commit_gauge_owed_writes(self, decisions) -> None:
        """IN-1539: apply each slot's owed plan once its finish is settled: written, dry run, or nothing to write.
        Only a write that was tried and failed keeps the mark as it was, so the retry of the finish takes the
        owed grams off once, not twice."""
        pending = getattr(self, "_gauge_owed_pending", None) or {}
        for d in decisions:
            plan = pending.pop(d.slot, None)
            if plan is not None and not d.write_failed:
                self._commit_gauge_owed(plan)
            elif plan is not None:
                pending[d.slot] = plan
        for slot, (spool_id, take, _, _) in pending.items():
            self.log(
                f"RFID_GAUGE_OWED_KEPT slot={slot} spool_id={spool_id} taken_g={take:.2f} "
                "— the Spoolman write did not land, so the mark stays for the retry",
                level="INFO",
            )
        self._gauge_owed_pending = {}

    def _partial_print_matches(self, spools_cache, status) -> dict:
        """IN-1493: {slot: (grams, method)} for the RFID slots of a print that stopped part way: its 3MF grams times
        its last progress. IN-1805 2c: the engine charges these as it charges any slicer figure on an RFID tray."""
        if not (self._threemf_data and self.threemf_enabled):
            return {}
        entity = getattr(self, "_print_progress_entity", None)
        try:
            pct = float(self.get_state(entity) or 0) if entity else 0.0
        except (TypeError, ValueError):
            pct = 0.0
        if not 0.0 < pct < 100.0:
            self.log(f"3MF_PARTIAL_SKIP status={status} progress={pct:g} — no usable progress", level="INFO")
            return {}
        slot_data = self._build_slot_data(spools_cache=spools_cache)
        matches, _ = match_filaments_to_slots(
            self._threemf_data, slot_data, trays_used=None if self._rehydrated else (self._trays_used or None),
        )
        found = {m["slot"]: (m["used_g"], m["method"]) for m in matches if m["slot"] in self._trays_used}
        for slot in stale_elimination_slots(found, self._threemf_source_mtime, self._print_start_time):
            del found[slot]
        partial = {}
        for slot, (used_g, method) in sorted(found.items()):
            if not self._is_rfid_slot(slot):
                continue                     # non-RFID failed prints keep today's path (no estimate)
            grams = round(used_g * pct / 100.0, 2)
            partial[slot] = (grams, method)
            self.log(
                f"3MF_PARTIAL_MATCH slot={slot} status={status} progress={pct:g} used_g={used_g:.2f} "
                f"partial_g={grams:.2f} method={method}",
                level="INFO",
            )
        return partial

    @staticmethod
    def _spoolman_used_g(spool_data):
        """Spoolman's used_weight, else initial_weight - remaining_weight; None when neither is readable."""
        try:
            if spool_data.get("used_weight") is not None:
                return float(spool_data["used_weight"])
            if spool_data.get("initial_weight") is not None:
                return float(spool_data["initial_weight"]) - float(spool_data.get("remaining_weight", 0))
        except (TypeError, ValueError):
            pass
        return None

    def _reconcile_rfid_weight_slot(self, slot):
        """Reconcile a single slot's RFID weight against Spoolman."""
        ran_out_entity = f"input_boolean.ams_slot_{slot}_ran_out"
        if self.get_state(ran_out_entity) == "on":
            self.log(f"RECONCILE_RUNOUT_SKIP slot={slot}", level="DEBUG")
            return
        if not self._is_rfid_slot(slot):
            return
        spool_id = self._read_spool_id(slot)
        if spool_id <= 0:
            return
        if self._gauge_still_stuck(slot, spool_id):
            self.log(
                f"RFID_GAUGE_STUCK slot={slot} spool_id={spool_id} — this spool's gauge hasn't moved since a print "
                f"used it; keeping Spoolman's value (no RFID-wins reset until the gauge reading changes)",
                level="WARNING",
            )
            return
        entity = self._tray_entity_by_slot[slot]
        try:
            remain_raw = self.get_state(entity, attribute="remain")
            tray_weight = float(self.get_state(entity, attribute="tray_weight") or 0)
            remain_enabled = self.get_state(entity, attribute="remain_enabled")
        except (TypeError, ValueError):
            return
        if remain_enabled is False or str(remain_enabled).strip().lower() == "false":
            return
        if tray_weight <= 0:
            return
        if tray_weight < TRAY_WEIGHT_MIN_G or tray_weight > TRAY_WEIGHT_MAX_G:
            self.log(
                f"RFID_WEIGHT_SKIP_TRAY_WEIGHT slot={slot} "
                f"tray_weight={tray_weight} "
                f"reason=outside_sanity_bounds_{TRAY_WEIGHT_MIN_G}_{TRAY_WEIGHT_MAX_G}g",
                level="WARNING",
            )
            return
        # Validate remain value before calculation
        if remain_raw is None or not isinstance(remain_raw, (int, float)):
            try:
                remain_raw = float(remain_raw)
            except (TypeError, ValueError):
                self.log(
                    f"RFID_WEIGHT_INVALID_REMAIN slot={slot} remain={remain_raw!r}",
                    level="WARNING",
                )
                return
        remain = float(remain_raw)
        if remain < 0 or remain > 100:
            self.log(
                f"RFID_WEIGHT_INVALID_REMAIN slot={slot} remain={remain}",
                level="WARNING",
            )
            return
        rfid_weight_g = round(remain / 100.0 * tray_weight, 1)
        spool_data = self._spoolman_get(f"/api/v1/spool/{spool_id}")
        if spool_data is None:
            self.log(
                f"RFID_WEIGHT_RECONCILE_SKIP slot={slot} spool_id={spool_id} "
                f"reason=spoolman_fetch_failed",
                level="WARNING",
            )
            return
        spoolman_weight_g = round(float(spool_data.get("remaining_weight", 0)), 1)
        delta = abs(rfid_weight_g - spoolman_weight_g)
        if delta < RECONCILE_MIN_DELTA_G:
            self.log(
                f"RFID_WEIGHT_MATCH slot={slot} spool_id={spool_id} "
                f"rfid={rfid_weight_g}g delta={delta:.1f}g < "
                f"{RECONCILE_MIN_DELTA_G}g threshold",
                level="INFO",
            )
            return
        used_g = self._spoolman_used_g(spool_data)
        if remain >= 100.0 and rfid_weight_g > spoolman_weight_g and used_g is not None \
                and used_g > FULL_GAUGE_USED_MIN_G:
            # IN-1170 B: the gauge reads full but Spoolman has charged this spool more than a purge. A Bambu gauge
            # that never left 100% after prints is stuck (spools 98 and 10, 11-13/14), so RFID-wins would undo real
            # usage. Mark it: the #132 mark keeps Spoolman's value until the gauge reading changes.
            self._mark_gauge_stuck(slot, spool_id)
            self.log(
                f"RFID_GAUGE_STUCK_FULL slot={slot} spool_id={spool_id} rfid={rfid_weight_g}g "
                f"spoolman={spoolman_weight_g}g used={used_g:.1f}g — gauge reads full but Spoolman shows filament "
                f"used; keeping Spoolman's value",
                level="WARNING",
            )
            return
        # IN-1805 2a (Jerry 12-15, "1A"): the gauge no longer resets Spoolman. One gauge reading rose 80 g on the same
        # tag (scenario 14) and settled 90 g low on noise (16), and each was written as the truth. The gap is only
        # reported now: within RFID_DISAGREE_FRACTION of the tray it is a diff line; beyond it, a disagreement that
        # 2b turns into the slot's Disagree state. The one write left: a spool Spoolman has never charged (used 0) is
        # seeded from the gauge once, as 1A keeps; after that its used weight is non-zero and it is only compared.
        # A 0 % reading never seeds: remaining -> 0 is a destructive write, and one bad read can't make it (gate, #170).
        # Nor does a reading above Spoolman's: a never-charged spool sits at its initial weight, so a seed only lowers it.
        if used_g == 0 and 0 < rfid_weight_g < spoolman_weight_g:
            if self._seed_confirmed(slot, spool_id, rfid_weight_g, tray_weight):
                self._seed_rfid_weight(slot, spool_id, rfid_weight_g, spoolman_weight_g)
            return
        limit_g = round(RFID_DISAGREE_FRACTION * tray_weight, 1)
        word, level = ("RFID_WEIGHT_DISAGREE", "WARNING") if delta > limit_g else ("RFID_WEIGHT_GAUGE_DIFF", "INFO")
        self.log(
            f"{word} slot={slot} spool_id={spool_id} rfid={rfid_weight_g}g spoolman={spoolman_weight_g}g "
            f"delta={delta:.1f}g limit={limit_g}g — no write (the gauge never resets Spoolman, IN-1805)",
            level=level,
        )
        _uuid = _tag_uuid(self.get_state(entity, attribute="tray_uuid"))
        self._disagree_try_resolve(slot, spool_id, rfid_weight_g, spoolman_weight_g, _uuid, tray_weight)
        if delta > limit_g:
            self._note_disagree(spool_id, REASON_GAUGE, slot=slot, gauge_g=rfid_weight_g, spoolman_g=spoolman_weight_g,
                                tray_uuid=_uuid)

    # IN-1805 2b-2 (two-signal rule; #170 gate follow-up): a seed sets a weight from the gauge, so one reading is not
    # enough. Two readings of the same spool, still never charged, at least SEED_MIN_APART_S apart and within one gauge
    # step (1 % of the tray) of each other. A restart forgets the first reading: that only delays a seed.
    SEED_MIN_APART_S = 600.0

    def _seed_confirmed(self, slot, spool_id, rfid_weight_g, tray_weight) -> bool:
        pending = getattr(self, "_seed_pending", None)
        if pending is None:
            pending = self._seed_pending = {}
        now = self._now_utc()
        first = pending.get(spool_id)
        step_g = round(tray_weight / 100.0, 1)
        if first is not None and abs(rfid_weight_g - first[0]) <= step_g:
            if (now - first[1]).total_seconds() >= self.SEED_MIN_APART_S:
                pending.pop(spool_id, None)
                return True
            self.log(f"RFID_WEIGHT_SEED_WAIT slot={slot} spool_id={spool_id} rfid={rfid_weight_g}g — the readings "
                     f"agree but are under {self.SEED_MIN_APART_S:.0f} s apart", level="INFO")
            return False
        pending[spool_id] = (rfid_weight_g, now)
        self.log(f"RFID_WEIGHT_SEED_PENDING slot={slot} spool_id={spool_id} rfid={rfid_weight_g}g — a never-charged "
                 f"spool is seeded once a second reading agrees", level="INFO")
        return False

    def _seed_rfid_weight(self, slot, spool_id, rfid_weight_g, spoolman_weight_g):
        """IN-1805 2a: the first weight of a never-charged RFID spool comes from its gauge (one PATCH)."""
        what = f"slot={slot} spool_id={spool_id} rfid={rfid_weight_g}g spoolman_was={spoolman_weight_g}g"
        if self.dry_run:
            self.log(f"RFID_WEIGHT_SEED_DRYRUN {what}", level="INFO")
            return
        if self._spoolman_patch(spool_id, {"remaining_weight": rfid_weight_g}) is None:
            self.log(f"RFID_WEIGHT_SEED_FAILED {what}", level="WARNING")
        else:
            self._disagree_ledger().saw_spoolman(spool_id, rfid_weight_g, self._now_utc().isoformat())   # #173 gate
            self.log(f"RFID_WEIGHT_SEEDED {what} — a spool with nothing used yet takes the gauge once", level="INFO")

    # ── IN-1805 2b-1: Disagree + owed ledger ─────────────────────────

    def _disagree_ledger(self) -> DisagreeLedger:
        led = getattr(self, "_disagree", None)
        if led is None:
            led = DisagreeLedger(getattr(self, "_disagree_path", None), dry_run=self.dry_run)
            self._disagree = led
            led.records()
            if led.dropped:
                self.log(f"DISAGREE_LEDGER_BAD_RECORDS spool_ids={','.join(led.dropped)} — unreadable records in "
                         "disagree.json were left out; the next save writes the file without them", level="WARNING")
        led.dry_run = bool(self.dry_run)      # #171 gate: the app's live pause state, not the one at creation
        return led

    def _slot_tray_uuid(self, slot) -> str:
        entity = self._tray_entity_by_slot.get(slot)
        live = _tag_uuid(self.get_state(entity, attribute="tray_uuid")) if entity else ""
        return live or (getattr(self, "_start_tray_uuid", None) or {}).get(slot, "")

    # Jerry 12-15 21:30: no alert per record. A record is a log line and (with the hac chip) a dashboard state; the
    # resolver settles it. Only an egregious gap, or a fault that can lose grams, sends one push naming his action.
    DISAGREE_EGREGIOUS_FRACTION = 0.5    # a gap of half the tray or more (500 g on 1 kg)

    def _tray_weight_g(self, slot) -> float:
        entity = self._tray_entity_by_slot.get(slot)
        try:
            tw = float(self.get_state(entity, attribute="tray_weight") or 0) if entity else 0.0
        except (TypeError, ValueError):
            tw = 0.0
        return tw if TRAY_WEIGHT_MIN_G <= tw <= TRAY_WEIGHT_MAX_G else 1000.0

    def _disagree_check_egregious(self, rec, slot) -> None:
        """One push per record, only when gauge and Spoolman are at least half a tray apart: the scale settles it."""
        gauge, sm = rec.get("gauge_g"), rec.get("spoolman_g")
        if gauge is None or sm is None or rec.get("pushed"):
            return
        gap, limit = abs(gauge - sm), round(self.DISAGREE_EGREGIOUS_FRACTION * self._tray_weight_g(slot), 1)
        if gap < limit:
            return
        sid = rec["spool_id"]
        self.log(f"DISAGREE_EGREGIOUS slot={slot} spool_id={sid} gauge_g={gauge} spoolman_g={sm} gap_g={gap:.1f} "
                 f"limit_g={limit}", level="WARNING")
        if not self.fiq_enabled():
            return          # #171 re-gate: paused, fiq_notify sends nothing; the push goes once the pause ends
        # IN-2056: fiq_notify never raises; 'pushed' only once the push went out (disagree_ledger rule), else the
        # next check tries again
        if not self.fiq_notify(
                f"Weigh spool #{sid}",
                (f"Slot {slot}: the gauge reads {gauge:.0f} g, Spoolman {sm:.0f} g ({gap:.0f} g apart). "
                 f"Weigh spool #{sid} on print-ops: the scale settles it. Nothing is written until then."),
                push=True, tag=f"fiq-disagree-spool-{sid}"):
            self.log(f"DISAGREE_NOTIFY_FAILED spool_id={sid} not sent: tried again at the next check", level="WARNING")
            return
        self._disagree_ledger().mark_pushed(sid, self._now_utc().isoformat())

    DISAGREE_SENSOR = "sensor.filament_iq_disagree"

    def _publish_disagree(self) -> None:
        """IN-1805 2b-4: the open records for the read-only dashboard chip. State = how many are open."""
        try:
            recs = sorted(self._disagree_ledger().records().values(), key=lambda r: r.get("since") or "")
            rows = [{"spool_id": r["spool_id"], "slot": r.get("slot"), "gauge_g": r.get("gauge_g"),
                     "spoolman_g": r.get("spoolman_g"), "owed_g": round(sum(float(o["g"]) for o in r["owed"]), 2),
                     "reasons": list(r["reasons"]), "since": r.get("since"), "waiting_on": waiting_on(r)}
                    for r in recs]
            # IN-1896: the state goes as text. AppDaemon leaves a falsy state out of its POST, so the int 0 (no open
            # record, the usual case) reached HA as attributes only and was refused 400: the chip never had a sensor.
            self.set_state(self.DISAGREE_SENSOR, state=str(len(rows)), attributes={
                "friendly_name": "Filament IQ Disagree", "icon": "mdi:scale-unbalanced",
                "records": rows, "slots": self._disagree_slots(rows),
            })
        except Exception as exc:
            self.log(f"DISAGREE_PUBLISH_FAILED error={exc}", level="WARNING")

    def _disagree_slots(self, rows) -> dict:
        """#174 gate: {slot: spool} only for a record whose spool is the one bound to that slot now. A spool that
        left the AMS keeps its record but claims no slot, so two records can't fight over one."""
        out = {}
        for r in rows:
            slot = r.get("slot")
            try:
                bound = self._read_spool_id(int(slot)) if slot is not None else 0
            except (TypeError, ValueError):
                bound = 0
            if bound > 0 and bound == int(r["spool_id"]):
                out[str(slot)] = r["spool_id"]
        return out

    def _ledger_saved(self, what) -> None:
        self._publish_disagree()
        err = self._disagree_ledger().save_error
        if not err:
            return
        self.log(f"DISAGREE_SAVE_FAILED {what} error={err}", level="WARNING")
        if getattr(self, "_disagree_fault_pushed", False):
            return
        self._disagree_fault_pushed = True       # one push per AppDaemon run: a fault, not a stream
        try:
            self.fiq_notify(
                "Filament IQ can't save disagree.json",
                (f"Owed grams are held in memory only and are lost if AppDaemon restarts ({err}). "
                 f"Check the AppDaemon data folder on HA (disk space, permissions)."),
                push=True, tag="fiq-disagree-save-failed",
            )
        except Exception as exc:
            self.log(f"DISAGREE_NOTIFY_FAILED fault error={exc}", level="WARNING")

    def _note_disagree(self, spool_id, reason, slot=None, gauge_g=None, spoolman_g=None, tray_uuid=None) -> None:
        if not spool_id or spool_id <= 0:
            return
        if tray_uuid is None and slot is not None:
            tray_uuid = self._slot_tray_uuid(slot)
        rec, opened = self._disagree_ledger().note(
            spool_id, reason, self._now_utc().isoformat(), slot=slot, tray_uuid=tray_uuid,
            gauge_g=gauge_g, spoolman_g=spoolman_g)
        what = f"slot={slot} spool_id={spool_id} reason={reason}"
        self._ledger_saved(what)
        self.log(f"DISAGREE_{'OPENED' if opened else 'NOTED'} {what} gauge_g={rec['gauge_g']} "
                 f"spoolman_g={rec['spoolman_g']} owed_g={self._disagree_ledger().owed_g(spool_id):.2f}",
                 level="WARNING" if opened else "INFO")
        self._disagree_check_egregious(rec, slot)

    # ── IN-1805 2b-3: the automatic resolver (Jerry 12-15 21:17: no human tap) ──

    def _disagree_note_print(self, slot, spool_id, drop_g, slicer_g) -> None:
        led = self._disagree_ledger()
        if led.get(spool_id) is None:
            return
        ok = led.note_print(spool_id, self._now_utc().isoformat(), drop_g, slicer_g)
        self._ledger_saved(f"slot={slot} spool_id={spool_id}")
        self.log(f"DISAGREE_PRINT_{'TRACKED' if ok else 'NOT_TRACKED'} slot={slot} spool_id={spool_id} "
                 f"gauge_drop_g={drop_g:.1f} slicer_g={slicer_g:.2f}", level="INFO")

    def _disagree_outside_check(self, spool_id, spoolman_now) -> None:
        """R3 before a write of ours: Spoolman moved without us (a weigh or an edit) while the record was open."""
        rec = self._disagree_ledger().get(spool_id)
        if rec is None or spoolman_now is None:
            return
        verdict = disagree_evaluate(rec, self._now_utc().isoformat(), gauge_g=None, spoolman_g=spoolman_now,
                                    tray_uuid="", tray_weight=1000.0)
        if verdict and verdict["rule"] == "R3":
            self._disagree_apply(rec.get("slot"), spool_id, verdict)

    def _disagree_try_resolve(self, slot, spool_id, gauge_g, spoolman_g, tray_uuid, tray_weight) -> None:
        rec = self._disagree_ledger().get(spool_id)
        if rec is None:
            return
        verdict = disagree_evaluate(rec, self._now_utc().isoformat(), gauge_g=gauge_g, spoolman_g=spoolman_g,
                                    tray_uuid=tray_uuid, tray_weight=tray_weight)
        if verdict:
            self._disagree_apply(slot, spool_id, verdict)

    def _disagree_apply(self, slot, spool_id, verdict) -> bool:
        """Apply one rule's verdict, then close the record. A write that fails keeps the record for the next tick.
        Never sets remaining to 0 (evaluate() never asks it to)."""
        rule, what = verdict["rule"], f"slot={slot} spool_id={spool_id}"
        if self.dry_run:
            self.log(f"DISAGREE_RESOLVE_DRYRUN rule={rule} {what} — {verdict['why']}", level="INFO")
            return False
        if verdict.get("set_remaining_g") is not None:
            if self._spoolman_patch(spool_id, {"remaining_weight": verdict["set_remaining_g"]}) is None:
                self.log(f"DISAGREE_RESOLVE_FAILED rule={rule} {what} write=remaining", level="WARNING")
                return False
        if verdict.get("charge_g", 0) > 0:
            if not self._spoolman_use(spool_id, verdict["charge_g"]):
                self.log(f"DISAGREE_RESOLVE_FAILED rule={rule} {what} write=use", level="WARNING")
                return False
        rec = self._disagree_ledger().close(spool_id) or {}
        self._ledger_saved(what)
        self.log(
            f"DISAGREE_RESOLVED rule={rule} {what} set_remaining_g={verdict.get('set_remaining_g')} "
            f"charged_g={verdict.get('charge_g', 0):.2f} dropped_owed_g={verdict.get('dropped_owed_g', 0):.2f} "
            f"since={rec.get('since')} reasons={','.join(rec.get('reasons', []))} — {verdict['why']}",
            level="WARNING",
        )
        return True

    def _disagree_tick(self, kwargs=None) -> None:
        """Every 10 min while idle: an idle gauge reading for each open record whose spool sits in its slot (same
        tray), then the rules. A spool out of the AMS waits until it is seen again (the record is the spool's)."""
        if self._print_active or str(self.get_state(self._print_active_entity) or "").lower() == "on":
            return
        led = self._disagree_ledger()
        now = self._now_utc()
        for key, rec in list(led.records().items()):
            spool_id, slot = int(key), rec.get("slot")
            try:
                if slot is None or self._read_spool_id(slot) != spool_id:
                    continue
                gauge_g, tray_weight, uuid = None, self._tray_weight_g(slot), self._slot_tray_uuid(slot)
                blocked = self._gauge_block_reason(slot, spool_id) if self._is_rfid_slot(slot) else None
                if blocked:
                    self.log(f"DISAGREE_TICK_GAUGE_SKIPPED slot={slot} spool_id={spool_id} reason={blocked}",
                             level="DEBUG")
                if self._is_rfid_slot(slot) and not blocked:
                    remain = self._gauge_remain(slot)
                    if remain is not None and 0 <= remain <= 100:
                        gauge_g = round(remain / 100.0 * tray_weight, 1)
                        led.add_reading(spool_id, now.isoformat(), gauge_g, uuid)
                fetched = self._spoolman_get(f"/api/v1/spool/{spool_id}")
                if fetched is None:
                    continue
                self._disagree_try_resolve(slot, spool_id, gauge_g, float(fetched.get("remaining_weight", 0)),
                                           uuid, tray_weight)
                rec = led.get(spool_id)
                long_logged = self.__dict__.setdefault("_disagree_long_logged", set())
                if rec is not None and _days_since(rec.get("since"), now) >= 7 and spool_id not in long_logged:
                    long_logged.add(spool_id)       # #173 round 3: one informational line per record per run, not per tick
                    self.log(f"DISAGREE_OPEN_LONG slot={slot} spool_id={spool_id} since={rec.get('since')} "
                             f"readings={len(rec.get('readings', []))} tracked={rec.get('tracked')}", level="INFO")
            except Exception as exc:                  # one record never stops the others
                self.log(f"DISAGREE_TICK_ERROR spool_id={spool_id} error={exc}", level="WARNING")
        if led.records():
            self._publish_disagree()                  # readings move the chip's "waiting on"

    def _gauge_block_reason(self, slot, spool_id):
        """#173 re-gate: why the gauge may not drive a Spoolman write now (the reconcile's own guards), or None.
        The tick then takes no reading and runs no gauge rule (R1, R2); R3 needs no gauge and still runs."""
        if not self._weight_reconcile_enabled:
            return "weight_reconcile_disabled"
        if self.get_state(f"input_boolean.ams_slot_{slot}_ran_out") == "on":
            return "ran_out"
        if self._gauge_still_stuck(slot, spool_id):
            return "gauge_stuck"
        entity = self._tray_entity_by_slot.get(slot)
        remain_enabled = self.get_state(entity, attribute="remain_enabled") if entity else None
        if remain_enabled is False or str(remain_enabled).strip().lower() == "false":
            return "remain_disabled"
        return None

    def _hold_owed(self, decision, job_key, spoolman_g) -> None:
        """IN-1805 3A: grams a print used on a spool Spoolman shows at 0 are held against its record, not dropped and
        not charged (Spoolman has no clamp: a /use would take it negative). The resolver (2b-3) charges or drops them."""
        slot, sid = decision.slot, decision.spool_id
        if not sid or sid <= 0 or decision.consumption_g <= 0:
            return
        gauge = self._read_fuel_gauge(slot) if self._is_rfid_slot(slot) else None
        rec, added, _ = self._disagree_ledger().add_owed(
            sid, job_key, decision.consumption_g, self._now_utc().isoformat(), slot=slot,
            tray_uuid=self._slot_tray_uuid(slot), gauge_g=gauge if gauge is not None and gauge >= 0 else None,
            spoolman_g=spoolman_g)
        what = f"slot={slot} spool_id={sid} job_key={job_key}"
        self._ledger_saved(what)
        total = self._disagree_ledger().owed_g(sid)
        if added:
            self.log(f"USAGE_OWED_HELD {what} owed_g={decision.consumption_g:.2f} total_owed_g={total:.2f} "
                     f"spoolman_g={spoolman_g} — Spoolman shows 0, so the grams wait on the spool's Disagree record",
                     level="WARNING")
        else:
            self.log(f"USAGE_OWED_ALREADY_HELD {what} total_owed_g={total:.2f}", level="INFO")
        self._disagree_check_egregious(rec, slot)

    def _spoolman_use(self, spool_id, use_weight_g):
        """PUT /api/v1/spool/{id}/use — returns updated spool dict or None on failure."""
        if self.fiq_write_blocked("USE", f"spool/{spool_id}", {"use_weight_g": use_weight_g}):
            return None
        url = f"{self.spoolman_base_url}/api/v1/spool/{spool_id}/use"
        payload = json.dumps(
            {"use_weight": round(use_weight_g, 2)}
        ).encode("utf-8")
        req = urllib.request.Request(
            url,
            method="PUT",
            headers={"Content-Type": "application/json"},
            data=payload,
        )
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                if resp.status == 200:
                    return json.loads(resp.read().decode())
                return None
        except Exception as exc:
            self.log(
                f"USAGE_PATCH_FAILED spool_id={spool_id} "
                f"use_weight={use_weight_g:.1f} error={exc}",
                level="ERROR",
            )
            return None
