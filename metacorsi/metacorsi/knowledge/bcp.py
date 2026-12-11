"""MetaCoRSI V27BCP: Balance-Controlled Memory Plasticity (BCMP).

Implements the learning-control layer on top of V26 Split-Attractor cognitive control:
- P0: Unit-level local credit assignment (schema + P/M/R/F/S atoms) with RCA stage alignment
- P0: Excitatory-inhibitory balance error encoding & homeostatic deadzone plasticity (BCMP)
- P1: Offline counterfactual replay & learnable feedback pathways (channel + routing weights)
- P2: Memory cluster overlap graph & negative-transfer interference shielding

All plasticity states live in a versioned sidecar (`bcp_state.json`) carried inside
IndexedLTM manifests so immutable backbone KnowledgeAtoms are strictly preserved.
"""

from __future__ import annotations

import math
from dataclasses import asdict, dataclass, field
from typing import Any, Iterable, Literal

BCPAction = Literal["HOLD", "POTENTIATE", "DEPRESS", "REVISE_BOUNDARY", "QUARANTINED"]
UnitType = Literal["abstract", "atom"]

# Canonical 6-dimensional local evidence channels
FEEDBACK_CHANNELS: tuple[str, ...] = (
    "post_latch_progress",
    "reinhibitory_erase",
    "rca_stage_alignment",
    "verifier_f2p_gain",
    "verifier_p2p_preservation",
    "episode_outcome",
)

# Signed bounds preserve physical direction while allowing pathway magnitudes to evolve
_CHANNEL_BOUNDS: dict[str, tuple[float, float]] = {
    "post_latch_progress": (0.10, 1.20),
    "reinhibitory_erase": (-1.40, -0.20),
    "rca_stage_alignment": (-1.20, -0.05),
    "verifier_f2p_gain": (0.05, 1.00),
    "verifier_p2p_preservation": (0.05, 1.00),
    "episode_outcome": (0.05, 1.00),
}

DEFAULT_CHANNEL_WEIGHTS: dict[str, float] = {
    "post_latch_progress": 0.48,
    "reinhibitory_erase": -0.78,
    "rca_stage_alignment": -0.46,
    "verifier_f2p_gain": 0.32,
    "verifier_p2p_preservation": 0.24,
    "episode_outcome": 0.28,
}

# Prior responsibility routing matrix: root_kind -> {unit_kind: responsibility in [0.05, 1.0]}
DEFAULT_ROOT_KIND_ROUTING: dict[str, dict[str, float]] = {
    "patch_materialization_failure": {
        "P": 0.08,
        "M": 0.15,
        "R": 0.20,
        "F": 0.88,
        "S": 0.58,
        "SCHEMA": 0.65,
    },
    "preservation_regression": {
        "P": 0.08,
        "M": 0.20,
        "R": 0.25,
        "F": 0.68,
        "S": 0.90,
        "SCHEMA": 0.72,
    },
    "contract_boundary_gap": {
        "P": 0.55,
        "M": 0.25,
        "R": 0.82,
        "F": 0.52,
        "S": 0.25,
        "SCHEMA": 0.78,
    },
    "contract_integration_failure": {
        "P": 0.42,
        "M": 0.25,
        "R": 0.75,
        "F": 0.72,
        "S": 0.35,
        "SCHEMA": 0.76,
    },
    "mixed_contract_and_preservation_failure": {
        "P": 0.25,
        "M": 0.25,
        "R": 0.65,
        "F": 0.74,
        "S": 0.78,
        "SCHEMA": 0.80,
    },
    "execution_protocol_failure": {
        "P": 0.12,
        "M": 0.12,
        "R": 0.18,
        "F": 0.72,
        "S": 0.55,
        "SCHEMA": 0.55,
    },
    "verified_success": {
        "P": 0.65,
        "M": 0.55,
        "R": 0.80,
        "F": 0.85,
        "S": 0.75,
        "SCHEMA": 0.85,
    },
}


def _clip(value: float, low: float, high: float) -> float:
    return max(low, min(high, float(value)))


def _round4(value: float) -> float:
    return round(float(value), 4)


@dataclass
class KnowledgePlasticityUnit:
    """Excitatory-inhibitory plasticity state for one schema or knowledge atom."""

    unit_id: str
    unit_type: UnitType = "abstract"
    kind: str = "SCHEMA"
    capability: str = "repository-contract"
    causal_locus: str = "unspecified"
    is_backbone: bool = False
    excitatory: float = 1.0
    inhibitory: float = 0.2
    ref_excitatory: float = 1.0
    ref_inhibitory: float = 0.2
    ref_weight: float = 1.0
    damping_tau: float = 2.0
    inhibition_gain: float = 1.15
    balance_error: float = 0.0
    plasticity_weight: float = 1.0
    last_action: BCPAction = "HOLD"
    suppressed_triggers: tuple[str, ...] = ()
    shield_events: int = 0
    update_count: int = 0
    positive_episodes: int = 0
    negative_episodes: int = 0
    retraction_count: int = 0
    last_credit_breakdown: dict[str, float] = field(default_factory=dict)

    @property
    def reference_balance(self) -> float:
        denom = self.ref_excitatory + self.inhibition_gain * self.ref_inhibitory + self.damping_tau
        if denom <= 1e-9:
            return 0.0
        return (self.ref_excitatory - self.inhibition_gain * self.ref_inhibitory) / denom

    def compute_balance_error(self) -> float:
        denom = self.excitatory + self.inhibition_gain * self.inhibitory + self.damping_tau
        if denom <= 1e-9:
            return 0.0
        current = (self.excitatory - self.inhibition_gain * self.inhibitory) / denom
        return _clip(current - self.reference_balance, -1.0, 1.0)

    def to_dict(self) -> dict[str, Any]:
        payload = asdict(self)
        payload["suppressed_triggers"] = list(self.suppressed_triggers)
        for key in (
            "excitatory",
            "inhibitory",
            "ref_excitatory",
            "ref_inhibitory",
            "ref_weight",
            "damping_tau",
            "inhibition_gain",
            "balance_error",
            "plasticity_weight",
        ):
            payload[key] = _round4(payload[key])
        payload["last_credit_breakdown"] = {
            k: _round4(v) for k, v in sorted(self.last_credit_breakdown.items())
        }
        return payload

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "KnowledgePlasticityUnit":
        return cls(
            unit_id=str(raw["unit_id"]),
            unit_type="atom" if raw.get("unit_type") == "atom" else "abstract",
            kind=str(raw.get("kind") or "SCHEMA"),
            capability=str(raw.get("capability") or "repository-contract"),
            causal_locus=str(raw.get("causal_locus") or "unspecified"),
            is_backbone=bool(raw.get("is_backbone", False)),
            excitatory=float(raw.get("excitatory", 1.0)),
            inhibitory=float(raw.get("inhibitory", 0.2)),
            ref_excitatory=float(raw.get("ref_excitatory", 1.0)),
            ref_inhibitory=float(raw.get("ref_inhibitory", 0.2)),
            ref_weight=float(raw.get("ref_weight", 1.0)),
            damping_tau=float(raw.get("damping_tau", 2.0)),
            inhibition_gain=float(raw.get("inhibition_gain", 1.15)),
            balance_error=float(raw.get("balance_error", 0.0)),
            plasticity_weight=float(raw.get("plasticity_weight", 1.0)),
            last_action=raw.get("last_action", "HOLD"),
            suppressed_triggers=tuple(str(t) for t in (raw.get("suppressed_triggers") or ())),
            shield_events=int(raw.get("shield_events", 0)),
            update_count=int(raw.get("update_count", 0)),
            positive_episodes=int(raw.get("positive_episodes", 0)),
            negative_episodes=int(raw.get("negative_episodes", 0)),
            retraction_count=int(raw.get("retraction_count", 0)),
            last_credit_breakdown={
                str(k): float(v) for k, v in (raw.get("last_credit_breakdown") or {}).items()
            },
        )


