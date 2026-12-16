"""
consumption_engine.py — Pure filament consumption decision engine.

Accepts fully-resolved SlotInput objects (all HA/Spoolman I/O already done)
and returns SlotDecision objects. No I/O, no side effects, no AppDaemon.

Decision tree per slot:

  RFID spool (IN-1805 2c, Decide 1a: the slicer wins where the 3MF covers the tray):
    tray_empty OR end_g == 0  → rfid_delta_depleted  (use start_g, confidence=high)
    3mf figure (high/medium)  → 3mf                   (use threemf_used_g; skip_reason says what
                                                        the gauge did: RFID_SLICER, or
                                                        RFID_DELTA_ZERO_SLICER_FALLBACK when it didn't
                                                        move, RFID_DELTA_IMPLAUSIBLE_SLICER_FALLBACK
                                                        when it dropped far more)
    3mf figure (low match, or shared with a same-filament tray in a runout chain)
                              → 3mf only when the gauge didn't move, else rfid_delta
    no 3mf, end_g > 0         → rfid_delta            (use max(0, start_g - end_g), confidence=high)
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
    # IN-1805 2c: another tray used in this print holds a spool of the same filament (a runout chain), so the 3MF
    # figure is that filament's total, not this tray's. The slicer then wins only where the gauge didn't move.
    threemf_shared: bool = False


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
    # The depletion branch stays ahead of the slicer: a tray that ran out while feeding used its whole start reading.
    # (One that emptied while idle was taken by _emptied_idle; runout splits never reach here.)
    if inp.start_g is not None and (inp.tray_empty or inp.end_g == 0.0):
        return SlotDecision(
            slot=inp.slot,
            spool_id=inp.spool_id,
            consumption_g=inp.start_g,
            method="rfid_delta_depleted",
            skip_reason=None,
            confidence="high",
        )

    gauge_delta = None
    if inp.start_g is not None and inp.end_g is not None and inp.end_g > 0:
        gauge_delta = max(0.0, inp.start_g - inp.end_g)

    slicer = _rfid_slicer(inp, gauge_delta, min_g)
    if slicer is not None:
        return slicer

    if inp.start_g is None:
        return SlotDecision(
            slot=inp.slot,
            spool_id=inp.spool_id,
            consumption_g=0.0,
            method="no_evidence",
            skip_reason="DATA_LOSS: start_g not captured",
            confidence="none",
        )

    if gauge_delta is not None:
        # The gauge alone (a tray the 3MF doesn't cover, or a low-confidence match the gauge contradicts): only a
        # positive delta counts; BELOW_MIN drops a still gauge. A tag change never gets here (swap detection).
        return SlotDecision(
            slot=inp.slot,
            spool_id=inp.spool_id,
            consumption_g=gauge_delta,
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


def _rfid_slicer(inp: SlotInput, gauge_delta: float | None, min_g: float) -> SlotDecision | None:
    """IN-1805 2c (Decide 1a): an RFID slot the 3MF covers is charged the slicer grams (x progress on a partial
    print, applied upstream). The skip_reason says what the gauge did, for the caller's logs and marks:
      RFID_DELTA_ZERO_SLICER_FALLBACK        the gauge didn't move (IN-1170 stuck mark, IN-1493 owed grams)
      RFID_DELTA_IMPLAUSIBLE_SLICER_FALLBACK the gauge dropped far more than the slicer (IN-1575: a bad start reading)
      RFID_SLICER                            anything else
    A low-confidence match may be the wrong tray, and a shared figure (threemf_shared) is more than this tray used,
    so in both a gauge that moved still wins (None)."""
    if inp.threemf_used_g is None or inp.threemf_used_g <= 0:
        return None
    still = gauge_delta is None or gauge_delta < min_g
    confidence = _threemf_confidence(inp.threemf_method)
    if (confidence == "low" or inp.threemf_shared) and not still:
        return None
    if gauge_delta is not None and gauge_delta < min_g:
        reason = "RFID_DELTA_ZERO_SLICER_FALLBACK"
    elif gauge_delta is not None and gauge_delta > depletion_suspect_limit(inp.threemf_used_g):
        reason = "RFID_DELTA_IMPLAUSIBLE_SLICER_FALLBACK"
    else:
        reason = "RFID_SLICER"
    return SlotDecision(
        slot=inp.slot,
        spool_id=inp.spool_id,
        consumption_g=inp.threemf_used_g,
        method="3mf",
        skip_reason=reason,
        confidence=confidence,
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
