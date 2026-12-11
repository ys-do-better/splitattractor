"""Unit and closed-loop tests for MetaCoRSI V27BCP (Balance-Controlled Memory Plasticity)."""

from __future__ import annotations

import json
from pathlib import Path

from metacorsi.brain import MetaCoRSIBrain
from metacorsi.knowledge.bcp import (
    BCPState,
    ClusterInterferenceGraph,
    FeedbackPathwayModel,
    apply_bcmp_update,
    compute_local_credits,
    run_counterfactual_replay_learning,
)
from metacorsi.knowledge.evolution import VerifiedEpisode, evolve_from_episodes
from metacorsi.knowledge.grounding import GroundedKnowledgeGraph
from metacorsi.knowledge.indexed_ltm import IndexedLTM
from metacorsi.knowledge.store import KnowledgeAtom, VersionedKnowledgeStore, k7_seed_atoms


def _seed_store_with_overlapping_schemas(tmp_path: Path) -> tuple[Path, IndexedLTM, str, str]:
    """Create a store with two distinct schemas sharing overlapping trigger cues."""
    store_path = tmp_path / "current.json"
    atoms = (
        *k7_seed_atoms(),
        # Schema A (healthy parsing-schema / normalization)
        KnowledgeAtom(
            "deepswe.alpha-config-parse.pass.p.001",
            "P",
            "Observe config parser normalization tokens and schema header fields before editing.",
            "DeepSWE verifier:alpha-config-parse",
            1.0,
            ("alpha", "config", "parser", "normalize", "schema", "header", "tokens"),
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
            "Fix config parser normalization in parser/normalize.py without breaking legacy keys.",
            "DeepSWE verifier:alpha-config-parse",
            1.0,
            ("alpha", "config", "parser", "normalize", "schema", "canonical"),
        ),
        KnowledgeAtom(
            "deepswe.alpha-config-parse.pass.s.004",
            "S",
            "Preserve backward compatibility for legacy parser config headers and F2P checks.",
            "DeepSWE verifier:alpha-config-parse",
            1.0,
            ("alpha", "config", "parser", "normalize", "schema", "preserve"),
        ),
        # Schema B (misleading overlapping schema in parsing-schema / boundary-decision)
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
            "Root cause in config parser boundary edge precedence: implicit fallback overrides explicit.",
            "DeepSWE verifier:beta-config-boundary",
            0.95,
            ("beta", "config", "parser", "boundary", "schema", "precedence", "fallback"),
        ),
        KnowledgeAtom(
            "deepswe.beta-config-boundary.pass.f.103",
            "F",
            "Fix config parser boundary precedence in parser/boundary.py with strict edge guard.",
            "DeepSWE verifier:beta-config-boundary",
            1.0,
            ("beta", "config", "parser", "boundary", "schema", "precedence"),
        ),
        KnowledgeAtom(
            "deepswe.beta-config-boundary.pass.s.104",
            "S",
            "Guard parser boundary precedence against silent regression on explicit rules.",
            "DeepSWE verifier:beta-config-boundary",
            1.0,
            ("beta", "config", "parser", "boundary", "schema", "preserve"),
        ),
        # Schema C (unactivated unrelated cache-state schema)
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
    graph = GroundedKnowledgeGraph()
    indexed = IndexedLTM.build(
        atoms=store.active.atoms,
        version=store.active.version,
        parent=store.active.parent,
        graph=graph,
    )
    indexed.commit(tmp_path / "ltm")
    norm_id = next(
        aid for aid, a in indexed.abstractions.items() if a.causal_locus == "normalization"
    )
    bound_id = next(
        aid for aid, a in indexed.abstractions.items() if a.causal_locus == "boundary-decision"
    )
    return store_path, indexed, norm_id, bound_id