@dataclass
class FeedbackPathwayModel:
    """Learnable error-attribution feedback pathway (P1).

    Parameterizes both:
    1) channel_weights: how 6 local evidence channels map to excitatory/inhibitory drive
    2) root_kind_routing: how RCA failure categories route responsibility to P/M/R/F/S/SCHEMA
    """

    channel_weights: dict[str, float] = field(
        default_factory=lambda: dict(DEFAULT_CHANNEL_WEIGHTS)
    )
    root_kind_routing: dict[str, dict[str, float]] = field(
        default_factory=lambda: {k: dict(v) for k, v in DEFAULT_ROOT_KIND_ROUTING.items()}
    )
    learning_rate: float = 0.14
    prior_l2: float = 0.06
    replay_updates: int = 0
    history: list[dict[str, Any]] = field(default_factory=list)

    def responsibility(self, root_kind: str, unit_kind: str) -> float:
        table = self.root_kind_routing.get(root_kind) or self.root_kind_routing.get(
            "contract_boundary_gap", {}
        )
        return _clip(float(table.get(unit_kind, 0.50)), 0.05, 1.0)

    def predict_signal(
        self,
        features: dict[str, float],
        *,
        root_kind: str,
        unit_kind: str,
    ) -> float:
        resp = self.responsibility(root_kind, unit_kind)
        raw = 0.0
        for ch in FEEDBACK_CHANNELS:
            val = float(features.get(ch, 0.0))
            w = float(self.channel_weights.get(ch, DEFAULT_CHANNEL_WEIGHTS[ch]))
            if ch == "rca_stage_alignment":
                raw += w * val * resp
            elif ch in {"reinhibitory_erase", "episode_outcome"} and val < 0:
                raw += w * abs(val) * (0.45 + 0.55 * resp) if ch == "reinhibitory_erase" else w * val * (0.40 + 0.60 * resp)
            elif ch == "reinhibitory_erase":
                raw += w * val * (0.50 + 0.50 * resp)
            else:
                raw += w * val * (0.45 + 0.55 * resp)
        return math.tanh(raw)

    def decompose_drive(
        self,
        features: dict[str, float],
        *,
        root_kind: str,
        unit_kind: str,
    ) -> tuple[float, float, dict[str, float]]:
        """Split local evidence features into excitatory (>=0) and inhibitory (>=0) drives."""
        resp = self.responsibility(root_kind, unit_kind)
        exc = 0.0
        inh = 0.0
        breakdown: dict[str, float] = {"responsibility": resp}
        for ch in FEEDBACK_CHANNELS:
            val = float(features.get(ch, 0.0))
            w = float(self.channel_weights.get(ch, DEFAULT_CHANNEL_WEIGHTS[ch]))
            if ch == "rca_stage_alignment":
                contrib = w * val * resp
            elif ch == "reinhibitory_erase":
                contrib = w * val * (0.50 + 0.50 * resp)
            else:
                contrib = w * val * (0.45 + 0.55 * resp)
            breakdown[ch] = contrib
            if contrib >= 0.0:
                exc += contrib
            else:
                inh += abs(contrib)
        breakdown["net_signal"] = math.tanh(exc - inh)
        return exc, inh, breakdown

    def update_from_counterfactuals(
        self,
        samples: list[dict[str, Any]],
        *,
        epochs: int = 3,
    ) -> dict[str, Any]:
        """Bounded projected gradient update aligning pathway predictions with counterfactual targets."""
        if not samples:
            return {
                "samples": 0,
                "mse_before": 0.0,
                "mse_after": 0.0,
                "updated": False,
            }

        def compute_mse() -> float:
            errs = []
            for s in samples:
                pred = self.predict_signal(
                    s["features"],
                    root_kind=s["root_kind"],
                    unit_kind=s["unit_kind"],
                )
                diff = pred - float(s["target_credit"])
                errs.append(diff * diff)
            return sum(errs) / max(1, len(errs))

        mse_before = compute_mse()
        lr = self.learning_rate
        reg = self.prior_l2

        for _ in range(max(1, epochs)):
            grad_ch = {ch: 0.0 for ch in FEEDBACK_CHANNELS}
            grad_route: dict[tuple[str, str], float] = {}
            n = float(len(samples))
            for s in samples:
                feats = s["features"]
                rk = str(s["root_kind"])
                uk = str(s["unit_kind"])
                target = float(s["target_credit"])
                resp = self.responsibility(rk, uk)
                pred = self.predict_signal(feats, root_kind=rk, unit_kind=uk)
                err = pred - target
                dtanh = max(0.05, 1.0 - pred * pred)
                common = (2.0 / n) * err * dtanh

                route_deriv = 0.0
                for ch in FEEDBACK_CHANNELS:
                    val = float(feats.get(ch, 0.0))
                    w = float(self.channel_weights.get(ch, DEFAULT_CHANNEL_WEIGHTS[ch]))
                    if ch == "rca_stage_alignment":
                        scale = resp
                        route_deriv += w * val
                    elif ch == "reinhibitory_erase":
                        scale = 0.50 + 0.50 * resp
                        route_deriv += 0.50 * w * val
                    else:
                        scale = 0.45 + 0.55 * resp
                        route_deriv += 0.55 * w * val
                    grad_ch[ch] += common * val * scale
                grad_route[(rk, uk)] = grad_route.get((rk, uk), 0.0) + common * route_deriv

            for ch in FEEDBACK_CHANNELS:
                prior = DEFAULT_CHANNEL_WEIGHTS[ch]
                cur = float(self.channel_weights.get(ch, prior))
                step = grad_ch[ch] + reg * (cur - prior)
                low, high = _CHANNEL_BOUNDS[ch]
                self.channel_weights[ch] = _clip(cur - lr * step, low, high)

            for (rk, uk), g in grad_route.items():
                table = self.root_kind_routing.setdefault(
                    rk, dict(DEFAULT_ROOT_KIND_ROUTING.get(rk, {"P": 0.35, "M": 0.25, "R": 0.60, "F": 0.65, "S": 0.55, "SCHEMA": 0.70}))
                )
                prior_r = DEFAULT_ROOT_KIND_ROUTING.get(rk, {}).get(uk, 0.50)
                cur_r = float(table.get(uk, prior_r))
                step_r = g + reg * (cur_r - prior_r)
                table[uk] = _clip(cur_r - lr * step_r, 0.05, 1.0)

        mse_after = compute_mse()
        self.replay_updates += 1
        summary = {
            "update_index": self.replay_updates,
            "samples": len(samples),
            "mse_before": _round4(mse_before),
            "mse_after": _round4(mse_after),
            "improvement": _round4(mse_before - mse_after),
            "channel_weights": {k: _round4(v) for k, v in sorted(self.channel_weights.items())},
        }
        self.history.append(summary)
        self.history = self.history[-16:]
        return {**summary, "updated": True}

    def to_dict(self) -> dict[str, Any]:
        return {
            "channel_weights": {k: _round4(v) for k, v in sorted(self.channel_weights.items())},
            "root_kind_routing": {
                rk: {uk: _round4(val) for uk, val in sorted(mapping.items())}
                for rk, mapping in sorted(self.root_kind_routing.items())
            },
            "learning_rate": _round4(self.learning_rate),
            "prior_l2": _round4(self.prior_l2),
            "replay_updates": self.replay_updates,
            "history": list(self.history[-16:]),
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any] | None) -> "FeedbackPathwayModel":
        if not raw:
            return cls()
        ch = dict(DEFAULT_CHANNEL_WEIGHTS)
        for k, v in (raw.get("channel_weights") or {}).items():
            if k in _CHANNEL_BOUNDS:
                low, high = _CHANNEL_BOUNDS[k]
                ch[k] = _clip(float(v), low, high)
        routing = {k: dict(v) for k, v in DEFAULT_ROOT_KIND_ROUTING.items()}
        for rk, mapping in (raw.get("root_kind_routing") or {}).items():
            if isinstance(mapping, dict):
                target = routing.setdefault(str(rk), {})
                for uk, val in mapping.items():
                    target[str(uk)] = _clip(float(val), 0.05, 1.0)
        return cls(
            channel_weights=ch,
            root_kind_routing=routing,
            learning_rate=float(raw.get("learning_rate", 0.14)),
            prior_l2=float(raw.get("prior_l2", 0.06)),
            replay_updates=int(raw.get("replay_updates", 0)),
            history=list(raw.get("history") or [])[-16:],
        )


