"""
SolarSense EMS — SS-16 Vision Stabilization & Electrical PR Sensor Fusion
==========================================================================
Layer 1: Per-stream Exponential Moving Average (EMA) smoothing, hysteresis
         condition switching, and locked rooftop ROI box tracking.
Layer 3: Weather-proof fusion of calibrated optical soiling probabilities
         with live GoodWe electrical Performance Ratio (PR) loss so light
         urban dust never triggers false wash alarms when kWh output is healthy.
"""

from __future__ import annotations

from collections import OrderedDict
from collections.abc import Mapping
from dataclasses import dataclass
import threading
import time
from typing import Literal, Optional

from src.vision.roi_detector import NormalizedBox

SoilingTier = Literal[
    "clean",
    "light_dust",
    "moderate_dust",
    "heavy_dust",
    "spot_soiling",
    "electrical_fault",
    "physical_damage",
    "uncertain",
]
SeverityLevel = Literal["NONE", "LOW", "MEDIUM", "HIGH", "CRITICAL", "EMERGENCY"]
FusionMode = Literal["visual_plus_pr", "visual_only", "ood_rejected"]

STRUCTURAL_OVERRIDE_CLASSES = frozenset({"physical_damage", "electrical_damage"})


@dataclass(frozen=True, slots=True)
class SmoothedFrameDTO:
    """Immutable output of Layer 1 temporal smoothing for one CCTV frame."""

    condition: str
    confidence: float
    probabilities: dict[str, float]
    locked_roi_box: Optional[NormalizedBox]
    frames_smoothed: int


@dataclass
class _StreamState:
    ema_probs: dict[str, float]
    active_condition: str
    locked_roi_box: Optional[NormalizedBox]
    frames_smoothed: int
    updated_at: float


class StreamTemporalSmoother:
    """
    Thread-safe bounded LRU temporal smoother enforcing:
    - EMA smoothing (`alpha * current + (1 - alpha) * prev`) on non-OOD class probabilities.
    - Hysteresis margin preventing single-frame verdict flapping.
    - Locked ROI box across consecutive frames on the same camera stream.
    """

    def __init__(
        self,
        *,
        alpha: float = 0.25,
        hysteresis_margin: float = 0.06,
        max_streams: int = 64,
        idle_ttl_seconds: float = 300.0,
    ) -> None:
        if not (0.0 < alpha <= 1.0):
            raise ValueError(f"alpha must be in (0, 1], got {alpha}")
        if not (0.0 <= hysteresis_margin <= 0.5):
            raise ValueError(f"hysteresis_margin must be in [0, 0.5], got {hysteresis_margin}")
        self.alpha = float(alpha)
        self.hysteresis_margin = float(hysteresis_margin)
        self.max_streams = max(1, int(max_streams))
        self.idle_ttl_seconds = max(1.0, float(idle_ttl_seconds))
        self._lock = threading.Lock()
        self._streams: OrderedDict[str, _StreamState] = OrderedDict()

    def get_locked_roi(self, stream_id: str) -> Optional[NormalizedBox]:
        """Returns the locked ROI box for `stream_id` if active and not expired."""
        now = time.monotonic()
        with self._lock:
            st = self._streams.get(stream_id)
            if st is None:
                return None
            if (now - st.updated_at) > self.idle_ttl_seconds:
                self._streams.pop(stream_id, None)
                return None
            return st.locked_roi_box

    def reset(self, stream_id: Optional[str] = None) -> None:
        """Clears state for one stream (or all streams when `stream_id` is None)."""
        with self._lock:
            if stream_id is None:
                self._streams.clear()
            else:
                self._streams.pop(stream_id, None)

    def update(
        self,
        stream_id: str,
        raw_probs: Mapping[str, float],
        *,
        is_ood: bool = False,
        roi_box: Optional[NormalizedBox] = None,
        roi_applied: bool = False,
    ) -> SmoothedFrameDTO:
        """Updates EMA probabilities & hysteresis condition for `stream_id`."""
        now = time.monotonic()
        clean_probs = {k: max(0.0, float(v)) for k, v in raw_probs.items()}
        total = sum(clean_probs.values())
        if total > 0.0:
            clean_probs = {k: v / total for k, v in clean_probs.items()}

        with self._lock:
            st = self._streams.get(stream_id)
            if st is not None and (now - st.updated_at) > self.idle_ttl_seconds:
                self._streams.pop(stream_id, None)
                st = None

            if is_ood:
                if st is not None:
                    st.updated_at = now
                    probs_out = {k: round(v, 4) for k, v in st.ema_probs.items()}
                    cond_out = st.active_condition
                    conf_out = round(st.ema_probs.get(cond_out, 0.0), 4)
                    return SmoothedFrameDTO(
                        condition=cond_out,
                        confidence=conf_out,
                        probabilities=probs_out,
                        locked_roi_box=st.locked_roi_box,
                        frames_smoothed=st.frames_smoothed,
                    )
                top_cls = max(clean_probs, key=clean_probs.get) if clean_probs else "clean"
                return SmoothedFrameDTO(
                    condition=top_cls,
                    confidence=round(clean_probs.get(top_cls, 0.0), 4),
                    probabilities={k: round(v, 4) for k, v in clean_probs.items()},
                    locked_roi_box=roi_box if roi_applied else None,
                    frames_smoothed=1,
                )

            if st is None:
                top_cls = max(clean_probs, key=clean_probs.get) if clean_probs else "clean"
                st = _StreamState(
                    ema_probs=dict(clean_probs),
                    active_condition=top_cls,
                    locked_roi_box=roi_box if roi_applied else None,
                    frames_smoothed=1,
                    updated_at=now,
                )
                self._streams[stream_id] = st
            else:
                keys = set(st.ema_probs.keys()) | set(clean_probs.keys())
                blended = {
                    k: self.alpha * clean_probs.get(k, 0.0) + (1.0 - self.alpha) * st.ema_probs.get(k, 0.0)
                    for k in keys
                }
                btotal = sum(blended.values())
                if btotal > 0.0:
                    blended = {k: v / btotal for k, v in blended.items()}
                st.ema_probs = blended
                st.frames_smoothed += 1
                st.updated_at = now
                if st.locked_roi_box is None and roi_applied and roi_box is not None:
                    st.locked_roi_box = roi_box

                candidate = max(blended, key=blended.get)
                cur = st.active_condition
                cand_p = blended.get(candidate, 0.0)
                cur_p = blended.get(cur, 0.0)
                # Structural damage overrides bypass hysteresis above 0.50; other shifts need margin.
                if candidate != cur:
                    if (
                        (candidate in STRUCTURAL_OVERRIDE_CLASSES and cand_p >= 0.50)
                        or (cand_p >= cur_p + self.hysteresis_margin)
                    ):
                        st.active_condition = candidate

                self._streams.move_to_end(stream_id)

            while len(self._streams) > self.max_streams:
                self._streams.popitem(last=False)

            probs_rounded = {k: round(v, 4) for k, v in st.ema_probs.items()}
            active = st.active_condition
            return SmoothedFrameDTO(
                condition=active,
                confidence=round(st.ema_probs.get(active, 0.0), 4),
                probabilities=probs_rounded,
                locked_roi_box=st.locked_roi_box,
                frames_smoothed=st.frames_smoothed,
            )