def test_p0_local_credit_protects_effective_units_and_ignores_unactivated(tmp_path: Path):
    """In a patch_materialization_failure episode, BCMP protects corroborated P while
    depressing F/S, ignores unactivated schemas, and outperforms naive broadcast."""
    _, indexed, norm_id, _ = _seed_store_with_overlapping_schemas(tmp_path)
    cache_id = next(
        aid for aid, a in indexed.abstractions.items() if a.capability == "cache-state"
    )
    source_atoms = [
        "deepswe.alpha-config-parse.pass.p.001",
        "deepswe.alpha-config-parse.pass.r.002",
        "deepswe.alpha-config-parse.pass.f.003",
        "deepswe.alpha-config-parse.pass.s.004",
    ]
    # Failing episode with empty patch -> RCA diagnoses patch_materialization_failure,
    # while step 2 showed post-latch error signature progress (localization worked).
    ep = VerifiedEpisode(
        task="delta-config-task",
        reward=0.0,
        f2p_passed=0,
        f2p_total=4,
        p2p_passed=10,
        p2p_total=10,
        final_analysis="Located target normalization site, but forgot to write patch.",
        patch="",
        source="test:local-credit",
        groundings=(
            {
                "grounding_id": "g.norm.1",
                "abstract_id": norm_id,
                "capability": "parsing-schema",
                "source_atom_ids": source_atoms,
            },
        ),
        grounding_history=(
            {
                "step": 1,
                "gate": 1,
                "transition": "disinhibit_latch",
                "active_abstract_id": norm_id,
                "previous_abstract_id": None,
                "pfg": {"u_scores": {norm_id: 0.72, cache_id: 0.12}, "has_diagnostic_evidence": True},
                "grounding": [
                    {
                        "grounding_id": "g.norm.1",
                        "abstract_id": norm_id,
                        "capability": "parsing-schema",
                        "source_atom_ids": source_atoms,
                    }
                ],
            },
            {
                "step": 2,
                "gate": 1,
                "transition": "recurrent_hold",
                "active_abstract_id": norm_id,
                "previous_abstract_id": norm_id,
                "pfg": {
                    "u_scores": {norm_id: 0.70, cache_id: 0.10},
                    "has_diagnostic_evidence": True,
                    "error_signature_changed": True,
                },
            },
        ),
    )

    bcmp_state = BCPState(policy="v27_bcp_full")
    plain_state = BCPState(policy="bcp_ablate_plain_score")

    bcmp_signals, _ = compute_local_credits(
        episode=ep,
        root_kind="patch_materialization_failure",
        abstractions=indexed.abstractions,
        records=indexed.records,
        feedback_pathway=bcmp_state.feedback_pathway,
        plain_mode=False,
    )
    plain_signals, _ = compute_local_credits(
        episode=ep,
        root_kind="patch_materialization_failure",
        abstractions=indexed.abstractions,
        records=indexed.records,
        feedback_pathway=plain_state.feedback_pathway,
        plain_mode=True,
    )

    # Unactivated cache schema must receive zero credit signals
    assert all(s.unit_id != cache_id for s in bcmp_signals)

    apply_bcmp_update(
        bcmp_state,
        bcmp_signals,
        abstractions=indexed.abstractions,
        records=indexed.records,
        enable_interference_control=True,
        plain_mode=False,
    )
    apply_bcmp_update(
        plain_state,
        plain_signals,
        abstractions=indexed.abstractions,
        records=indexed.records,
        enable_interference_control=False,
        plain_mode=True,
    )

    p_bcmp = bcmp_state.units["deepswe.alpha-config-parse.pass.p.001"]
    f_bcmp = bcmp_state.units["deepswe.alpha-config-parse.pass.f.003"]
    p_plain = plain_state.units["deepswe.alpha-config-parse.pass.p.001"]
    f_plain = plain_state.units["deepswe.alpha-config-parse.pass.f.003"]

    # BCMP differentiates P (protected) vs F (attributed to materialization failure)
    assert p_bcmp.plasticity_weight > f_bcmp.plasticity_weight
    assert p_bcmp.plasticity_weight > p_plain.plasticity_weight
    # Plain baseline punishes P and F identically
    assert abs(p_plain.plasticity_weight - f_plain.plasticity_weight) < 1e-6
    # Unactivated cache schema stays at neutral weight 1.0
    assert bcmp_state.units[cache_id].plasticity_weight == 1.0
    assert bcmp_state.units[cache_id].update_count == 0