@dataclass(frozen=True)
class LocalCreditSignal:
    """Unit-level credit decomposition for one knowledge unit in one episode."""

    unit_id: str
    unit_type: UnitType
    kind: str
    task: str
    root_kind: str
    capability: str
    causal_locus: str
    activated: bool
    retracted: bool
    corroborated: bool
    excitatory_delta: float
    inhibitory_delta: float
    features: dict[str, float]
    breakdown: dict[str, float]
    reason: str
    parent_abstract_id: str = ""


class ClusterInterferenceGraph:
    """Memory cluster overlap & negative-transfer interference controller (P2)."""

    def __init__(self, overlap_threshold: float = 0.25) -> None:
        self.overlap_threshold = float(overlap_threshold)
        self.neighbors: dict[str, list[dict[str, Any]]] = {}

    @classmethod
    def build(
        cls,
        abstractions: dict[str, Any],
        *,
        records: dict[str, Any] | None = None,
        overlap_threshold: float = 0.25,
    ) -> "ClusterInterferenceGraph":
        graph = cls(overlap_threshold=overlap_threshold)
        ids = sorted(abstractions)
        tag_sets: dict[str, set[str]] = {}
        for aid in ids:
            ab = abstractions[aid]
            tags = set(getattr(ab, "trigger_tags", ()) or ())
            if records:
                for atom_id in getattr(ab, "supporting_atom_ids", ()) or ():
                    rec = records.get(atom_id)
                    if rec is not None and rec.outcome == "pass":
                        tags.update(t for t in (rec.atom.tags or ()) if len(t) >= 4)
            tag_sets[aid] = tags
        for i, aid in enumerate(ids):
            a = abstractions[aid]
            tags_a = tag_sets[aid]
            for bid in ids[i + 1 :]:
                b = abstractions[bid]
                tags_b = tag_sets[bid]
                union = tags_a | tags_b
                shared = sorted(tags_a & tags_b)
                jacc = (len(shared) / len(union)) if union else 0.0
                same_cap = 1.0 if a.capability == b.capability else 0.0
                same_locus = (
                    1.0
                    if (a.causal_locus != "unspecified" and a.causal_locus == b.causal_locus)
                    else 0.0
                )
                overlap = 0.55 * jacc + 0.25 * same_cap + 0.20 * same_locus
                if overlap >= graph.overlap_threshold:
                    edge_ab = {
                        "neighbor_id": bid,
                        "overlap": _round4(overlap),
                        "shared_tags": shared[:8],
                        "same_capability": bool(same_cap),
                        "same_locus": bool(same_locus),
                    }
                    edge_ba = {
                        "neighbor_id": aid,
                        "overlap": _round4(overlap),
                        "shared_tags": shared[:8],
                        "same_capability": bool(same_cap),
                        "same_locus": bool(same_locus),
                    }
                    graph.neighbors.setdefault(aid, []).append(edge_ab)
                    graph.neighbors.setdefault(bid, []).append(edge_ba)
        for aid in graph.neighbors:
            graph.neighbors[aid].sort(key=lambda item: (-item["overlap"], item["neighbor_id"]))
        return graph

    def high_overlap_neighbors(self, abstract_id: str) -> list[dict[str, Any]]:
        return list(self.neighbors.get(abstract_id, ()))

    def summary(self) -> dict[str, Any]:
        pair_count = sum(len(v) for v in self.neighbors.values()) // 2
        max_overlap = max(
            (edge["overlap"] for edges in self.neighbors.values() for edge in edges),
            default=0.0,
        )
        return {
            "overlap_threshold": _round4(self.overlap_threshold),
            "clustered_schemas": len(self.neighbors),
            "high_overlap_pairs": pair_count,
            "max_overlap": _round4(max_overlap),
        }