@dataclass(frozen=True, slots=True)
class ElectricalPRContext:
    """Electrical Performance Ratio context sourced from `SiteSoilingService`."""

    electrical_loss_pct: Optional[float]
    daily_loss_kwh: Optional[float] = None
    source: Literal["live", "recorded", "unavailable"] = "unavailable"
    days_since_clean: Optional[int] = None


@dataclass(frozen=True, slots=True)
class FusedSoilingVerdictDTO:
    """Calibrated Layer 3 soiling verdict fused with electrical Performance Ratio."""

    soiling_tier: SoilingTier
    tier_label: str
    severity: SeverityLevel
    requires_cleaning: bool
    effective_derate_pr: float
    fusion_mode: FusionMode
    electrical_pr_loss_pct: Optional[float]
    recommended_action: str


def pr_loss_pct_from_curve(model_pr: list[float] | tuple[float, ...]) -> Optional[float]:
    """Computes percentage PR degradation from the start (clean anchor) to end of `model_pr`."""
    if len(model_pr) < 2:
        return None
    clean_pr = float(model_pr[0])
    latest_pr = float(model_pr[-1])
    if clean_pr <= 0.0:
        return None
    return round(max(0.0, (1.0 - latest_pr / clean_pr) * 100.0), 2)


def fuse_visual_and_electrical(
    condition: str,
    smoothed_probs: Mapping[str, float],
    *,
    is_ood: bool = False,
    pr_context: Optional[ElectricalPRContext] = None,
    projected_loss_pkr: Optional[float] = None,
    wash_cost_pkr: Optional[float] = None,
    dry_spell_text: Optional[str] = None,
) -> FusedSoilingVerdictDTO:
    """
    Fuses smoothed visual class probabilities with live GoodWe electrical PR loss.
    Safety overrides (glass fracture, electrical fault, localized bird drop) always
    surface regardless of electrical PR. Uniform dust tiers are grounded in real kWh loss.
    """
    if is_ood:
        return FusedSoilingVerdictDTO(
            soiling_tier="uncertain",
            tier_label="Uncertain / OOD frame",
            severity="NONE",
            requires_cleaning=False,
            effective_derate_pr=0.0,
            fusion_mode="ood_rejected",
            electrical_pr_loss_pct=None,
            recommended_action=(
                "Uncertain / out-of-distribution frame — check camera framing, lighting, "
                "or lens obstruction before scheduling maintenance."
            ),
        )

    pr_loss = pr_context.electrical_loss_pct if pr_context is not None else None
    fusion_mode: FusionMode = "visual_plus_pr" if pr_loss is not None else "visual_only"
    pr_suffix = f" (electrical PR loss: -{pr_loss:.1f}%)" if pr_loss is not None else ""

    # Safety-first structural / localized spot overrides
    top_p = float(smoothed_probs.get(condition, 0.0))
    if condition == "physical_damage" and top_p >= 0.45:
        return FusedSoilingVerdictDTO(
            soiling_tier="physical_damage",
            tier_label="Physical glass damage",
            severity="EMERGENCY",
            requires_cleaning=False,
            effective_derate_pr=0.35,
            fusion_mode=fusion_mode,
            electrical_pr_loss_pct=pr_loss,
            recommended_action=(
                "EMERGENCY STRING ISOLATION & MODULE REPLACEMENT — tempered glass fracture "
                f"(~35% derate); insulation fault hazard during rain{pr_suffix}."
            ),
        )
    if condition == "electrical_damage" and top_p >= 0.45:
        return FusedSoilingVerdictDTO(
            soiling_tier="electrical_fault",
            tier_label="Electrical anomaly",
            severity="CRITICAL",
            requires_cleaning=False,
            effective_derate_pr=0.25,
            fusion_mode=fusion_mode,
            electrical_pr_loss_pct=pr_loss,
            recommended_action=(
                "DISPATCH ELECTRICAL TECHNICIAN — junction box / bypass diode anomaly "
                f"(~25% derate); inspect string Voc/Isc and connectors{pr_suffix}."
            ),
        )
    if condition == "bird_drop" and top_p >= 0.45:
        return FusedSoilingVerdictDTO(
            soiling_tier="spot_soiling",
            tier_label="Localized bird droppings",
            severity="HIGH",
            requires_cleaning=True,
            effective_derate_pr=0.12,
            fusion_mode=fusion_mode,
            electrical_pr_loss_pct=pr_loss,
            recommended_action=(
                "IMMEDIATE SPOT WASH REQUIRED — localized biological shading (~12% derate) "
                f"risks bypass diode conduction and cell hot-spotting{pr_suffix}."
            ),
        )

    dust_p = float(smoothed_probs.get("dusty", 0.0))
    roi_clause = ""
    if projected_loss_pkr is not None and wash_cost_pkr is not None and dry_spell_text:
        roi_clause = (
            f" Projected loss PKR {projected_loss_pkr:,.0f} over {dry_spell_text} "
            f"vs. PKR {wash_cost_pkr:,.0f} wash."
        )

    # Heavy soiling: confirmed high electrical PR loss (>=14%) or very strong visual + PR loss
    if (pr_loss is not None and pr_loss >= 14.0) or (
        dust_p >= 0.85 and (pr_loss is None or pr_loss >= 10.0)
    ):
        derate = round(max((pr_loss or 12.0) / 100.0, 0.12), 4)
        return FusedSoilingVerdictDTO(
            soiling_tier="heavy_dust",
            tier_label="Heavy soiling — schedule wash",
            severity="HIGH",
            requires_cleaning=True,
            effective_derate_pr=derate,
            fusion_mode=fusion_mode,
            electrical_pr_loss_pct=pr_loss,
            recommended_action=(
                f"Schedule panel wash — heavy soiling (~{derate*100:.0f}% derate){pr_suffix}.{roi_clause}"
            ),
        )

    # Moderate dust: meaningful PR loss (>=8%) or confident visual dust corroborated by PR (>=6%)
    if (pr_loss is not None and pr_loss >= 8.0) or (
        dust_p >= 0.72 and (pr_loss is None or pr_loss >= 6.0)
    ):
        derate = round(max((pr_loss or 6.0) / 100.0, 0.06), 4)
        return FusedSoilingVerdictDTO(
            soiling_tier="moderate_dust",
            tier_label="Moderate dust — monitor",
            severity="MEDIUM",
            requires_cleaning=True,
            effective_derate_pr=derate,
            fusion_mode=fusion_mode,
            electrical_pr_loss_pct=pr_loss,
            recommended_action=(
                f"Monitor soiling buildup — moderate dust (~{derate*100:.0f}% derate){pr_suffix}.{roi_clause}"
            ),
        )

    # Light urban dust (typical Lahore dry rooftops — NO false wash alarm!)
    if dust_p >= 0.35 or (pr_loss is not None and pr_loss >= 3.0):
        derate = round((pr_loss / 100.0) if pr_loss is not None else 0.03, 4)
        return FusedSoilingVerdictDTO(
            soiling_tier="light_dust",
            tier_label="Light urban dust (normal)",
            severity="LOW",
            requires_cleaning=False,
            effective_derate_pr=derate,
            fusion_mode=fusion_mode,
            electrical_pr_loss_pct=pr_loss,
            recommended_action=(
                f"No wash needed — light urban dust is normal for Lahore roofs{pr_suffix}. "
                "Output remains healthy."
            ),
        )

    # Clean
    return FusedSoilingVerdictDTO(
        soiling_tier="clean",
        tier_label="Clean",
        severity="NONE",
        requires_cleaning=False,
        effective_derate_pr=0.0,
        fusion_mode=fusion_mode,
        electrical_pr_loss_pct=pr_loss,
        recommended_action=(
            f"No action required — array optical transmittance is nominal{pr_suffix}."
        ),
    )
