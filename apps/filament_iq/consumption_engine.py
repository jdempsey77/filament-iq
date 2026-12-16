"""
consumption_engine.py — Pure filament consumption decision engine.

Accepts fully-resolved SlotInput objects (all HA/Spoolman I/O already done)
and returns SlotDecision objects. No I/O, no side effects, no AppDaemon.

Decision tree per slot:

  RFID spool:
    tray_empty OR end_g == 0  → rfid_delta_depleted  (use start_g, confidence=high)
    end_g available and > 0   → rfid_delta            (use start_g - end_g, confidence=high)
      delta < min AND 3mf ≥ min → 3mf                 (RFID_DELTA_ZERO_SLICER_FALLBACK:
                                                        coarse fuel gauge produced no usable
                                                        delta; trust the slicer estimate)
    end_g is None, not empty  → no_evidence           (DATA_LOSS: end snapshot unavailable)

  Non-RFID spool:
    threemf_used_g + not empty  → 3mf                 (use threemf_used_g, confidence varies)
    threemf_used_g + tray_empty → 3mf_depleted        (use max(threemf_used_g,
                                                        spoolman_remaining), confidence=medium)
      normal finish + tray went Empty <= NEAR_FINISH_EMPTY_S before it
                                → 3mf_empty_at_finish (spool lifted/read empty as the print
                                                        ended: use threemf_used_g, not depleted)
        (not when the runout split handled the slot: a real runout with a
                                                        continuation slot keeps today's path)
      normal finish + remainder far above the slicer figure (empty age known
      or not)                   → 3mf_depletion_suspect (use threemf_used_g, confidence=low;
                                                        the caller logs DEPLETION_SUSPECT + alerts
                                                        after the write)
      a runout whose remainder is believable, or a failed/cancelled print
                                  keeps 3mf_depleted
    no threemf + tray_empty     → depleted_nonrfid    (use spoolman_remaining, confidence=low)
    no threemf + not empty      → no_evidence         (nothing reliable available)

Confidence levels:
  high:   rfid_delta, rfid_delta_depleted, 3mf with exact_color_material match
  medium: 3mf with close_color/lot_nr/slot_position match, 3mf_depleted
  low:    depleted_nonrfid
  none:   no_evidence
"""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass
class SlotInput:
    slot: int
    spool_id: int
    is_rfid: bool
    tray_empty: bool
    tray_active_seconds: float
    start_g: float | None
    end_g: float | None
    threemf_used_g: float | None
    threemf_method: str | None
    spoolman_remaining: float | None
    # Seconds the tray had been "Empty" when the finish was processed (None = unknown).
    empty_age_s: float | None = None
    # True only for status=finish (a print that completed normally).
    normal_finish: bool = False
    # IN-1805 2b-2 (two-signal rule): was this slot feeding when its tray went Empty? True / False from the slot's
    # active segments and the tray's last change; None = unknown (no segments after a restart, no empty time).
    emptied_while_feeding: bool | None = None


# 3MF methods set by the runout split: a real runout with a continuation slot.
RUNOUT_SPLIT_METHODS = frozenset({"runout_split", "runout_split_depleted"})

# A tray that went Empty this close to a normal finish was lifted off (or read
# empty) as the print ended: not a runout (IN-1045, 2026-11-11 spool 118).
NEAR_FINISH_EMPTY_S = 120.0


def depletion_suspect_limit(threemf_used_g: float) -> float:
    """Above this, charging the remainder on a normal finish is not believable."""
    return max(threemf_used_g * 1.5, threemf_used_g + 50.0)


@dataclass
class SlotDecision:
    slot: int
    spool_id: int
    consumption_g: float
    method: str
    skip_reason: str | None
    confidence: str
    post_write_remaining: float | None = field(default=None)
    depleted: bool = field(default=False)
    write_failed: bool = field(default=False)     # IN-1539: the Spoolman /use write was tried and did not land


def decide_consumption(
    inputs: list[SlotInput],
    min_consumption_g: float = 2.0,
    max_consumption_g: float = 1000.0,
) -> list[SlotDecision]:
    """
    Apply the decision tree to each slot input.
    Returns one SlotDecision per SlotInput, including no_evidence slots.
    Caller uses method == "no_evidence" to identify slots to skip.
    Output order matches input order.
    """
    return [_decide_slot(inp, min_consumption_g, max_consumption_g) for inp in inputs]