def test_p0_anti_freeriding_and_backbone_deadzone_protection(tmp_path: Path):
    """Retracted schema loses plasticity even on passing episode; backbone resists single noise."""
    _, indexed, norm_id, bound_id = _seed_store_with_overlapping_schemas(tmp_path)
    state = BCPState(policy="v27_bcp_full")
    backbone_ids = set(indexed.abstractions[norm_id].supporting_atom_ids)

    # Episode passes eventually, but bound_id misled step 1 and was retracted at step 2;
    # norm_id latched at step 3 and corroborated at step 4.
    ep = VerifiedEpisode(
        task="epsilon-config-task",
        reward=1.0,
        f2p_passed=5,
        f2p_total=5,
        p2p_passed=10,
        p2p_total=10,
        final_analysis="Switched away from boundary hypothesis and fixed normalization.",
        patch="diff --git a/x.py b/x.py\n+++ b/x.py\n+def fix(): pass\n",
        source="test:anti-freeride",
        groundings=({"grounding_id": "g.norm.2", "abstract_id": norm_id, "capability": "parsing-schema"},),
        grounding_history=(
            {
                "step": 1,
                "gate": 1,
                "transition": "disinhibit_latch",
                "active_abstract_id": bound_id,
                "previous_abstract_id": None,
                "pfg": {"u_scores": {bound_id: 0.78, norm_id: 0.65}, "has_diagnostic_evidence": True},
                "grounding": [{"grounding_id": "g.bound.1", "abstract_id": bound_id, "capability": "parsing-schema"}],
            },
            {
                "step": 2,
                "gate": 0,
                "transition": "reinhibitory_erase",
                "active_abstract_id": None,
                "previous_abstract_id": bound_id,
                "pfg": {"u_scores": {bound_id: 0.20, norm_id: 0.66}, "has_diagnostic_evidence": True},
            },
            {
                "step": 3,
                "gate": 1,
                "transition": "disinhibit_latch",
                "active_abstract_id": norm_id,
                "previous_abstract_id": None,
                "pfg": {"u_scores": {norm_id: 0.74, bound_id: 0.15}, "has_diagnostic_evidence": True},
                "grounding": [{"grounding_id": "g.norm.2", "abstract_id": norm_id, "capability": "parsing-schema"}],
            },
            {
                "step": 4,
                "gate": 1,
                "transition": "recurrent_hold",
                "active_abstract_id": norm_id,
                "previous_abstract_id": norm_id,
                "pfg": {"u_scores": {norm_id: 0.72}, "has_diagnostic_evidence": False, "confirmed_failure": False},
            },
        ),
    )

    signals, _ = compute_local_credits(
        episode=ep,
        root_kind="verified_success",
        abstractions=indexed.abstractions,
        records=indexed.records,
        feedback_pathway=state.feedback_pathway,
    )
    apply_bcmp_update(
        state,
        signals,
        abstractions=indexed.abstractions,
        records=indexed.records,
        backbone_atom_ids=backbone_ids,
        enable_interference_control=True,
    )

    # Retracted bound_id must be depressed (no free-riding on reward=1.0)
    assert state.units[bound_id].balance_error < 0.0
    assert state.units[bound_id].plasticity_weight < 1.0
    assert state.units[bound_id].retraction_count == 1
    # Corroborated norm_id rises or stays above bound_id
    assert state.units[norm_id].plasticity_weight >= 1.0
    assert state.units[norm_id].plasticity_weight > state.units[bound_id].plasticity_weight

    # Single noisy failure on backbone schema stays protected in HOLD deadzone
    before_backbone_w = state.units[norm_id].plasticity_weight
    noisy_fail = VerifiedEpisode(
        task="zeta-noise-task",
        reward=0.0,
        f2p_passed=3,
        f2p_total=4,
        p2p_passed=10,
        p2p_total=10,
        final_analysis="Minor edge case miss.",
        patch="diff --git a/x.py b/x.py\n+++ b/x.py\n+x = 1\n",
        source="test:noise",
        groundings=({"grounding_id": "g.norm.3", "abstract_id": norm_id, "capability": "parsing-schema"},),
        grounding_history=(
            {
                "step": 1,
                "gate": 1,
                "transition": "disinhibit_latch",
                "active_abstract_id": norm_id,
                "previous_abstract_id": None,
                "pfg": {"u_scores": {norm_id: 0.70}, "has_diagnostic_evidence": True},
                "grounding": [{"grounding_id": "g.norm.3", "abstract_id": norm_id, "capability": "parsing-schema"}],
            },
        ),
    )
    noise_sigs, _ = compute_local_credits(
        episode=noisy_fail,
        root_kind="contract_boundary_gap",
        abstractions=indexed.abstractions,
        records=indexed.records,
        feedback_pathway=state.feedback_pathway,
    )
    apply_bcmp_update(
        state,
        noise_sigs,
        abstractions=indexed.abstractions,
        records=indexed.records,
        backbone_atom_ids=backbone_ids,
        enable_interference_control=True,
    )
    assert state.units[norm_id].is_backbone is True
    assert state.units[norm_id].last_action == "HOLD"
    assert abs(state.units[norm_id].plasticity_weight - before_backbone_w) < 0.05