@dataclass
class BCPState:
    """Versioned sidecar state for MetaCoRSI V27BCP."""

    schema_version: int = 1
    policy: str = "v27_bcp_full"
    units: dict[str, KnowledgePlasticityUnit] = field(default_factory=dict)
    feedback_pathway: FeedbackPathwayModel = field(default_factory=FeedbackPathwayModel)
    interference: dict[str, Any] = field(default_factory=dict)
    replay_buffer: list[dict[str, Any]] = field(default_factory=list)
    metrics: dict[str, Any] = field(
        default_factory=lambda: {
            "hold_count": 0,
            "potentiate_count": 0,
            "depress_count": 0,
            "revise_boundary_count": 0,
            "quarantined_count": 0,
            "shield_blocks": 0,
            "replay_cycles": 0,
            "attribution_mse_before": 0.0,
            "attribution_mse_after": 0.0,
        }
    )

    def ensure_unit(
        self,
        unit_id: str,
        *,
        unit_type: UnitType = "abstract",
        kind: str = "SCHEMA",
        capability: str = "repository-contract",
        causal_locus: str = "unspecified",
        is_backbone: bool = False,
        initial_pos: int = 0,
        initial_neg: int = 0,
    ) -> KnowledgePlasticityUnit:
        existing = self.units.get(unit_id)
        if existing is not None:
            if is_backbone and not existing.is_backbone:
                existing.is_backbone = True
                existing.damping_tau = max(existing.damping_tau, 4.0)
            return existing
        tau = 4.0 if is_backbone else (2.2 if initial_pos >= 2 else 1.4)
        ref_e = 1.0 + 0.45 * float(initial_pos)
        ref_i = 0.2 + 0.35 * float(initial_neg)
        unit = KnowledgePlasticityUnit(
            unit_id=unit_id,
            unit_type=unit_type,
            kind=kind,
            capability=capability,
            causal_locus=causal_locus,
            is_backbone=is_backbone,
            excitatory=ref_e,
            inhibitory=ref_i,
            ref_excitatory=ref_e,
            ref_inhibitory=ref_i,
            ref_weight=1.0,
            damping_tau=tau,
            inhibition_gain=1.15,
            balance_error=0.0,
            plasticity_weight=1.0,
            last_action="HOLD",
        )
        self.units[unit_id] = unit
        return unit

    def unit_weight(self, unit_id: str, default: float = 1.0) -> float:
        unit = self.units.get(unit_id)
        return unit.plasticity_weight if unit is not None else default

    def suppressed_triggers_for(self, abstract_id: str) -> tuple[str, ...]:
        unit = self.units.get(abstract_id)
        return unit.suppressed_triggers if unit is not None else ()

    def is_quarantined(self, abstract_id: str) -> bool:
        unit = self.units.get(abstract_id)
        return bool(unit is not None and unit.last_action == "QUARANTINED")

    def summary(self) -> dict[str, Any]:
        actions: dict[str, int] = {}
        weights = []
        for unit in self.units.values():
            actions[unit.last_action] = actions.get(unit.last_action, 0) + 1
            weights.append(unit.plasticity_weight)
        mean_w = (sum(weights) / len(weights)) if weights else 1.0
        return {
            "policy": self.policy,
            "tracked_units": len(self.units),
            "mean_plasticity_weight": _round4(mean_w),
            "action_histogram": dict(sorted(actions.items())),
            "replay_buffer_size": len(self.replay_buffer),
            "feedback_replay_updates": self.feedback_pathway.replay_updates,
            "interference": dict(self.interference),
            "metrics": dict(self.metrics),
        }

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "policy": self.policy,
            "units": {k: self.units[k].to_dict() for k in sorted(self.units)},
            "feedback_pathway": self.feedback_pathway.to_dict(),
            "interference": dict(self.interference),
            "replay_buffer": list(self.replay_buffer[-64:]),
            "metrics": dict(self.metrics),
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any] | None) -> "BCPState":
        if not raw:
            return cls()
        units = {
            str(k): KnowledgePlasticityUnit.from_dict(v)
            for k, v in (raw.get("units") or {}).items()
            if isinstance(v, dict)
        }
        metrics = {
            "hold_count": 0,
            "potentiate_count": 0,
            "depress_count": 0,
            "revise_boundary_count": 0,
            "quarantined_count": 0,
            "shield_blocks": 0,
            "replay_cycles": 0,
            "attribution_mse_before": 0.0,
            "attribution_mse_after": 0.0,
        }
        metrics.update(raw.get("metrics") or {})
        return cls(
            schema_version=int(raw.get("schema_version", 1)),
            policy=str(raw.get("policy") or "v27_bcp_full"),
            units=units,
            feedback_pathway=FeedbackPathwayModel.from_dict(raw.get("feedback_pathway")),
            interference=dict(raw.get("interference") or {}),
            replay_buffer=list(raw.get("replay_buffer") or [])[-64:],
            metrics=metrics,
        )


