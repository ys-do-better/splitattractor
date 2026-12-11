#!/usr/bin/env python3
"""Local 4-arm reproducible benchmark comparing V26, Plain-Score, V27-BCMP-P0, and V27-BCP-Full.

Evaluates whether BCP-inspired mechanisms deliver measurable, non-terminological gains over:
1. v26_baseline           (grounding_feedback + split_attractor_v25_lenient)
2. bcp_ablate_plain_score (naive uniform +/- scoring without deadzone/RCA routing/shield)
3. v27_bcp_plasticity     (P0: local credit + BCMP balance deadzone, fixed feedback pathway)
4. v27_bcp_full           (P0+P1+P2: + offline counterfactual replay + interference shielding)

Runs fully offline with zero external API keys.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

REPO_ROOT = Path(__file__).resolve().parents[2]
METACORSI_ROOT = REPO_ROOT / "metacorsi"
if str(METACORSI_ROOT) not in sys.path:
    sys.path.insert(0, str(METACORSI_ROOT))

from metacorsi.knowledge.bcp import (  # noqa: E402
    BCPState,
    FeedbackPathwayModel,
    apply_bcmp_update,
    compute_local_credits,
    run_counterfactual_replay_learning,
)
from metacorsi.knowledge.evolution import VerifiedEpisode, evolve_from_episodes  # noqa: E402
from metacorsi.knowledge.grounding import GroundedKnowledgeGraph  # noqa: E402
from metacorsi.knowledge.indexed_ltm import IndexedLTM  # noqa: E402
from metacorsi.knowledge.store import KnowledgeAtom, VersionedKnowledgeStore, k7_seed_atoms  # noqa: E402


def _build_seed_ltm(root: Path) -> tuple[Path, IndexedLTM, str, str, str]:
    store_path = root / "current.json"
    atoms = (
        *k7_seed_atoms(),
        # Healthy schema A: parsing-schema / normalization
        KnowledgeAtom(
            "deepswe.alpha-config-parse.pass.p.001",
            "P",
            "Observe config parser normalization tokens and canonical schema fields before editing.",
            "DeepSWE verifier:alpha-config-parse",
            1.0,
            ("alpha", "config", "parser", "normalize", "schema", "canonical", "tokens"),
        ),
        KnowledgeAtom(
            "deepswe.alpha-config-parse.pass.r.002",
            "R",
            "Root cause in config parser normalization: canonical token mapping drops nested key.",
            "DeepSWE verifier:alpha-config-parse",
            0.95,
            ("alpha", "config", "parser", "normalize", "schema", "canonical", "nested"),
        ),
        KnowledgeAtom(
            "deepswe.alpha-config-parse.pass.f.003",
            "F",
            "Fix config parser normalization in parser/normalize.py preserving legacy keys.",
            "DeepSWE verifier:alpha-config-parse",
            1.0,
            ("alpha", "config", "parser", "normalize", "schema", "canonical"),
        ),
        KnowledgeAtom(
            "deepswe.alpha-config-parse.pass.s.004",
            "S",
            "Preserve legacy config parser compatibility and verify both F2P and P2P checks.",
            "DeepSWE verifier:alpha-config-parse",
            1.0,
            ("alpha", "config", "parser", "normalize", "schema", "preserve"),
        ),
        # Overlapping misleading schema B: parsing-schema / boundary-decision
        KnowledgeAtom(
            "deepswe.beta-config-boundary.pass.p.101",
            "P",
            "Observe config parser boundary tokens and implicit fallback directives.",
            "DeepSWE verifier:beta-config-boundary",
            1.0,
            ("beta", "config", "parser", "boundary", "schema", "implicit", "fallback"),
        ),
        KnowledgeAtom(
            "deepswe.beta-config-boundary.pass.r.102",
            "R",
            "Root cause in config parser boundary precedence: implicit fallback overrides explicit.",
            "DeepSWE verifier:beta-config-boundary",
            0.95,
            ("beta", "config", "parser", "boundary", "schema", "precedence", "fallback"),
        ),
        KnowledgeAtom(
            "deepswe.beta-config-boundary.pass.f.103",
            "F",
            "Fix config parser boundary precedence in parser/boundary.py.",
            "DeepSWE verifier:beta-config-boundary",
            1.0,
            ("beta", "config", "parser", "boundary", "schema", "precedence"),
        ),
        KnowledgeAtom(
            "deepswe.beta-config-boundary.pass.s.104",
            "S",
            "Guard parser boundary precedence against explicit rule regression.",
            "DeepSWE verifier:beta-config-boundary",
            1.0,
            ("beta", "config", "parser", "boundary", "schema", "preserve"),
        ),
        # Unrelated healthy schema C: cache-state / state-propagation
        KnowledgeAtom(
            "deepswe.gamma-cache-memo.pass.r.201",
            "R",
            "Root cause in cache memo state propagation: stale provider result reused.",
            "DeepSWE verifier:gamma-cache-memo",
            0.95,
            ("gamma", "cache", "memo", "provider", "state", "propagate"),
        ),
        KnowledgeAtom(
            "deepswe.gamma-cache-memo.pass.f.202",
            "F",
            "Invalidate cache memo provider state on key version change.",
            "DeepSWE verifier:gamma-cache-memo",
            1.0,
            ("gamma", "cache", "memo", "provider", "state", "propagate"),
        ),
    )
    store = VersionedKnowledgeStore(atoms, version=10)
    store.save_active(store_path)
    indexed = IndexedLTM.build(
        atoms=store.active.atoms,
        version=store.active.version,
        parent=store.active.parent,
        graph=GroundedKnowledgeGraph(),
    )
    indexed.commit(root / "ltm")
    norm_id = next(aid for aid, a in indexed.abstractions.items() if a.causal_locus == "normalization")
    bound_id = next(aid for aid, a in indexed.abstractions.items() if a.causal_locus == "boundary-decision")
    cache_id = next(aid for aid, a in indexed.abstractions.items() if a.capability == "cache-state")
    return store_path, indexed, norm_id, bound_id, cache_id


def _stress_episodes(norm_id: str, bound_id: str) -> list[VerifiedEpisode]:
    norm_atoms = [
        "deepswe.alpha-config-parse.pass.p.001",
        "deepswe.alpha-config-parse.pass.r.002",
        "deepswe.alpha-config-parse.pass.f.003",
        "deepswe.alpha-config-parse.pass.s.004",
    ]
    bound_atoms = [
        "deepswe.beta-config-boundary.pass.p.101",
        "deepswe.beta-config-boundary.pass.r.102",
        "deepswe.beta-config-boundary.pass.f.103",
        "deepswe.beta-config-boundary.pass.s.104",
    ]
    return [
        # 1) Mixed-role failure: P localized correctly, patch failed to materialize
        VerifiedEpisode(
            task="stress-1-materialization",
            reward=0.0,
            f2p_passed=0,
            f2p_total=4,
            p2p_passed=10,
            p2p_total=10,
            final_analysis="Located normalization bug but omitted final patch.",
            patch="",
            source="bench:1",
            groundings=({"grounding_id": "g.s1.n", "abstract_id": norm_id, "capability": "parsing-schema", "source_atom_ids": norm_atoms},),
            grounding_history=(
                {
                    "step": 1,
                    "gate": 1,
                    "transition": "disinhibit_latch",
                    "active_abstract_id": norm_id,
                    "pfg": {"u_scores": {norm_id: 0.72}, "has_diagnostic_evidence": True},
                    "grounding": [{"grounding_id": "g.s1.n", "abstract_id": norm_id, "capability": "parsing-schema", "source_atom_ids": norm_atoms}],
                },
                {
                    "step": 2,
                    "gate": 1,
                    "transition": "recurrent_hold",
                    "active_abstract_id": norm_id,
                    "pfg": {"u_scores": {norm_id: 0.70}, "has_diagnostic_evidence": True, "error_signature_changed": True},
                },
            ),
        ),
        # 2) Anti-freeriding pass: bound_id misled & retracted; norm_id solved
        VerifiedEpisode(
            task="stress-2-antifreeride",
            reward=1.0,
            f2p_passed=4,
            f2p_total=4,
            p2p_passed=10,
            p2p_total=10,
            final_analysis="Retracted boundary hypothesis and applied normalization fix.",
            patch="+++ b/parser/normalize.py\n+def normalize_v2(): return 1\n",
            source="bench:2",
            groundings=({"grounding_id": "g.s2.n", "abstract_id": norm_id, "capability": "parsing-schema", "source_atom_ids": norm_atoms},),
            grounding_history=(
                {
                    "step": 1,
                    "gate": 1,
                    "transition": "disinhibit_latch",
                    "active_abstract_id": bound_id,
                    "pfg": {"u_scores": {bound_id: 0.76, norm_id: 0.64}, "has_diagnostic_evidence": True},
                    "grounding": [{"grounding_id": "g.s2.b", "abstract_id": bound_id, "capability": "parsing-schema", "source_atom_ids": bound_atoms}],
                },
                {
                    "step": 2,
                    "gate": 0,
                    "transition": "reinhibitory_erase",
                    "active_abstract_id": None,
                    "previous_abstract_id": bound_id,
                    "pfg": {"u_scores": {bound_id: 0.15, norm_id: 0.68}, "has_diagnostic_evidence": True},
                },
                {
                    "step": 3,
                    "gate": 1,
                    "transition": "disinhibit_latch",
                    "active_abstract_id": norm_id,
                    "pfg": {"u_scores": {norm_id: 0.74}, "has_diagnostic_evidence": True},
                    "grounding": [{"grounding_id": "g.s2.n", "abstract_id": norm_id, "capability": "parsing-schema", "source_atom_ids": norm_atoms}],
                },
                {
                    "step": 4,
                    "gate": 1,
                    "transition": "recurrent_hold",
                    "active_abstract_id": norm_id,
                    "pfg": {"u_scores": {norm_id: 0.74}, "has_diagnostic_evidence": False, "confirmed_failure": False},
                },
            ),
        ),
        # 3) High-overlap interference episode: bound_id retracted again, norm_id collateral regression
        VerifiedEpisode(
            task="stress-3-interference",
            reward=0.0,
            f2p_passed=2,
            f2p_total=4,
            p2p_passed=8,
            p2p_total=10,
            final_analysis="Boundary schema distracted early; partial regression remained.",
            patch="+++ b/parser/normalize.py\n+x = 2\n",
            source="bench:3",
            groundings=({"grounding_id": "g.s3.n", "abstract_id": norm_id, "capability": "parsing-schema", "source_atom_ids": norm_atoms},),
            grounding_history=(
                {
                    "step": 1,
                    "gate": 1,
                    "transition": "disinhibit_latch",
                    "active_abstract_id": bound_id,
                    "pfg": {"u_scores": {bound_id: 0.75, norm_id: 0.62}, "has_diagnostic_evidence": True},
                    "grounding": [{"grounding_id": "g.s3.b", "abstract_id": bound_id, "capability": "parsing-schema", "source_atom_ids": bound_atoms}],
                },
                {
                    "step": 2,
                    "gate": 0,
                    "transition": "reinhibitory_erase",
                    "active_abstract_id": None,
                    "previous_abstract_id": bound_id,
                    "pfg": {"u_scores": {bound_id: 0.14, norm_id: 0.64}, "has_diagnostic_evidence": True},
                },
                {
                    "step": 3,
                    "gate": 1,
                    "transition": "disinhibit_latch",
                    "active_abstract_id": norm_id,
                    "pfg": {"u_scores": {norm_id: 0.66}, "has_diagnostic_evidence": True},
                    "grounding": [{"grounding_id": "g.s3.n", "abstract_id": norm_id, "capability": "parsing-schema", "source_atom_ids": norm_atoms}],
                },
            ),
        ),
    ]


def evaluate_arm(name: str, evo_policy: str, ltm_policy: str) -> dict:
    with TemporaryDirectory(prefix=f"v27-bcp-{name}-") as tmp:
        root = Path(tmp)
        store_path, _, norm_id, bound_id, cache_id = _build_seed_ltm(root)
        episodes = _stress_episodes(norm_id, bound_id)
        receipt = evolve_from_episodes(store_path, episodes, policy=evo_policy)
        ltm = IndexedLTM.load(root / "ltm", expected_version=receipt["version"])

        # Probe 1: lexical-only noise must not open gate (false-gate safety)
        _, noise_sigs, noise_pfg = ltm.score_candidates(
            task_id="probe-noise",
            task_text="Discuss config parser schema normalization and boundary options.",
            repository_evidence="config parser normalize boundary schema tokens",
            policy=ltm_policy,
        )
        false_gate_open = any(s.condition_matched for s in noise_sigs) and not noise_pfg["has_diagnostic_evidence"]

        # Probe 2: confirmed normalization failure — healthy schema A should outrank misleading B
        _, diag_sigs, diag_pfg = ltm.score_candidates(
            task_id="probe-norm-failure",
            task_text="Fix canonical config parser normalization mismatch.",
            repository_evidence=(
                "METACORSI_CONFIRMED_FAILURE_EVIDENCE\n"
                "AssertionError: config parser normalize canonical schema token mismatch in parser/normalize.py"
            ),
            policy=ltm_policy,
        )
        norm_u = next((s.u_score for s in diag_sigs if s.abstract_id == norm_id), 0.0)
        bound_u = next((s.u_score for s in diag_sigs if s.abstract_id == bound_id), 0.0)
        bound_dormant = bound_id in diag_pfg.get("dormant_abstract_ids", ())

        bcp = ltm.bcp_state
        p_unit_w = bcp.unit_weight("deepswe.alpha-config-parse.pass.p.001", 1.0) if bcp else 1.0
        f_unit_w = bcp.unit_weight("deepswe.alpha-config-parse.pass.f.003", 1.0) if bcp else 1.0
        norm_w = bcp.unit_weight(norm_id, 1.0) if bcp else 1.0
        bound_w = bcp.unit_weight(bound_id, 1.0) if bcp else 1.0
        cache_w = bcp.unit_weight(cache_id, 1.0) if bcp else 1.0
        suppressed_tags = list(bcp.suppressed_triggers_for(bound_id)) if bcp else []
        shield_blocks = int(bcp.metrics.get("shield_blocks", 0)) if bcp else 0
        replay = (receipt.get("bcp") or {}).get("counterfactual_replay") or {}

        # Measure P1 feedback pathway calibration lift from miscalibrated start on the same episodes
        mse_drop = 0.0
        if evo_policy == "bcp_full" and bcp is not None:
            miscal = BCPState.from_dict(bcp.to_dict())
            miscal.feedback_pathway = FeedbackPathwayModel(
                channel_weights={
                    "post_latch_progress": 0.12,
                    "reinhibitory_erase": -0.22,
                    "rca_stage_alignment": -0.08,
                    "verifier_f2p_gain": 0.10,
                    "verifier_p2p_preservation": 0.10,
                    "episode_outcome": 0.10,
                },
                learning_rate=0.22,
                prior_l2=0.02,
            )
            rep = run_counterfactual_replay_learning(miscal, epochs=5)
            mse_drop = round(float(rep.get("mse_before", 0.0)) - float(rep.get("mse_after", 0.0)), 4)

        return {
            "arm": name,
            "evolution_policy": evo_policy,
            "ltm_policy": ltm_policy,
            "effective_P_weight": round(p_unit_w, 4),
            "attributed_F_weight": round(f_unit_w, 4),
            "local_credit_gap_P_minus_F": round(p_unit_w - f_unit_w, 4),
            "healthy_schema_weight": round(norm_w, 4),
            "misleading_schema_weight": round(bound_w, 4),
            "unactivated_cache_weight": round(cache_w, 4),
            "healthy_vs_misleading_u_margin": round(norm_u - bound_u, 4),
            "misleading_dormant_or_suppressed": bool(bound_dormant or bound_u < norm_u - 0.15),
            "interference_shield_blocks": shield_blocks,
            "boundary_suppressed_tags": suppressed_tags,
            "replay_executed": bool(replay.get("executed", False)),
            "replay_calibration_mse_drop": mse_drop,
            "false_gate_on_lexical_noise": false_gate_open,
        }


def run_benchmark(output_json: Path | None = None) -> list[dict]:
    arms = [
        ("v26_baseline", "grounding_feedback", "split_attractor_v25_lenient"),
        ("bcp_ablate_plain_score", "bcp_ablate_plain_score", "bcp_ablate_plain_score"),
        ("v27_bcp_plasticity", "bcp_plasticity", "v27_bcp_plasticity"),
        ("v27_bcp_full", "bcp_full", "v27_bcp_full"),
    ]
    results = [evaluate_arm(name, evo, ltm) for name, evo, ltm in arms]
    if output_json is not None:
        output_json.parent.mkdir(parents=True, exist_ok=True)
        output_json.write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")
    return results


def main() -> None:
    parser = argparse.ArgumentParser(description="Run V27BCP 4-arm local ablation benchmark.")
    parser.add_argument("--output", type=Path, default=None, help="Optional JSON report path.")
    args = parser.parse_args()
    results = run_benchmark(args.output)
    print(json.dumps(results, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
