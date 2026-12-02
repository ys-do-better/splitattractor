from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any, Literal

from .domain_profiles import budget_stagnation_threshold, extract_error_signature
from .indexed_ltm import GroundingRecord


SplitAttractorMode = Literal["sa", "naive", "lenient"]


def _clip01(value: float) -> float:
    return max(0.0, min(1.0, float(value)))


@dataclass(frozen=True)
class CandidateSignal:
    """Evidence evaluation u_i(t) and condition-matching metadata for one schema."""

    abstract_id: str
    u_score: float
    capability_match: float
    causal_match: float
    trigger_match: float
    condition_matched: bool
    grounding: GroundingRecord
    matched_cues: tuple[str, ...] = ()
    causal_locus: str = "unspecified"
    capability: str = "repository-contract"

    def json(self) -> dict[str, Any]:
        return {
            "abstract_id": self.abstract_id,
            "u_score": round(self.u_score, 4),
            "capability_match": round(self.capability_match, 4),
            "causal_match": round(self.causal_match, 4),
            "trigger_match": round(self.trigger_match, 4),
            "condition_matched": self.condition_matched,
            "matched_cues": list(self.matched_cues),
            "causal_locus": self.causal_locus,
            "capability": self.capability,
        }


@dataclass(frozen=True)
class SplitAttractorStepResult:
    """Complete snapshot of PFG, hDeltaK, and gate g_t after one discrete step."""

    step: int
    mode: SplitAttractorMode
    state: str
    gate: int
    p_scores: dict[str, float]
    h_scores: dict[str, float]
    u_scores: dict[str, float]
    refractory: dict[str, float]
    active_abstract_id: str | None
    previous_abstract_id: str | None
    active_grounding: GroundingRecord | None
    transition: str
    reason: str
    pfg_summary: dict[str, Any] = field(default_factory=dict)

    def to_wm_snapshot(self) -> dict[str, Any]:
        return {
            "step": self.step,
            "mode": self.mode,
            "state": self.state,
            "gate": self.gate,
            "active_abstract_id": self.active_abstract_id,
            "previous_abstract_id": self.previous_abstract_id,
            "transition": self.transition,
            "reason": self.reason,
            "pfg": {
                "p_scores": {k: round(v, 4) for k, v in self.p_scores.items()},
                "u_scores": {k: round(v, 4) for k, v in self.u_scores.items()},
                "refractory": {k: round(v, 4) for k, v in self.refractory.items() if v > 1e-4},
                **self.pfg_summary,
            },
            "hdk": {
                "h_scores": {k: round(v, 4) for k, v in self.h_scores.items() if v > 1e-4},
                "latched_abstract_id": self.active_abstract_id,
                "grounding_id": (
                    self.active_grounding.grounding_id if self.active_grounding else None
                ),
            },
        }

    def json(self) -> dict[str, Any]:
        payload = self.to_wm_snapshot()
        payload["grounding"] = (
            [self.active_grounding.json()] if self.active_grounding is not None else []
        )
        return payload