def test_p1_counterfactual_replay_improves_feedback_pathway_mse(tmp_path: Path):
    """Offline counterfactual replay optimizes learnable feedback pathway weights."""
    _, indexed, norm_id, bound_id = _seed_store_with_overlapping_schemas(tmp_path)
    # Intentionally miscalibrate feedback pathway weights away from optimal attribution
    miscalibrated = FeedbackPathwayModel(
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
    state = BCPState(policy="v27_bcp_full", feedback_pathway=miscalibrated)

    # Populate replay buffer with diverse episodes (retraction, corroborated pass, materialization fail)
    episodes = [
        (
            "verified_success",
            VerifiedEpisode(
                task="replay-pass-1",
                reward=1.0,
                f2p_passed=4,
                f2p_total=4,
                p2p_passed=8,
                p2p_total=8,
                final_analysis="Solved via normalization after retracting boundary schema.",
                patch="+++ b/a.py\n+x=1\n",
                source="replay:1",
                grounding_history=(
                    {
                        "step": 1,
                        "gate": 1,
                        "transition": "disinhibit_latch",
                        "active_abstract_id": bound_id,
                        "pfg": {"u_scores": {bound_id: 0.76, norm_id: 0.62}, "has_diagnostic_evidence": True},
                        "grounding": [{"grounding_id": "g.r1.b", "abstract_id": bound_id, "capability": "parsing-schema"}],
                    },
                    {
                        "step": 2,
                        "gate": 0,
                        "transition": "reinhibitory_erase",
                        "active_abstract_id": None,
                        "previous_abstract_id": bound_id,
                        "pfg": {"u_scores": {bound_id: 0.15, norm_id: 0.65}, "has_diagnostic_evidence": True},
                    },
                    {
                        "step": 3,
                        "gate": 1,
                        "transition": "disinhibit_latch",
                        "active_abstract_id": norm_id,
                        "pfg": {"u_scores": {norm_id: 0.74}, "has_diagnostic_evidence": True},
                        "grounding": [{"grounding_id": "g.r1.n", "abstract_id": norm_id, "capability": "parsing-schema"}],
                    },
                    {
                        "step": 4,
                        "gate": 1,
                        "transition": "recurrent_hold",
                        "active_abstract_id": norm_id,
                        "pfg": {"u_scores": {norm_id: 0.73}, "has_diagnostic_evidence": False, "confirmed_failure": False},
                    },
                ),
            ),
        ),
        (
            "patch_materialization_failure",
            VerifiedEpisode(
                task="replay-fail-2",
                reward=0.0,
                f2p_passed=0,
                f2p_total=3,
                p2p_passed=8,
                p2p_total=8,
                final_analysis="Empty patch.",
                patch="",
                source="replay:2",
                grounding_history=(
                    {
                        "step": 1,
                        "gate": 1,
                        "transition": "disinhibit_latch",
                        "active_abstract_id": bound_id,
                        "pfg": {"u_scores": {bound_id: 0.70, norm_id: 0.55}, "has_diagnostic_evidence": True},
                        "grounding": [{"grounding_id": "g.r2.b", "abstract_id": bound_id, "capability": "parsing-schema"}],
                    },
                ),
            ),
        ),
    ]
    for rk, ep in episodes:
        _, entry = compute_local_credits(
            episode=ep,
            root_kind=rk,
            abstractions=indexed.abstractions,
            records=indexed.records,
            feedback_pathway=state.feedback_pathway,
        )
        state.replay_buffer.append(entry)

    report = run_counterfactual_replay_learning(state, epochs=5)
    assert report["executed"] is True
    assert report["updated"] is True
    assert report["samples"] >= 2
    assert report["mse_after"] < report["mse_before"]
    # Retraction channel magnitude should become stronger (more negative) after learning
    assert state.feedback_pathway.channel_weights["reinhibitory_erase"] < -0.22
    assert state.feedback_pathway.replay_updates == 1


def test_p2_cluster_interference_shield_and_boundary_revision(tmp_path: Path):
    """High-overlap failing schema triggers boundary revision while shielding healthy neighbor."""
    _, indexed, norm_id, bound_id = _seed_store_with_overlapping_schemas(tmp_path)
    graph = ClusterInterferenceGraph.build(indexed.abstractions, overlap_threshold=0.25)
    neighbors = graph.high_overlap_neighbors(bound_id)
    assert any(n["neighbor_id"] == norm_id for n in neighbors)

    state_shielded = BCPState(policy="v27_bcp_full")
    state_unshielded = BCPState(policy="v27_bcp_plasticity")

    # Episode where bound_id was retracted and norm_id also caught partial negative failure
    ep = VerifiedEpisode(
        task="interference-probe",
        reward=0.0,
        f2p_passed=0,
        f2p_total=3,
        p2p_passed=5,
        p2p_total=8,
        final_analysis="Boundary schema misled early; regression followed.",
        patch="+++ b/p.py\n+pass\n",
        source="test:interference",
        grounding_history=(
            {
                "step": 1,
                "gate": 1,
                "transition": "disinhibit_latch",
                "active_abstract_id": bound_id,
                "pfg": {"u_scores": {bound_id: 0.72, norm_id: 0.60}, "has_diagnostic_evidence": True},
                "grounding": [{"grounding_id": "g.i.b", "abstract_id": bound_id, "capability": "parsing-schema"}],
            },
            {
                "step": 2,
                "gate": 0,
                "transition": "reinhibitory_erase",
                "active_abstract_id": None,
                "previous_abstract_id": bound_id,
                "pfg": {"u_scores": {bound_id: 0.15, norm_id: 0.62}, "has_diagnostic_evidence": True},
            },
            {
                "step": 3,
                "gate": 1,
                "transition": "disinhibit_latch",
                "active_abstract_id": norm_id,
                "pfg": {"u_scores": {norm_id: 0.64}, "has_diagnostic_evidence": True},
                "grounding": [{"grounding_id": "g.i.n", "abstract_id": norm_id, "capability": "parsing-schema"}],
            },
        ),
    )

    for st, enable_ic in ((state_shielded, True), (state_unshielded, False)):
        sigs, _ = compute_local_credits(
            episode=ep,
            root_kind="preservation_regression",
            abstractions=indexed.abstractions,
            records=indexed.records,
            feedback_pathway=st.feedback_pathway,
        )
        apply_bcmp_update(
            st,
            sigs,
            abstractions=indexed.abstractions,
            records=indexed.records,
            enable_interference_control=enable_ic,
        )

    # Shielded healthy neighbor retains strictly higher plasticity weight than unshielded
    assert state_shielded.units[norm_id].shield_events >= 1
    assert state_shielded.units[norm_id].plasticity_weight > state_unshielded.units[norm_id].plasticity_weight
    # Failing overlapping schema gets boundary revision with suppressed shared triggers
    assert len(state_shielded.units[bound_id].suppressed_triggers) > 0
    assert state_shielded.units[bound_id].last_action in {"REVISE_BOUNDARY", "QUARANTINED"}


def test_end_to_end_bcp_evolution_persistence_and_runtime_modulation(tmp_path: Path, monkeypatch):
    """evolve_from_episodes(policy='bcp_full') persists bcp_state.json in IndexedLTM and
    modulates MetaCoRSIBrain scoring without relaxing V25/V26 diagnostic gating."""
    store_path, indexed, norm_id, bound_id = _seed_store_with_overlapping_schemas(tmp_path)

    # Two rounds: bound_id repeatedly retracted; norm_id corroborated and passing
    ep1 = VerifiedEpisode(
        task="omega-config-fix",
        reward=1.0,
        f2p_passed=4,
        f2p_total=4,
        p2p_passed=10,
        p2p_total=10,
        final_analysis="Normalized parser schema keys cleanly.",
        patch="+++ b/parser/normalize.py\n+def normalize_keys(): return True\n",
        source="test:e2e:1",
        groundings=({"grounding_id": "g.e2e.n1", "abstract_id": norm_id, "capability": "parsing-schema"},),
        grounding_history=(
            {
                "step": 1,
                "gate": 1,
                "transition": "disinhibit_latch",
                "active_abstract_id": bound_id,
                "pfg": {"u_scores": {bound_id: 0.75, norm_id: 0.65}, "has_diagnostic_evidence": True},
                "grounding": [{"grounding_id": "g.e2e.b1", "abstract_id": bound_id, "capability": "parsing-schema"}],
            },
            {
                "step": 2,
                "gate": 0,
                "transition": "reinhibitory_erase",
                "active_abstract_id": None,
                "previous_abstract_id": bound_id,
                "pfg": {"u_scores": {bound_id: 0.15, norm_id: 0.70}, "has_diagnostic_evidence": True},
            },
            {
                "step": 3,
                "gate": 1,
                "transition": "disinhibit_latch",
                "active_abstract_id": norm_id,
                "pfg": {"u_scores": {norm_id: 0.72}, "has_diagnostic_evidence": True},
                "grounding": [{"grounding_id": "g.e2e.n1", "abstract_id": norm_id, "capability": "parsing-schema"}],
            },
            {
                "step": 4,
                "gate": 1,
                "transition": "recurrent_hold",
                "active_abstract_id": norm_id,
                "pfg": {"u_scores": {norm_id: 0.72}, "has_diagnostic_evidence": False, "confirmed_failure": False},
            },
        ),
    )

    receipt = evolve_from_episodes(store_path, [ep1], policy="bcp_full")
    assert receipt["status"] == "promoted"
    assert "bcp" in receipt
    assert receipt["bcp"]["counterfactual_replay"]["executed"] is True

    # Reload IndexedLTM from disk and confirm SHA-verified bcp_state.json round-trip
    reloaded = IndexedLTM.load(tmp_path / "ltm", expected_version=receipt["version"])
    assert reloaded.bcp_state is not None
    assert "bcp_state.json" in reloaded.manifest["files"]
    assert reloaded.bcp_state.unit_weight(norm_id) > reloaded.bcp_state.unit_weight(bound_id)

    # Verify MetaCoRSIBrain under v27_bcp_full still blocks non-diagnostic lexical chatter
    monkeypatch.setenv("METACORSI_LTM_POLICY", "v27_bcp_full")
    brain = MetaCoRSIBrain(control_mode="rca_only", knowledge_path=store_path)
    assert brain.snapshot()["indexed_ltm"]["bcp"] is not None

    _, step_clean = brain.step_working_memory(
        "Investigate config parser normalization token behavior.",
        task_id="new-clean-task",
        repository_evidence="config parser normalize schema canonical tokens",
    )
    assert step_clean.gate == 0

    _, step_diag = brain.step_working_memory(
        "Investigate config parser normalization token behavior.",
        task_id="new-clean-task",
        repository_evidence=(
            "METACORSI_CONFIRMED_FAILURE_EVIDENCE\n"
            "AssertionError: config parser normalize canonical schema token mismatch in parser/normalize.py"
        ),
    )
    assert step_diag.gate == 1
    assert step_diag.active_abstract_id == norm_id
    assert step_diag.active_grounding is not None
    assert "bcp_weight" in step_diag.active_grounding.bindings