def _emptied_idle(inp: SlotInput) -> SlotDecision | None:
    """IN-1805 2b-2: an Empty tray is a runout only with activity behind it. A tray that went Empty while another slot
    was feeding was pulled out (harness 15d), so it is charged its slicer grams, never its whole remaining."""
    if not inp.tray_empty or inp.emptied_while_feeding is not False or inp.threemf_method in RUNOUT_SPLIT_METHODS:
        return None
    if inp.threemf_used_g is not None:
        return SlotDecision(
            slot=inp.slot,
            spool_id=inp.spool_id,
            consumption_g=inp.threemf_used_g,
            method="3mf_emptied_idle",
            skip_reason=None,
            confidence=_threemf_confidence(inp.threemf_method),
        )
    return SlotDecision(
        slot=inp.slot,
        spool_id=inp.spool_id,
        consumption_g=0.0,
        method="no_evidence",
        skip_reason="EMPTIED_WHILE_IDLE: the tray went Empty while another slot was feeding; no slicer figure",
        confidence="none",
    )


def _decide_slot(inp: SlotInput, min_g: float, max_g: float) -> SlotDecision:
    idle = _emptied_idle(inp)
    if idle is not None:
        decision = idle
    elif inp.is_rfid:
        decision = _decide_rfid(inp, min_g)
    else:
        decision = _decide_nonrfid(inp)

    # Sanity gates
    _METHODS_EXEMPT_FROM_MIN = frozenset({
        "3mf", "3mf_depleted", "3mf_empty_at_finish", "3mf_depletion_suspect", "3mf_emptied_idle",
    })

    if decision.method != "no_evidence":
        if decision.consumption_g > max_g:
            return SlotDecision(
                slot=inp.slot,
                spool_id=inp.spool_id,
                consumption_g=decision.consumption_g,
                method="no_evidence",
                skip_reason=f"SANITY_CAP: {decision.consumption_g:.1f}g > max {max_g:.1f}g",
                confidence="none",
            )
        if (
            decision.consumption_g < min_g
            and decision.method not in _METHODS_EXEMPT_FROM_MIN
        ):
            return SlotDecision(
                slot=inp.slot,
                spool_id=inp.spool_id,
                consumption_g=decision.consumption_g,
                method="no_evidence",
                skip_reason=f"BELOW_MIN: {decision.consumption_g:.2f}g < min {min_g:.2f}g",
                confidence="none",
            )

    return decision


def _decide_rfid(inp: SlotInput, min_g: float) -> SlotDecision:
    if inp.start_g is None:
        return SlotDecision(
            slot=inp.slot,
            spool_id=inp.spool_id,
            consumption_g=0.0,
            method="no_evidence",
            skip_reason="DATA_LOSS: start_g not captured",
            confidence="none",
        )

    if inp.tray_empty or inp.end_g == 0.0:
        return SlotDecision(
            slot=inp.slot,
            spool_id=inp.spool_id,
            consumption_g=inp.start_g,
            method="rfid_delta_depleted",
            skip_reason=None,
            confidence="high",
        )

    if inp.end_g is not None and inp.end_g > 0:
        raw_delta = inp.start_g - inp.end_g
        rfid_consumption = max(0.0, raw_delta)
        # RFID zero/below-min fallback to 3MF. The fuel gauge is a coarse
        # integer-percent sensor (~10g resolution on a 1kg spool), so a
        # sub-resolution print can read an identical start/end and produce a
        # zero (or below-min) delta. When a valid slicer estimate exists,
        # trust it instead of discarding a real print as nothing-consumed.
        if (
            rfid_consumption < min_g
            and inp.threemf_used_g is not None
            and inp.threemf_used_g >= min_g
        ):
            return SlotDecision(
                slot=inp.slot,
                spool_id=inp.spool_id,
                consumption_g=inp.threemf_used_g,
                method="3mf",
                skip_reason="RFID_DELTA_ZERO_SLICER_FALLBACK",
                confidence=_threemf_confidence(inp.threemf_method),
            )
        # IN-1575: a gauge delta far above a confident slicer figure is a bad start reading, not filament used
        # (spool 140, 12-08: the tray read 100 % at print start, 450 g thirteen minutes earlier; 1000 - 180 = 820 g
        # for a 257.6 g print). Same limit as a doubtful depletion. Only a high-confidence match overrides the gauge.
        if (
            inp.threemf_used_g is not None
            and inp.threemf_used_g >= min_g
            and _threemf_confidence(inp.threemf_method) == "high"
            and rfid_consumption > depletion_suspect_limit(inp.threemf_used_g)
        ):
            return SlotDecision(
                slot=inp.slot,
                spool_id=inp.spool_id,
                consumption_g=inp.threemf_used_g,
                method="3mf",
                skip_reason="RFID_DELTA_IMPLAUSIBLE_SLICER_FALLBACK",
                confidence=_threemf_confidence(inp.threemf_method),
            )
        return SlotDecision(
            slot=inp.slot,
            spool_id=inp.spool_id,
            consumption_g=rfid_consumption,
            method="rfid_delta",
            skip_reason=None,
            confidence="high",
        )

    return SlotDecision(
        slot=inp.slot,
        spool_id=inp.spool_id,
        consumption_g=0.0,
        method="no_evidence",
        skip_reason="DATA_LOSS: end_g unavailable and tray not empty",
        confidence="none",
    )