class SplitAttractorWM:
    """MetaCoRSI V24 Split-Attractor Working Memory (SA-WM).

    Implements the minimal two-state recurrent model inspired by Lanz et al. (Nature, 2026):
        p_i(t) = sigma( u_eff_i(t) + g_{t-1} * w1 * h_i(t-1) )
        h_i(t) = g_t * sigma( (1 - alpha) * h_i(t-1) + alpha * w2 * p_i(t) )   [for Top-1 i*]

    Modes:
    - "sa" (V24-SA): bidirectional feedback (w1 > 0) and slow recurrent integration (0 < alpha < 1).
    - "naive" (V24-Naive): w1 = 0, alpha = 1.0 (no recurrent feedback from hDeltaK to PFG).
    - "lenient" (V25-Lenient): bidirectional coupling like "sa", plus diagnostic-evidence gating
      (lexical overlap alone does not open the gate) and condition-matched pre-filtering before
      Top-1 selection so high-score unmatched noise cannot shadow a valid matched candidate.
    """

    def __init__(
        self,
        *,
        mode: SplitAttractorMode = "sa",
        w1: float = 0.35,
        w2: float = 1.0,
        alpha: float = 0.45,
        open_threshold: float = 0.42,
        maintain_threshold: float = 0.22,
        refractory_penalty: float = 0.35,
        refractory_decay: float = 0.60,
        stagnation_threshold: int | None = None,
        max_steps: int | None = None,
        stagnation_ratio: float = 0.08,
        max_stagnation_steps: int | None = None,
        filter_matched_first: bool | None = None,
        require_diagnostic_evidence: bool | None = None,
    ) -> None:
        if mode not in {"sa", "naive", "lenient"}:
            raise ValueError(f"unsupported SplitAttractorWM mode: {mode}")
        self.mode: SplitAttractorMode = mode
        self.w1 = float(w1) if mode in {"sa", "lenient"} else 0.0
        self.w2 = float(w2)
        self.alpha = float(alpha) if mode in {"sa", "lenient"} else 1.0
        self.open_threshold = float(open_threshold)
        self.maintain_threshold = float(maintain_threshold)
        self.refractory_penalty = float(refractory_penalty)
        self.refractory_decay = float(refractory_decay)
        if stagnation_threshold is not None:
            self.stagnation_threshold = max(1, int(stagnation_threshold))
        else:
            self.stagnation_threshold = budget_stagnation_threshold(
                max_steps,
                ratio=stagnation_ratio,
                default=2,
                max_cap=max_stagnation_steps,
            )
        self.filter_matched_first = (
            (mode == "lenient")
            if filter_matched_first is None
            else bool(filter_matched_first)
        )
        self.require_diagnostic_evidence = (
            (mode == "lenient")
            if require_diagnostic_evidence is None
            else bool(require_diagnostic_evidence)
        )

        self.step_count: int = 0
        self.gate: int = 0
        self.state: str = "TRACKING"
        self.p_state: dict[str, float] = {}
        self.h_state: dict[str, float] = {}
        self.refractory: dict[str, float] = {}
        self.active_abstract_id: str | None = None
        self.active_grounding: GroundingRecord | None = None
        self.history: list[SplitAttractorStepResult] = []
        self._counterevidence_onset_step: int | None = None
        self._retraction_latencies: list[int] = []
        self._last_error_signature: str = ""

    def reset(self) -> None:
        self.step_count = 0
        self.gate = 0
        self.state = "TRACKING"
        self.p_state.clear()
        self.h_state.clear()
        self.refractory.clear()
        self.active_abstract_id = None
        self.active_grounding = None
        self.history.clear()
        self._counterevidence_onset_step = None
        self._retraction_latencies.clear()
        self._last_error_signature = ""

    def _decay_refractory(self) -> None:
        updated: dict[str, float] = {}
        for key, value in self.refractory.items():
            decayed = value * self.refractory_decay
            if decayed >= 0.02:
                updated[key] = decayed
        self.refractory = updated

    def step(
        self,
        candidates: tuple[CandidateSignal, ...],
        *,
        has_live_evidence: bool = False,
        has_diagnostic_evidence: bool | None = None,
        explicit_counterevidence: bool = False,
        stagnation_steps: int = 0,
        ordinary_command_failure: bool = False,
        error_signature: str | None = None,
        pfg_summary: dict[str, Any] | None = None,
    ) -> SplitAttractorStepResult:
        """Advance PFG and hDeltaK by one step under disinhibitory/re-inhibitory gating."""
        self.step_count += 1
        step_idx = self.step_count
        prev_abstract_id = self.active_abstract_id
        prev_gate = self.gate
        summary_payload = dict(pfg_summary or {})
        summary_payload.setdefault("has_live_evidence", bool(has_live_evidence))
        if has_diagnostic_evidence is None:
            diagnostic_evidence = bool(
                summary_payload.get("has_diagnostic_evidence", has_live_evidence)
            )
        else:
            diagnostic_evidence = bool(has_diagnostic_evidence)
        summary_payload["has_diagnostic_evidence"] = diagnostic_evidence
        sig_value = (
            error_signature
            if error_signature is not None
            else str(summary_payload.get("error_signature") or "")
        )
        error_signature_changed = bool(
            sig_value and self._last_error_signature and sig_value != self._last_error_signature
        )
        if sig_value:
            self._last_error_signature = sig_value
        summary_payload["error_signature_changed"] = error_signature_changed

        # Decay short-term refractory penalties from earlier retractions.
        self._decay_refractory()

        by_id: dict[str, CandidateSignal] = {c.abstract_id: c for c in candidates}
        all_ids = sorted(set(by_id) | set(self.h_state))

        if explicit_counterevidence and self._counterevidence_onset_step is None:
            self._counterevidence_onset_step = step_idx

        # ------------------------------------------------------------------
        # 1. Check Re-inhibitory Erasing (g_t: 1 -> 0) before recurrent hold
        # ------------------------------------------------------------------
        should_erase = False
        erase_reason = ""
        if prev_gate == 1 and prev_abstract_id is not None:
            current_signal = by_id.get(prev_abstract_id)
            if explicit_counterevidence:
                should_erase = True
                erase_reason = "explicit counterevidence refuted latched hypothesis"
            elif stagnation_steps >= self.stagnation_threshold:
                # Re-verify whether current evidence still matches the latched schema's conditions
                still_strongly_supported = (
                    current_signal is not None
                    and current_signal.condition_matched
                    and current_signal.u_score >= self.open_threshold
                )
                if not still_strongly_supported and not error_signature_changed:
                    should_erase = True
                    erase_reason = (
                        f"persistent stagnation ({stagnation_steps} steps) without "
                        "confirming condition support"
                    )
                elif stagnation_steps >= self.stagnation_threshold + 1:
                    should_erase = True
                    erase_reason = (
                        f"persistent stagnation ({stagnation_steps} steps) exceeded hard limit"
                    )
            # Note: ordinary_command_failure alone deliberately does NOT erase!

        if should_erase and prev_abstract_id is not None:
            # Apply short-term refractory penalty to the retracted schema, clear hDeltaK
            self.refractory[prev_abstract_id] = self.refractory_penalty
            self.gate = 0
            self.h_state = {aid: 0.0 for aid in all_ids}
            self.active_abstract_id = None
            self.active_grounding = None
            self.state = "REINHIBITED_RESET"
            if self._counterevidence_onset_step is not None:
                self._retraction_latencies.append(step_idx - self._counterevidence_onset_step)
                self._counterevidence_onset_step = None

            u_scores: dict[str, float] = {}
            p_scores: dict[str, float] = {}
            for aid in all_ids:
                raw_u = by_id[aid].u_score if aid in by_id else 0.0
                u_scores[aid] = raw_u
                u_eff = _clip01(raw_u - self.refractory.get(aid, 0.0))
                p_scores[aid] = _clip01(u_eff)
            self.p_state = p_scores

            result = SplitAttractorStepResult(
                step=step_idx,
                mode=self.mode,
                state=self.state,
                gate=0,
                p_scores=dict(p_scores),
                h_scores={},
                u_scores=u_scores,
                refractory=dict(self.refractory),
                active_abstract_id=None,
                previous_abstract_id=prev_abstract_id,
                active_grounding=None,
                transition="reinhibitory_erase",
                reason=erase_reason,
                pfg_summary=summary_payload,
            )
            self.history.append(result)
            return result

        # ------------------------------------------------------------------
        # 2. Compute PFG activation p_i(t) = sigma(u_eff_i(t) + g_{t-1} * w1 * h_i(t-1))
        # ------------------------------------------------------------------
        u_scores = {}
        p_scores = {}
        for aid in all_ids:
            sig = by_id.get(aid)
            raw_u = sig.u_score if sig is not None else 0.0
            u_scores[aid] = raw_u
            penalty = self.refractory.get(aid, 0.0)
            # If fresh strong condition-matched evidence supports a previously retracted
            # schema, allow it to overcome the residual refractory penalty.
            if sig is not None and sig.condition_matched and raw_u >= self.open_threshold + 0.12:
                penalty *= 0.35
            u_eff = _clip01(raw_u - penalty)
            recurrent_boost = prev_gate * self.w1 * self.h_state.get(aid, 0.0)
            p_scores[aid] = _clip01(u_eff + recurrent_boost)
        self.p_state = p_scores

        if not by_id:
            self.gate = 0
            self.state = "TRACKING"
            self.h_state = {}
            self.active_abstract_id = None
            self.active_grounding = None
            result = SplitAttractorStepResult(
                step=step_idx,
                mode=self.mode,
                state=self.state,
                gate=0,
                p_scores={},
                h_scores={},
                u_scores={},
                refractory=dict(self.refractory),
                active_abstract_id=None,
                previous_abstract_id=prev_abstract_id,
                active_grounding=None,
                transition="stay_tracking",
                reason="no candidate abstractions available",
                pfg_summary=summary_payload,
            )
            self.history.append(result)
            return result

        # Rank candidates by PFG activation p_i(t), breaking ties by condition_matched & raw u_i(t)
        raw_winner_id = max(
            by_id,
            key=lambda aid: (
                round(p_scores.get(aid, 0.0), 6),
                1 if by_id[aid].condition_matched else 0,
                round(u_scores.get(aid, 0.0), 6),
                aid,
            ),
        )
        matched_ids = [aid for aid in by_id if by_id[aid].condition_matched]
        summary_payload["matched_candidate_count"] = len(matched_ids)
        summary_payload["noise_top1_filtered"] = False

        if self.filter_matched_first:
            # V25-Lenient: filter to condition-matched candidates BEFORE picking Top-1
            # so high-score unmatched noise cannot hog Top-1 and block a matched schema.
            if matched_ids:
                ranked_pool = sorted(
                    matched_ids,
                    key=lambda aid: (
                        -round(p_scores.get(aid, 0.0), 6),
                        -round(u_scores.get(aid, 0.0), 6),
                        aid,
                    ),
                )
                winner_id = ranked_pool[0]
                runner_up_p = p_scores.get(ranked_pool[1], 0.0) if len(ranked_pool) > 1 else 0.0
                if raw_winner_id != winner_id and not by_id[raw_winner_id].condition_matched:
                    summary_payload["noise_top1_filtered"] = True
                    summary_payload["filtered_noise_id"] = raw_winner_id
                    summary_payload["filtered_noise_p"] = round(
                        p_scores.get(raw_winner_id, 0.0), 4
                    )
            else:
                winner_id = raw_winner_id
                runner_up_p = 0.0
        else:
            ranked_all = sorted(
                by_id,
                key=lambda aid: (
                    -round(p_scores.get(aid, 0.0), 6),
                    -(1 if by_id[aid].condition_matched else 0),
                    -round(u_scores.get(aid, 0.0), 6),
                    aid,
                ),
            )
            winner_id = ranked_all[0]
            runner_up_p = p_scores.get(ranked_all[1], 0.0) if len(ranked_all) > 1 else 0.0
        winner_sig = by_id[winner_id]
        winner_p = p_scores.get(winner_id, 0.0)
        summary_payload["winner_margin"] = round(max(0.0, winner_p - runner_up_p), 4)

        # ------------------------------------------------------------------
        # 3. Disinhibitory Gating Decision (g_t in {0, 1})
        # ------------------------------------------------------------------
        transition = "stay_tracking"
        reason = ""

        if prev_gate == 0:
            # Gate is closed: require live evidence + condition match + threshold
            # In V25-Lenient, lexical overlap without diagnostic/failure evidence cannot open.
            diagnostic_gate_ok = (
                diagnostic_evidence if self.require_diagnostic_evidence else True
            )
            if (
                has_live_evidence
                and diagnostic_gate_ok
                and winner_sig.condition_matched
                and winner_p >= self.open_threshold
            ):
                self.gate = 1
                self.state = "LATCHED"
                self.active_abstract_id = winner_id
                self.active_grounding = winner_sig.grounding
                transition = "disinhibitory_write"
                noise_note = (
                    f"; filtered_noise={summary_payload['filtered_noise_id']}"
                    f"(p={summary_payload['filtered_noise_p']:.3f})"
                    if summary_payload.get("noise_top1_filtered")
                    else ""
                )
                reason = (
                    f"disinhibition triggered: {winner_id} matched conditions "
                    f"(cues={list(winner_sig.matched_cues)}, p={winner_p:.3f} >= {self.open_threshold:.3f}{noise_note})"
                )
            else:
                self.gate = 0
                self.state = "TRACKING"
                self.active_abstract_id = None
                self.active_grounding = None
                transition = "stay_tracking"
                if not has_live_evidence:
                    reason = "gate closed: awaiting live repository/RCA evidence (Step 0 inhibition)"
                elif not diagnostic_gate_ok:
                    reason = (
                        "gate closed: lexical overlap without diagnostic/failure evidence "
                        "does not open lenient gate"
                    )
                elif not winner_sig.condition_matched:
                    reason = (
                        f"gate closed: top candidate {winner_id} (p={winner_p:.3f}) "
                        "does not match causal/trigger preconditions in current evidence"
                    )
                else:
                    reason = (
                        f"gate closed: top candidate {winner_id} p={winner_p:.3f} "
                        f"< open_threshold={self.open_threshold:.3f}"
                    )
        else:
            # Gate was already open (prev_gate == 1) and no explicit erase triggered.
            latched_id = prev_abstract_id or winner_id
            latched_p = p_scores.get(latched_id, 0.0)
            if self.mode in {"sa", "lenient"} and latched_p >= self.maintain_threshold and latched_id in by_id:
                # In a true Split Attractor (V24-SA), the closed PFG-hDeltaK recurrent
                # loop and fast lateral inhibition lock the active bump in place until
                # re-inhibition (counterevidence or stagnation) breaks the loop.
                self.gate = 1
                self.state = "LATCHED"
                self.active_abstract_id = latched_id
                self.active_grounding = by_id[latched_id].grounding
                transition = "sustained_latch"
                reason = (
                    f"sustained attractor lock on {latched_id} (p={latched_p:.3f}, "
                    f"ordinary_failure_ignored={ordinary_command_failure})"
                )
            elif winner_id == latched_id and latched_p >= self.maintain_threshold:
                self.gate = 1
                self.state = "LATCHED"
                self.active_abstract_id = latched_id
                self.active_grounding = by_id[latched_id].grounding
                transition = "sustained_latch"
                reason = (
                    f"sustained latch on {latched_id} (p={latched_p:.3f}, "
                    f"ordinary_failure_ignored={ordinary_command_failure})"
                )
            elif (
                winner_id != latched_id
                and winner_sig.condition_matched
                and winner_p >= self.open_threshold
                and winner_p > latched_p
            ):
                # In V24-Naive (w1=0), lack of attractor locking allows mid-run switching
                self.gate = 1
                self.state = "LATCHED"
                self.active_abstract_id = winner_id
                self.active_grounding = winner_sig.grounding
                transition = "attractor_switch"
                reason = (
                    f"competing candidate {winner_id} (p={winner_p:.3f}) overcame "
                    f"latched {latched_id} (p={latched_p:.3f})"
                )
            elif latched_p >= self.maintain_threshold and latched_id in by_id:
                # Winner did not meet condition_matched to take over; keep latched_id
                self.gate = 1
                self.state = "LATCHED"
                self.active_abstract_id = latched_id
                self.active_grounding = by_id[latched_id].grounding
                transition = "sustained_latch"
                reason = (
                    f"retained latch on {latched_id} (p={latched_p:.3f}); "
                    f"challenger {winner_id} lacked condition match"
                )
            else:
                # Signal decayed below maintenance threshold (commonly in V24-Naive where w1=0)
                self.gate = 0
                self.state = "TRACKING"
                self.active_abstract_id = None
                self.active_grounding = None
                transition = "reinhibitory_erase"
                reason = (
                    f"latched activation p={latched_p:.3f} fell below "
                    f"maintain_threshold={self.maintain_threshold:.3f}"
                )

        # ------------------------------------------------------------------
        # 4. Update hDeltaK maintenance layer h_i(t) with Top-1 Fast Inhibition
        # ------------------------------------------------------------------
        h_scores: dict[str, float] = {}
        if self.gate == 1 and self.active_abstract_id is not None:
            active_id = self.active_abstract_id
            prev_h = self.h_state.get(active_id, 0.0)
            active_p = p_scores.get(active_id, 0.0)
            if transition in {"disinhibitory_write", "attractor_switch"} or prev_h <= 1e-6:
                # Disinhibition immediately closes the PFG-hDeltaK loop at full latch potential
                new_h = _clip01(self.w2 * active_p)
            else:
                # Subsequent steps evolve via slow recurrent integration; fast inhibition zeros j != i*
                new_h = _clip01((1.0 - self.alpha) * prev_h + self.alpha * self.w2 * active_p)
            for aid in all_ids:
                h_scores[aid] = new_h if aid == active_id else 0.0
        else:
            for aid in all_ids:
                h_scores[aid] = 0.0
        self.h_state = h_scores

        result = SplitAttractorStepResult(
            step=step_idx,
            mode=self.mode,
            state=self.state,
            gate=self.gate,
            p_scores=dict(p_scores),
            h_scores=dict(h_scores),
            u_scores=u_scores,
            refractory=dict(self.refractory),
            active_abstract_id=self.active_abstract_id,
            previous_abstract_id=prev_abstract_id,
            active_grounding=self.active_grounding,
            transition=transition,
            reason=reason,
            pfg_summary=summary_payload,
        )
        self.history.append(result)
        return result

    def metrics(self) -> dict[str, Any]:
        """Compute V24/V25 evaluation & gate-health metrics over the episode trajectory."""
        total = len(self.history)
        writes = sum(1 for item in self.history if item.transition == "disinhibitory_write")
        erases = sum(1 for item in self.history if item.transition == "reinhibitory_erase")
        unjustified_switches = sum(
            1 for item in self.history if item.transition == "attractor_switch"
        )
        tracking_steps = sum(1 for item in self.history if item.gate == 0)
        latched_steps = sum(1 for item in self.history if item.gate == 1)
        live_steps = sum(
            1 for item in self.history if item.pfg_summary.get("has_live_evidence")
        )
        live_latched_steps = sum(
            1
            for item in self.history
            if item.gate == 1 and item.pfg_summary.get("has_live_evidence")
        )
        diagnostic_evidence_steps = sum(
            1 for item in self.history if item.pfg_summary.get("has_diagnostic_evidence")
        )
        noise_top1_filtered_steps = sum(
            1 for item in self.history if item.pfg_summary.get("noise_top1_filtered")
        )
        gate_open_rate = round(latched_steps / total, 4) if total else 0.0
        live_gate_open_rate = (
            round(live_latched_steps / live_steps, 4) if live_steps else 0.0
        )
        retraction_rate = round(erases / writes, 4) if writes else 0.0
        noise_top1_filtered_rate = (
            round(noise_top1_filtered_steps / total, 4) if total else 0.0
        )
        if total >= 3 and writes == 0 and diagnostic_evidence_steps >= 1:
            gate_health_status = "always_closed_warning"
        elif live_steps >= 4 and live_gate_open_rate >= 0.95 and erases == 0 and diagnostic_evidence_steps == 0:
            gate_health_status = "always_open_warning"
        else:
            gate_health_status = "healthy"
        return {
            "mode": self.mode,
            "total_steps": total,
            "disinhibitory_writes": writes,
            "reinhibitory_erases": erases,
            "unjustified_switches": unjustified_switches,
            "retraction_latencies": list(self._retraction_latencies),
            "mean_retraction_latency": (
                sum(self._retraction_latencies) / len(self._retraction_latencies)
                if self._retraction_latencies
                else 0.0
            ),
            "tracking_steps": tracking_steps,
            "latched_steps": latched_steps,
            "live_steps": live_steps,
            "diagnostic_evidence_steps": diagnostic_evidence_steps,
            "gate_open_rate": gate_open_rate,
            "live_gate_open_rate": live_gate_open_rate,
            "retraction_rate": retraction_rate,
            "noise_top1_filtered_steps": noise_top1_filtered_steps,
            "noise_top1_filtered_rate": noise_top1_filtered_rate,
            "stagnation_threshold": self.stagnation_threshold,
            "gate_health_status": gate_health_status,
        }

    def export_state(self) -> dict[str, Any]:
        """Serialize complete recurrent WM state for stateless multi-turn subprocess stepping."""
        return {
            "schema_version": 1,
            "mode": self.mode,
            "w1": self.w1,
            "w2": self.w2,
            "alpha": self.alpha,
            "open_threshold": self.open_threshold,
            "maintain_threshold": self.maintain_threshold,
            "refractory_penalty": self.refractory_penalty,
            "refractory_decay": self.refractory_decay,
            "stagnation_threshold": self.stagnation_threshold,
            "filter_matched_first": self.filter_matched_first,
            "require_diagnostic_evidence": self.require_diagnostic_evidence,
            "step_count": self.step_count,
            "gate": self.gate,
            "state": self.state,
            "p_state": dict(self.p_state),
            "h_state": dict(self.h_state),
            "refractory": dict(self.refractory),
            "active_abstract_id": self.active_abstract_id,
            "active_grounding": (
                self.active_grounding.json() if self.active_grounding is not None else None
            ),
            "counterevidence_onset_step": self._counterevidence_onset_step,
            "retraction_latencies": list(self._retraction_latencies),
            "last_error_signature": self._last_error_signature,
            "history": [
                {
                    "step": item.step,
                    "mode": item.mode,
                    "state": item.state,
                    "gate": item.gate,
                    "p_scores": dict(item.p_scores),
                    "h_scores": dict(item.h_scores),
                    "u_scores": dict(item.u_scores),
                    "refractory": dict(item.refractory),
                    "active_abstract_id": item.active_abstract_id,
                    "previous_abstract_id": item.previous_abstract_id,
                    "transition": item.transition,
                    "reason": item.reason,
                    "pfg_summary": dict(item.pfg_summary),
                }
                for item in self.history
            ],
        }

    def load_state(self, payload: dict[str, Any] | None) -> None:
        """Restore recurrent WM state previously produced by export_state()."""
        if not payload:
            return
        self.step_count = int(payload.get("step_count", 0))
        self.gate = int(payload.get("gate", 0))
        self.state = str(payload.get("state", "TRACKING"))
        self.p_state = {str(k): float(v) for k, v in (payload.get("p_state") or {}).items()}
        self.h_state = {str(k): float(v) for k, v in (payload.get("h_state") or {}).items()}
        self.refractory = {
            str(k): float(v) for k, v in (payload.get("refractory") or {}).items()
        }
        self.active_abstract_id = payload.get("active_abstract_id")
        raw_g = payload.get("active_grounding")
        if isinstance(raw_g, dict) and raw_g.get("grounding_id"):
            self.active_grounding = GroundingRecord(
                grounding_id=str(raw_g["grounding_id"]),
                abstract_id=str(raw_g["abstract_id"]),
                task=str(raw_g.get("task", "")),
                repository=str(raw_g.get("repository", "")),
                capability=str(raw_g.get("capability", "")),
                context_digest=str(raw_g.get("context_digest", "")),
                activation_evidence=tuple(raw_g.get("activation_evidence") or ()),
                bindings={str(k): str(v) for k, v in (raw_g.get("bindings") or {}).items()},
                instantiated_action=tuple(raw_g.get("instantiated_action") or ()),
                status=str(raw_g.get("status", "pending")),
                reward=raw_g.get("reward"),
                source=str(raw_g.get("source", "runtime")),
                source_atom_ids=tuple(raw_g.get("source_atom_ids") or ()),
                scope_guard=tuple(raw_g.get("scope_guard") or ()),
                verification_plan=tuple(raw_g.get("verification_plan") or ()),
                materialization_protocol=tuple(raw_g.get("materialization_protocol") or ()),
                outcome_evidence=tuple(raw_g.get("outcome_evidence") or ()),
            )
        else:
            self.active_grounding = None
        onset = payload.get("counterevidence_onset_step")
        self._counterevidence_onset_step = int(onset) if onset is not None else None
        self._retraction_latencies = [
            int(x) for x in (payload.get("retraction_latencies") or ())
        ]
        self._last_error_signature = str(payload.get("last_error_signature") or "")
        self.history = [
            SplitAttractorStepResult(
                step=int(row["step"]),
                mode=row.get("mode", self.mode),
                state=str(row.get("state", "TRACKING")),
                gate=int(row.get("gate", 0)),
                p_scores={str(k): float(v) for k, v in (row.get("p_scores") or {}).items()},
                h_scores={str(k): float(v) for k, v in (row.get("h_scores") or {}).items()},
                u_scores={str(k): float(v) for k, v in (row.get("u_scores") or {}).items()},
                refractory={
                    str(k): float(v) for k, v in (row.get("refractory") or {}).items()
                },
                active_abstract_id=row.get("active_abstract_id"),
                previous_abstract_id=row.get("previous_abstract_id"),
                active_grounding=None,
                transition=str(row.get("transition", "stay_tracking")),
                reason=str(row.get("reason", "")),
                pfg_summary=dict(row.get("pfg_summary") or {}),
            )
            for row in (payload.get("history") or ())
        ]