def _extract_step_lifecycle(
    grounding_history: Iterable[dict[str, Any]],
    groundings: Iterable[dict[str, Any]],
) -> tuple[set[str], set[str], set[str], dict[str, dict[str, Any]], list[dict[str, Any]]]:
    """Parse Split-Attractor dynamic history into activated, retracted, and corroborated schemas."""
    history = [
        row
        for row in grounding_history
        if isinstance(row, dict) and ("transition" in row or "gate" in row)
    ]
    activated: set[str] = set()
    retracted: set[str] = set()
    corroborated: set[str] = set()
    by_abstract: dict[str, dict[str, Any]] = {}
    latch_steps: dict[str, list[int]] = {}
    compact_steps: list[dict[str, Any]] = []

    for idx, row in enumerate(history):
        transition = str(row.get("transition") or "")
        gate = int(row.get("gate") or 0)
        active_id = row.get("active_abstract_id")
        prev_id = row.get("previous_abstract_id")
        pfg = row.get("pfg") or {}

        if transition == "reinhibitory_erase" and prev_id:
            retracted.add(str(prev_id))
        if gate == 1 and active_id:
            aid = str(active_id)
            activated.add(aid)
            latch_steps.setdefault(aid, []).append(idx)
            for g in row.get("grounding") or ():
                if isinstance(g, dict) and g.get("abstract_id"):
                    by_abstract[str(g["abstract_id"])] = g

        u_scores = {
            str(k): float(v)
            for k, v in (pfg.get("u_scores") or {}).items()
            if isinstance(v, (int, float))
        }
        compact_steps.append(
            {
                "step": int(row.get("step") or (idx + 1)),
                "gate": gate,
                "transition": transition,
                "active_abstract_id": str(active_id) if active_id else None,
                "previous_abstract_id": str(prev_id) if prev_id else None,
                "u_scores": u_scores,
                "has_diagnostic_evidence": bool(pfg.get("has_diagnostic_evidence", False)),
                "error_signature_changed": bool(pfg.get("error_signature_changed", False)),
                "confirmed_failure": bool(pfg.get("confirmed_failure", False)),
            }
        )

    for g in groundings:
        if isinstance(g, dict) and g.get("abstract_id"):
            aid = str(g["abstract_id"])
            if not history:
                activated.add(aid)
            if aid in activated or aid in retracted:
                by_abstract.setdefault(aid, g)

    for aid, indices in latch_steps.items():
        if aid in retracted:
            continue
        first_idx = indices[0]
        for nxt in history[first_idx + 1 : first_idx + 4]:
            pfg = nxt.get("pfg") or {}
            sig_changed = bool(pfg.get("error_signature_changed"))
            diag_cleared = (
                pfg.get("has_diagnostic_evidence") is False
                and pfg.get("confirmed_failure") is False
            )
            if sig_changed or diag_cleared:
                corroborated.add(aid)
                break

    return activated, retracted, corroborated, by_abstract, compact_steps


def compute_local_credits(
    *,
    episode: Any,
    root_kind: str,
    abstractions: dict[str, Any],
    records: dict[str, Any],
    feedback_pathway: FeedbackPathwayModel,
    plain_mode: bool = False,
) -> tuple[list[LocalCreditSignal], dict[str, Any]]:
    """Compute knowledge-unit-level local credit signals for one verified episode.

    Unactivated schemas/atoms receive zero credit and are omitted so already effective
    unrelated knowledge is never perturbed.
    """
    activated, retracted, corroborated, by_abstract, compact_steps = _extract_step_lifecycle(
        getattr(episode, "grounding_history", ()),
        getattr(episode, "groundings", ()),
    )
    involved_ids = sorted(activated | retracted)
    f2p_total = max(1, int(getattr(episode, "f2p_total", 1) or 1))
    p2p_total = max(1, int(getattr(episode, "p2p_total", 1) or 1))
    f2p_ratio = _clip(float(getattr(episode, "f2p_passed", 0)) / f2p_total, 0.0, 1.0)
    p2p_ratio = _clip(float(getattr(episode, "p2p_passed", 0)) / p2p_total, 0.0, 1.0)
    reward = float(getattr(episode, "reward", 0.0))
    passed = reward >= 1.0

    signals: list[LocalCreditSignal] = []

    for aid in involved_ids:
        raw_g = by_abstract.get(aid, {})
        abstract = abstractions.get(aid)
        capability = (
            str(abstract.capability)
            if abstract is not None
            else str(raw_g.get("capability") or "repository-contract")
        )
        causal_locus = (
            str(abstract.causal_locus)
            if abstract is not None
            else "unspecified"
        )
        was_retracted = aid in retracted
        was_corroborated = aid in corroborated
        was_activated = aid in activated

        # Build schema-level 6D evidence feature vector
        features = _build_unit_features(
            passed=passed,
            was_retracted=was_retracted,
            was_corroborated=was_corroborated,
            f2p_ratio=f2p_ratio,
            p2p_ratio=p2p_ratio,
            root_kind=root_kind,
            unit_kind="SCHEMA",
        )
        exc, inh, breakdown, reason = _score_unit_drive(
            features=features,
            root_kind=root_kind,
            unit_kind="SCHEMA",
            was_retracted=was_retracted,
            was_corroborated=was_corroborated,
            passed=passed,
            feedback_pathway=feedback_pathway,
            plain_mode=plain_mode,
        )
        signals.append(
            LocalCreditSignal(
                unit_id=aid,
                unit_type="abstract",
                kind="SCHEMA",
                task=str(getattr(episode, "task", "")),
                root_kind=root_kind,
                capability=capability,
                causal_locus=causal_locus,
                activated=was_activated,
                retracted=was_retracted,
                corroborated=was_corroborated,
                excitatory_delta=exc,
                inhibitory_delta=inh,
                features=features,
                breakdown=breakdown,
                reason=reason,
                parent_abstract_id=aid,
            )
        )

        # Propagate unit-level local credit to individual P/M/R/F/S atoms referenced by the grounding
        source_atoms = list(raw_g.get("source_atom_ids") or ())
        if not source_atoms and abstract is not None:
            source_atoms = list(getattr(abstract, "supporting_atom_ids", ())[:5])

        for atom_id in source_atoms:
            rec = records.get(atom_id)
            if rec is None:
                continue
            atom_kind = str(rec.atom.kind)
            atom_features = _build_unit_features(
                passed=passed,
                was_retracted=was_retracted,
                was_corroborated=was_corroborated,
                f2p_ratio=f2p_ratio,
                p2p_ratio=p2p_ratio,
                root_kind=root_kind,
                unit_kind=atom_kind,
            )
            a_exc, a_inh, a_breakdown, a_reason = _score_unit_drive(
                features=atom_features,
                root_kind=root_kind,
                unit_kind=atom_kind,
                was_retracted=was_retracted,
                was_corroborated=was_corroborated,
                passed=passed,
                feedback_pathway=feedback_pathway,
                plain_mode=plain_mode,
            )
            signals.append(
                LocalCreditSignal(
                    unit_id=atom_id,
                    unit_type="atom",
                    kind=atom_kind,
                    task=str(getattr(episode, "task", "")),
                    root_kind=root_kind,
                    capability=str(rec.capability),
                    causal_locus=str(rec.causal_loci[0]) if rec.causal_loci else "unspecified",
                    activated=was_activated,
                    retracted=was_retracted,
                    corroborated=was_corroborated,
                    excitatory_delta=a_exc,
                    inhibitory_delta=a_inh,
                    features=atom_features,
                    breakdown=a_breakdown,
                    reason=a_reason,
                    parent_abstract_id=aid,
                )
            )

    replay_entry = {
        "task": str(getattr(episode, "task", "")),
        "benchmark": str(getattr(episode, "benchmark", "deepswe")),
        "reward": reward,
        "f2p_ratio": _round4(f2p_ratio),
        "p2p_ratio": _round4(p2p_ratio),
        "root_kind": root_kind,
        "activated_ids": sorted(activated),
        "retracted_ids": sorted(retracted),
        "corroborated_ids": sorted(corroborated),
        "steps": compact_steps[-24:],
        "unit_features": [
            {
                "unit_id": s.unit_id,
                "unit_type": s.unit_type,
                "kind": s.kind,
                "parent_abstract_id": s.parent_abstract_id,
                "retracted": s.retracted,
                "corroborated": s.corroborated,
                "features": {k: _round4(v) for k, v in s.features.items()},
            }
            for s in signals
        ],
    }
    return signals, replay_entry