def _decide_nonrfid(inp: SlotInput) -> SlotDecision:
    if inp.threemf_used_g is not None and not inp.tray_empty:
        return SlotDecision(
            slot=inp.slot,
            spool_id=inp.spool_id,
            consumption_g=inp.threemf_used_g,
            method="3mf",
            skip_reason=None,
            confidence=_threemf_confidence(inp.threemf_method),
        )

    if inp.threemf_used_g is not None and inp.tray_empty:
        if (
            inp.normal_finish
            and inp.empty_age_s is not None
            and inp.empty_age_s <= NEAR_FINISH_EMPTY_S
            and inp.threemf_method not in RUNOUT_SPLIT_METHODS
        ):
            return SlotDecision(
                slot=inp.slot,
                spool_id=inp.spool_id,
                consumption_g=inp.threemf_used_g,
                method="3mf_empty_at_finish",
                skip_reason=None,
                confidence=_threemf_confidence(inp.threemf_method),
            )
        if (
            inp.normal_finish
            and inp.threemf_method not in RUNOUT_SPLIT_METHODS
            and inp.spoolman_remaining is not None
            and inp.spoolman_remaining > depletion_suspect_limit(inp.threemf_used_g)
        ):
            return SlotDecision(
                slot=inp.slot,
                spool_id=inp.spool_id,
                consumption_g=inp.threemf_used_g,
                method="3mf_depletion_suspect",
                skip_reason=None,
                confidence="low",
            )
        if inp.spoolman_remaining is not None:
            consumption_g = max(inp.threemf_used_g, inp.spoolman_remaining)
        else:
            consumption_g = inp.threemf_used_g
        return SlotDecision(
            slot=inp.slot,
            spool_id=inp.spool_id,
            consumption_g=consumption_g,
            method="3mf_depleted",
            skip_reason=None,
            confidence="medium",
        )

    if inp.tray_empty and inp.spoolman_remaining is not None:
        if inp.end_g is not None and inp.end_g > 50.0:
            return SlotDecision(
                slot=inp.slot,
                spool_id=inp.spool_id,
                consumption_g=0.0,
                method="no_evidence",
                skip_reason=f"SPOOLMAN_CONTRADICTS_EMPTY: end_g={inp.end_g:.1f}g",
                confidence="none",
            )
        return SlotDecision(
            slot=inp.slot,
            spool_id=inp.spool_id,
            consumption_g=inp.spoolman_remaining,
            method="depleted_nonrfid",
            skip_reason=None,
            confidence="low",
        )

    return SlotDecision(
        slot=inp.slot,
        spool_id=inp.spool_id,
        consumption_g=0.0,
        method="no_evidence",
        skip_reason=_no_evidence_reason(inp),
        confidence="none",
    )


def _threemf_confidence(threemf_method: str | None) -> str:
    if threemf_method in ("exact_color_material", "single_filament_force"):
        return "high"
    # The parser emits "close_color_material(dist=N)", so match the prefix.
    if threemf_method and threemf_method.startswith("close_color_material"):
        return "medium"
    if threemf_method in ("lot_nr_color_material", "material_only_single"):
        return "medium"
    return "low"


def _no_evidence_reason(inp: SlotInput) -> str:
    if not inp.tray_empty and inp.threemf_used_g is None:
        return "NO_3MF_AND_TRAY_NOT_EMPTY"
    if inp.tray_empty and inp.spoolman_remaining is None:
        return "DEPLETED_BUT_NO_SPOOLMAN_REMAINING"
    return "UNKNOWN"