class DiagnosticStateBuffer:
    """Retains the latest unresolved failure anchor alongside recent step observations.

    Prevents routine inspection commands (e.g., two consecutive file reads) from
    evicting the active diagnostic failure trace out of a fixed 2-step sliding window.
    """

    def __init__(
        self,
        *,
        max_recent: int = 2,
        max_chars: int = 16000,
        anchor_ttl: int = 2,
    ) -> None:
        self.max_recent = max(1, int(max_recent))
        self.max_chars = max(1000, int(max_chars))
        self.anchor_ttl = max(0, int(anchor_ttl))
        self.recent_observations: list[str] = []
        self.active_failure_anchor: str = ""
        self.active_error_signature: str = ""
        self._steps_since_anchor: int = 0

    def clear_anchor(self, *, clear_recent: bool = False) -> None:
        """Clear consumed failure anchor (e.g., right after reinhibitory_erase)."""
        self.active_failure_anchor = ""
        self.active_error_signature = ""
        self._steps_since_anchor = 0
        if clear_recent:
            self.recent_observations.clear()

    def record(
        self,
        observation: str,
        *,
        is_diagnostic_failure: bool = False,
        resolved: bool = False,
    ) -> None:
        clipped = observation[-10000:]
        self.recent_observations.append(clipped)
        if len(self.recent_observations) > self.max_recent:
            self.recent_observations = self.recent_observations[-self.max_recent :]
        if resolved:
            self.clear_anchor()
        elif is_diagnostic_failure:
            self.active_failure_anchor = clipped[-6000:]
            self.active_error_signature = extract_error_signature(clipped)
            self._steps_since_anchor = 0
        elif self.active_failure_anchor:
            self._steps_since_anchor += 1
            if self._steps_since_anchor > self.anchor_ttl:
                self.clear_anchor()

    def render_window(self) -> str:
        parts: list[str] = []
        if self.active_failure_anchor and self.active_failure_anchor not in "\n".join(
            self.recent_observations
        ):
            parts.append(
                "METACORSI_UNRESOLVED_FAILURE_ANCHOR\n" + self.active_failure_anchor
            )
        parts.extend(self.recent_observations)
        return "\n".join(parts)[-self.max_chars :]

    def export_state(self) -> dict[str, Any]:
        return {
            "max_recent": self.max_recent,
            "max_chars": self.max_chars,
            "anchor_ttl": self.anchor_ttl,
            "steps_since_anchor": self._steps_since_anchor,
            "recent_observations": list(self.recent_observations),
            "active_failure_anchor": self.active_failure_anchor,
            "active_error_signature": self.active_error_signature,
        }

    def load_state(self, payload: dict[str, Any] | None) -> None:
        if not payload:
            return
        self.recent_observations = [
            str(x) for x in (payload.get("recent_observations") or ())
        ][-self.max_recent :]
        self.active_failure_anchor = str(payload.get("active_failure_anchor") or "")
        self.active_error_signature = str(payload.get("active_error_signature") or "")
        self._steps_since_anchor = int(payload.get("steps_since_anchor", 0))