def _build_unit_features(
    *,
    passed: bool,
    was_retracted: bool,
    was_corroborated: bool,
    f2p_ratio: float,
    p2p_ratio: float,
    root_kind: str,
    unit_kind: str,
) -> dict[str, float]:
    """Construct the 6D local evidence vector for one knowledge unit."""
    post_latch = 1.0 if (was_corroborated and not was_retracted) else (0.25 if (passed and not was_retracted) else 0.0)
    erase_flag = 1.0 if was_retracted else 0.0
    rca_align = 0.0 if passed else 1.0
    # In failing episodes, low-responsibility kinds (e.g. P during patch materialization failure)
    # still preserve partial credit if f2p/p2p progress happened.
    if not passed and was_corroborated and unit_kind in {"P", "R"} and root_kind in {
        "patch_materialization_failure",
        "preservation_regression",
        "execution_protocol_failure",
    }:
        rca_align = 0.15
    f2p_signal = (2.0 * f2p_ratio - 1.0) if not was_retracted else -0.35
    p2p_signal = (2.0 * p2p_ratio - 1.0) if p2p_ratio < 1.0 else (0.5 if passed else 0.15)
    outcome_signal = (1.0 if passed else -1.0) if not was_retracted else -0.8
    return {
        "post_latch_progress": post_latch,
        "reinhibitory_erase": erase_flag,
        "rca_stage_alignment": rca_align,
        "verifier_f2p_gain": f2p_signal,
        "verifier_p2p_preservation": p2p_signal,
        "episode_outcome": outcome_signal,
    }


def _score_unit_drive(
    *,
    features: dict[str, float],
    root_kind: str,
    unit_kind: str,
    was_retracted: bool,
    was_corroborated: bool,
    passed: bool,
    feedback_pathway: FeedbackPathwayModel,
    plain_mode: bool,
) -> tuple[float, float, dict[str, float], str]:
    if plain_mode:
        # Naive positive/negative counter baseline: broadcasts episode reward uniformly,
        # ignores RCA stage alignment, ignores mid-episode retraction anti-freeriding
        # except raw negative flag on fail, and applies no pathway routing.
        if passed:
            return 1.0, 0.0, {"plain_reward": 1.0}, "plain_positive_broadcast"
        return 0.0, 1.0, {"plain_reward": -1.0}, "plain_negative_broadcast"

    exc, inh, breakdown = feedback_pathway.decompose_drive(
        features, root_kind=root_kind, unit_kind=unit_kind
    )
    if was_retracted:
        # Mid-episode retraction must never free-ride into net positive excitation.
        exc *= 0.10
        reason = "retracted_inhibitory_drive"
    elif passed and was_corroborated:
        reason = "corroborated_excitatory_drive"
    elif passed:
        exc *= 0.65
        reason = "weak_pass_excitatory_drive"
    else:
        resp = feedback_pathway.responsibility(root_kind, unit_kind)
        if resp <= 0.25 and was_corroborated:
            # Protect effective upstream knowledge (e.g., correct P/R localization)
            # when failure belongs to a downstream stage (e.g., patch materialization).
            inh *= 0.20
            reason = "local_credit_protected_effective_unit"
        else:
            reason = f"rca_attributed_inhibitory_drive:{root_kind}"
    return exc, inh, breakdown, reason


def apply_bcmp_update(
    state: BCPState,
    signals: list[LocalCreditSignal],
    *,
    abstractions: dict[str, Any],
    records: dict[str, Any],
    backbone_atom_ids: set[str] | None = None,
    enable_interference_control: bool = True,
    plain_mode: bool = False,
) -> dict[str, Any]:
    """Update excitatory-inhibitory balances and plasticity weights for credited units."""
    backbone_ids = backbone_atom_ids or set()
    interference_graph = ClusterInterferenceGraph.build(abstractions, records=records)
    state.interference = interference_graph.summary()

    # Ensure every known abstraction has an initialized reference state
    for aid, abstract in abstractions.items():
        support_ids = set(getattr(abstract, "supporting_atom_ids", ()) or ())
        is_bb = bool(support_ids and support_ids.issubset(backbone_ids))
        state.ensure_unit(
            aid,
            unit_type="abstract",
            kind="SCHEMA",
            capability=str(abstract.capability),
            causal_locus=str(abstract.causal_locus),
            is_backbone=is_bb,
            initial_pos=len(getattr(abstract, "positive_tasks", ()) or ()),
            initial_neg=len(getattr(abstract, "negative_tasks", ()) or ()),
        )

    # Identify strongly depressed/retracted schemas in this batch for interference shielding
    strongly_negative_schemas: set[str] = {
        s.unit_id
        for s in signals
        if s.unit_type == "abstract" and (s.retracted or s.inhibitory_delta > s.excitatory_delta + 0.35)
    }

    action_counts: dict[str, int] = {}
    shield_blocks = 0
    revised_boundaries: list[dict[str, Any]] = []

    for sig in signals:
        is_bb = False
        if sig.unit_type == "atom":
            is_bb = sig.unit_id in backbone_ids
        elif sig.unit_id in abstractions:
            support_ids = set(getattr(abstractions[sig.unit_id], "supporting_atom_ids", ()) or ())
            is_bb = bool(support_ids and support_ids.issubset(backbone_ids))

        unit = state.ensure_unit(
            sig.unit_id,
            unit_type=sig.unit_type,
            kind=sig.kind,
            capability=sig.capability,
            causal_locus=sig.causal_locus,
            is_backbone=is_bb,
        )
        exc_delta = sig.excitatory_delta
        inh_delta = sig.inhibitory_delta

        # P2: Interference Shield — if a healthy unit overlaps heavily with a failing/retracted
        # neighbor in the same batch and was NOT itself retracted, damp collateral inhibition.
        if (
            enable_interference_control
            and not plain_mode
            and sig.unit_type == "abstract"
            and not sig.retracted
            and inh_delta > exc_delta
            and unit.plasticity_weight >= 0.95
            and unit.retraction_count == 0
        ):
            neighbors = interference_graph.high_overlap_neighbors(sig.unit_id)
            failing_neighbors = [
                n for n in neighbors if n["neighbor_id"] in strongly_negative_schemas
            ]
            if failing_neighbors:
                max_ov = failing_neighbors[0]["overlap"]
                shield_factor = _clip(1.0 - 0.70 * max_ov, 0.25, 0.85)
                inh_delta *= shield_factor
                unit.shield_events += 1
                shield_blocks += 1

        # Exponential decay toward reference state + local drive accumulation
        decay = 0.92 if not plain_mode else 1.0
        unit.excitatory = max(
            0.0, decay * unit.excitatory + (1.0 - decay) * unit.ref_excitatory + exc_delta
        )
        unit.inhibitory = max(
            0.0, decay * unit.inhibitory + (1.0 - decay) * unit.ref_inhibitory + inh_delta
        )
        unit.update_count += 1
        if exc_delta > inh_delta:
            unit.positive_episodes += 1
        elif inh_delta > exc_delta:
            unit.negative_episodes += 1
        if sig.retracted:
            unit.retraction_count += 1
            # Retractions raise local inhibition gain slightly for sharper future disinhibition
            if not plain_mode:
                unit.inhibition_gain = _clip(unit.inhibition_gain + 0.08, 1.0, 1.8)

        unit.last_credit_breakdown = dict(sig.breakdown)

        if plain_mode:
            # Naive baseline: no homeostatic deadzone, no backbone damping, unbounded linear steps
            raw_delta = exc_delta - inh_delta
            unit.balance_error = _clip(raw_delta * 0.5, -1.0, 1.0)
            unit.plasticity_weight = _clip(unit.plasticity_weight + 0.22 * raw_delta, 0.20, 1.50)
            if raw_delta > 0:
                action: BCPAction = "POTENTIATE"
            elif raw_delta < 0:
                action = "DEPRESS"
            else:
                action = "HOLD"
            unit.last_action = action
            action_counts[action] = action_counts.get(action, 0) + 1
            continue

        # BCMP balance error + homeostatic deadzone
        delta = unit.compute_balance_error()
        unit.balance_error = delta
        deadzone = 0.16 if unit.is_backbone else 0.10
        eta = 0.42 if unit.is_backbone else 0.58

        if abs(delta) <= deadzone:
            action = "HOLD"
            # Gentle homeostatic pull toward reference weight inside deadzone
            unit.plasticity_weight = _clip(
                unit.plasticity_weight + 0.04 * (unit.ref_weight - unit.plasticity_weight),
                0.25,
                1.45,
            )
        elif delta > deadzone:
            action = "POTENTIATE"
            excess = delta - deadzone
            unit.plasticity_weight = _clip(unit.plasticity_weight + eta * excess, 0.25, 1.45)
        else:
            excess = abs(delta) - deadzone
            unit.plasticity_weight = _clip(unit.plasticity_weight - eta * excess, 0.25, 1.45)
            if (
                not unit.is_backbone
                and (unit.retraction_count >= 2 or unit.plasticity_weight <= 0.34)
                and unit.positive_episodes == 0
            ):
                action = "QUARANTINED"
            else:
                action = "DEPRESS"

            # P2: Boundary revision on high-overlap failing schemas to prevent negative transfer
            if (
                enable_interference_control
                and sig.unit_type == "abstract"
                and action in {"DEPRESS", "QUARANTINED"}
            ):
                neighbors = interference_graph.high_overlap_neighbors(sig.unit_id)
                conflict_tags: list[str] = []
                for n in neighbors:
                    n_unit = state.units.get(n["neighbor_id"])
                    if n_unit is None or n_unit.plasticity_weight >= 0.90:
                        for tag in n.get("shared_tags") or ():
                            if tag not in conflict_tags:
                                conflict_tags.append(tag)
                if conflict_tags:
                    merged = tuple(dict.fromkeys((*unit.suppressed_triggers, *conflict_tags[:4])))[:8]
                    if merged != unit.suppressed_triggers:
                        unit.suppressed_triggers = merged
                        if action == "DEPRESS":
                            action = "REVISE_BOUNDARY"
                        revised_boundaries.append(
                            {
                                "abstract_id": sig.unit_id,
                                "suppressed_triggers": list(merged),
                            }
                        )

        unit.last_action = action
        action_counts[action] = action_counts.get(action, 0) + 1

    # Accumulate state metrics
    state.metrics["hold_count"] = int(state.metrics.get("hold_count", 0)) + action_counts.get("HOLD", 0)
    state.metrics["potentiate_count"] = int(state.metrics.get("potentiate_count", 0)) + action_counts.get("POTENTIATE", 0)
    state.metrics["depress_count"] = int(state.metrics.get("depress_count", 0)) + action_counts.get("DEPRESS", 0)
    state.metrics["revise_boundary_count"] = int(state.metrics.get("revise_boundary_count", 0)) + action_counts.get("REVISE_BOUNDARY", 0)
    state.metrics["quarantined_count"] = int(state.metrics.get("quarantined_count", 0)) + action_counts.get("QUARANTINED", 0)
    state.metrics["shield_blocks"] = int(state.metrics.get("shield_blocks", 0)) + shield_blocks

    return {
        "updated_units": len(signals),
        "action_counts": action_counts,
        "shield_blocks": shield_blocks,
        "revised_boundaries": revised_boundaries,
        "interference": dict(state.interference),
    }


def _simulate_trajectory_with_mute(
    steps: list[dict[str, Any]],
    *,
    muted_abstract_id: str | None = None,
) -> dict[str, Any]:
    """Run deterministic offline SplitAttractorWM replay, optionally muting one schema."""
    from .split_attractor import CandidateSignal, SplitAttractorWM

    wm = SplitAttractorWM(mode="lenient", filter_matched_first=True, require_diagnostic_evidence=True)
    latched_ids: list[str] = []
    retractions = 0
    for step in steps:
        u_scores = step.get("u_scores") or {}
        candidates: list[CandidateSignal] = []
        for aid, score in sorted(u_scores.items()):
            if muted_abstract_id is not None and aid == muted_abstract_id:
                continue
            s = _clip(float(score), 0.0, 1.0)
            candidates.append(
                CandidateSignal(
                    abstract_id=aid,
                    u_score=s,
                    capability_match=s,
                    causal_match=s,
                    trigger_match=s,
                    condition_matched=s >= 0.42,
                    grounding=None,  # type: ignore[arg-type]
                )
            )
        transition = str(step.get("transition") or "")
        explicit_ce = transition == "reinhibitory_erase" and (
            muted_abstract_id is None or step.get("previous_abstract_id") != muted_abstract_id
        )
        res = wm.step(
            tuple(candidates),
            has_live_evidence=True,
            has_diagnostic_evidence=bool(step.get("has_diagnostic_evidence", True)),
            explicit_counterevidence=explicit_ce,
            error_signature="sig-changed" if step.get("error_signature_changed") else "sig-base",
        )
        if res.gate == 1 and res.active_abstract_id:
            latched_ids.append(res.active_abstract_id)
        if res.transition == "reinhibitory_erase":
            retractions += 1
    return {
        "latched_ids": latched_ids,
        "retractions": retractions,
        "gate_open_steps": len(latched_ids),
    }


def run_counterfactual_replay_learning(
    state: BCPState,
    *,
    min_entries: int = 1,
    epochs: int = 3,
) -> dict[str, Any]:
    """Offline counterfactual replay to optimize the learnable feedback pathway (P1).

    For each historical episode in `state.replay_buffer`, performs leave-one-out
    muting over SplitAttractorWM to estimate the counterfactual causal impact of
    each activated unit, then updates `state.feedback_pathway` via bounded projected
    gradient descent.
    """
    entries = list(state.replay_buffer)
    if len(entries) < min_entries:
        return {
            "executed": False,
            "reason": "insufficient_replay_buffer",
            "buffer_size": len(entries),
        }

    samples: list[dict[str, Any]] = []
    counterfactual_deltas: dict[str, float] = {}

    for entry in entries:
        reward = float(entry.get("reward", 0.0))
        passed = reward >= 1.0
        f2p_ratio = float(entry.get("f2p_ratio", 1.0 if passed else 0.0))
        p2p_ratio = float(entry.get("p2p_ratio", 1.0))
        root_kind = str(entry.get("root_kind") or "contract_boundary_gap")
        steps = list(entry.get("steps") or ())
        retracted_set = set(entry.get("retracted_ids") or ())
        corroborated_set = set(entry.get("corroborated_ids") or ())

        factual = _simulate_trajectory_with_mute(steps) if steps else {
            "latched_ids": list(entry.get("activated_ids") or ()),
            "retractions": len(retracted_set),
            "gate_open_steps": len(entry.get("activated_ids") or ()),
        }

        # Cache per-abstract counterfactual outcome shift
        abstract_cf: dict[str, float] = {}
        for aid in sorted(set(entry.get("activated_ids") or ()) | retracted_set):
            if steps:
                cf = _simulate_trajectory_with_mute(steps, muted_abstract_id=aid)
            else:
                cf = {"latched_ids": [], "retractions": 0, "gate_open_steps": 0}
            retraction_avoided = max(0, factual["retractions"] - cf["retractions"])
            lost_latch = aid in factual["latched_ids"] and not cf["latched_ids"]
            alt_emerged = bool(cf["latched_ids"]) and aid not in cf["latched_ids"]

            if aid in retracted_set:
                # Muting a retracted schema removes a distraction/retraction cycle -> negative credit
                cf_credit = -0.88 if retraction_avoided > 0 else -0.75
            elif passed and aid in corroborated_set:
                # Essential corroborated schema in passing episode
                cf_credit = 0.85 if lost_latch else 0.72
            elif passed:
                # Weakly verified in passing episode: modest positive credit if no alternative
                cf_credit = 0.42 if lost_latch else 0.22
            else:
                # Failing episode: penalize schemas that stayed latched without avoiding failure;
                # stronger penalty if muting allowed an alternative schema to emerge.
                base_neg = -0.68 if alt_emerged else -0.52
                cf_credit = _clip(base_neg + 0.25 * f2p_ratio - 0.20 * (1.0 - p2p_ratio), -0.92, -0.10)
            abstract_cf[aid] = cf_credit
            counterfactual_deltas[aid] = _round4(
                0.5 * counterfactual_deltas.get(aid, cf_credit) + 0.5 * cf_credit
            )

        for uf in entry.get("unit_features") or ():
            uid = str(uf["unit_id"])
            uk = str(uf.get("kind") or "SCHEMA")
            parent_aid = str(uf.get("parent_abstract_id") or uid)
            base_cf = abstract_cf.get(parent_aid, 0.0)
            if uf.get("unit_type") == "atom":
                # Atom-level counterfactual target preserves upstream effective roles
                # when failure root_kind is clearly downstream.
                if not passed and not uf.get("retracted"):
                    downstream_only = root_kind in {
                        "patch_materialization_failure",
                        "preservation_regression",
                        "execution_protocol_failure",
                    }
                    if downstream_only and uk in {"P", "M"}:
                        target = 0.10 if uf.get("corroborated") else -0.05
                    elif downstream_only and uk == "R" and uf.get("corroborated"):
                        target = 0.05
                    else:
                        target = base_cf
                else:
                    target = base_cf
            else:
                target = base_cf

            samples.append(
                {
                    "unit_id": uid,
                    "root_kind": root_kind,
                    "unit_kind": uk,
                    "features": dict(uf.get("features") or {}),
                    "target_credit": _clip(target, -0.95, 0.95),
                }
            )

    update_report = state.feedback_pathway.update_from_counterfactuals(samples, epochs=epochs)
    state.metrics["replay_cycles"] = int(state.metrics.get("replay_cycles", 0)) + 1
    state.metrics["attribution_mse_before"] = update_report["mse_before"]
    state.metrics["attribution_mse_after"] = update_report["mse_after"]
    return {
        "executed": True,
        "buffer_size": len(entries),
        "counterfactual_deltas": counterfactual_deltas,
        **update_report,
    }
