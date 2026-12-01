from __future__ import annotations

from pathlib import Path

from metacorsi.knowledge.evolution import (
    VerifiedEpisode,
    _classify_step_grounding_credits,
    evolve_from_episodes,
)
from metacorsi.knowledge.grounding import GroundedKnowledgeGraph
from metacorsi.knowledge.indexed_ltm import GroundingRecord, IndexedLTM
from metacorsi.knowledge.split_attractor import DiagnosticStateBuffer, SplitAttractorWM
from metacorsi.knowledge.store import KnowledgeAtom, VersionedKnowledgeStore
from test_split_attractor_v24 import _build_multi_schema_ltm


def test_split_attractor_wm_and_diagnostic_buffer_state_roundtrip():
    ltm = _build_multi_schema_ltm()
    wm1 = SplitAttractorWM(mode="lenient", max_steps=24)

    # Step 1: Step 0 closed
    _, sig0, pfg0 = ltm.score_candidates(
        task_id="novel-target__trial",
        task_text="repair recursive cache state propagation",
        repository_evidence="",
        policy="split_attractor_v25_lenient",
    )
    wm1.step(sig0, has_live_evidence=False, has_diagnostic_evidence=False, pfg_summary=pfg0)

    # Step 2: diagnostic failure opens gate
    diag = (
        "METACORSI_CONFIRMED_FAILURE_EVIDENCE\n"
        "File src/cache/engine.py: AssertionError cache state failed to propagate across recursive scope"
    )
    _, sig1, pfg1 = ltm.score_candidates(
        task_id="novel-target__trial",
        task_text="repair recursive cache state propagation",
        repository_evidence=diag,
        policy="split_attractor_v25_lenient",
    )
    res1 = wm1.step(
        sig1,
        has_live_evidence=True,
        has_diagnostic_evidence=pfg1["has_diagnostic_evidence"],
        pfg_summary=pfg1,
    )
    assert res1.gate == 1

    # Export state and restore into a brand new SplitAttractorWM (simulating stateless subprocess call)
    exported = wm1.export_state()
    wm2 = SplitAttractorWM(mode="lenient", max_steps=24)
    wm2.load_state(exported)
    assert wm2.step_count == wm1.step_count
    assert wm2.gate == wm1.gate == 1
    assert wm2.active_abstract_id == wm1.active_abstract_id
    assert wm2.active_grounding is not None
    assert wm2.active_grounding.grounding_id == res1.active_grounding.grounding_id
    assert wm2.h_state == wm1.h_state

    # Step 3 on restored WM: explicit counterevidence erases cleanly with accurate metrics
    res2 = wm2.step(
        sig1,
        has_live_evidence=True,
        has_diagnostic_evidence=True,
        explicit_counterevidence=True,
        pfg_summary=pfg1,
    )
    assert res2.gate == 0
    assert res2.transition == "reinhibitory_erase"
    metrics = wm2.metrics()
    assert metrics["total_steps"] == 3
    assert metrics["disinhibitory_writes"] == 1
    assert metrics["reinhibitory_erases"] == 1
    assert metrics["retraction_rate"] == 1.0

    # DiagnosticStateBuffer roundtrip
    buf1 = DiagnosticStateBuffer(max_recent=2)
    buf1.record(diag, is_diagnostic_failure=True)
    buf1.record("$ cat README.md", is_diagnostic_failure=False)
    buf2 = DiagnosticStateBuffer(max_recent=2)
    buf2.load_state(buf1.export_state())
    assert buf2.render_window() == buf1.render_window()
    assert buf2.active_error_signature == buf1.active_error_signature


def test_step_level_credit_prevents_retracted_schema_free_riding_on_pass(tmp_path: Path):
    """A schema retracted via reinhibitory_erase must receive 'retracted' credit even if reward == 1."""
    ltm = _build_multi_schema_ltm()
    store_path = tmp_path / "current.json"
    VersionedKnowledgeStore(tuple(r.atom for r in ltm.records.values()), version=30).save_active(
        store_path
    )
    ltm.commit(tmp_path / "ltm")

    cache_id = next(a.abstract_id for a in ltm.abstractions.values() if a.capability == "cache-state")
    parser_id = next(
        a.abstract_id for a in ltm.abstractions.values() if a.capability == "parsing-schema"
    )
    g_cache = {
        "grounding_id": "grounding.retracted_cache",
        "abstract_id": cache_id,
        "repository": "novel-app",
        "capability": "cache-state",
        "context_digest": "d1",
    }
    g_parser = {
        "grounding_id": "grounding.corroborated_parser",
        "abstract_id": parser_id,
        "repository": "novel-app",
        "capability": "parsing-schema",
        "context_digest": "d2",
    }

    # Passing episode where cache schema was retracted at step 3, then parser schema latched at step 4
    # and cleared diagnostic errors at step 5!
    ep = VerifiedEpisode(
        task="novel-app-fix",
        reward=1.0,
        f2p_passed=5,
        f2p_total=5,
        p2p_passed=10,
        p2p_total=10,
        final_analysis="fixed parser validation",
        patch="+++ b/src/parser.py\n+def fix(): pass\n",
        source="test",
        groundings=(g_parser,),
        grounding_history=(
            {"step": 1, "gate": 0, "transition": "stay_tracking", "grounding": []},
            {
                "step": 2,
                "gate": 1,
                "transition": "disinhibitory_write",
                "active_abstract_id": cache_id,
                "pfg": {"has_diagnostic_evidence": True, "confirmed_failure": True},
                "grounding": [g_cache],
            },
            {
                "step": 3,
                "gate": 0,
                "transition": "reinhibitory_erase",
                "active_abstract_id": None,
                "previous_abstract_id": cache_id,
                "pfg": {"has_diagnostic_evidence": True, "confirmed_failure": True},
                "grounding": [],
            },
            {
                "step": 4,
                "gate": 1,
                "transition": "disinhibitory_write",
                "active_abstract_id": parser_id,
                "pfg": {"has_diagnostic_evidence": True, "confirmed_failure": True},
                "grounding": [g_parser],
            },
            {
                "step": 5,
                "gate": 1,
                "transition": "sustained_latch",
                "active_abstract_id": parser_id,
                "pfg": {
                    "has_diagnostic_evidence": False,
                    "confirmed_failure": False,
                    "error_signature_changed": True,
                },
                "grounding": [g_parser],
            },
        ),
    )

    credits = {raw["grounding_id"]: status for raw, status, _ in _classify_step_grounding_credits(ep)}
    assert credits["grounding.retracted_cache"] == "retracted"
    assert credits["grounding.corroborated_parser"] == "verified"

    evolve_from_episodes(store_path, (ep,), policy="grounding_feedback")
    reloaded = IndexedLTM.load(tmp_path / "ltm")
    by_gid = {g.grounding_id: g for g in reloaded.groundings}
    assert by_gid["grounding.retracted_cache"].status == "retracted"
    assert by_gid["grounding.corroborated_parser"].status == "verified"
    # Retracted cache schema must record novel-app-fix as negative, NOT positive
    assert "novel-app-fix" in reloaded.abstractions[cache_id].negative_tasks
    assert "novel-app-fix" not in reloaded.abstractions[cache_id].positive_tasks
    assert "novel-app-fix" in reloaded.abstractions[parser_id].positive_tasks


def test_step_level_credit_weak_verified_and_unactivated_not_penalized():
    # 1. Passing episode where schema latched on final step with no post-latch resolution evidence
    ep_weak = VerifiedEpisode(
        task="task-weak",
        reward=1.0,
        f2p_passed=1,
        f2p_total=1,
        p2p_passed=1,
        p2p_total=1,
        final_analysis="done",
        patch="",
        source="test",
        grounding_history=(
            {
                "step": 1,
                "gate": 1,
                "transition": "disinhibitory_write",
                "active_abstract_id": "abs.1",
                "pfg": {"has_diagnostic_evidence": True, "confirmed_failure": True},
                "grounding": [{"grounding_id": "g.weak", "abstract_id": "abs.1"}],
            },
        ),
    )
    credits_weak = _classify_step_grounding_credits(ep_weak)
    assert len(credits_weak) == 1
    assert credits_weak[0][1] == "weak_verified"

    # 2. Failing episode where gate stayed closed throughout -> never penalize unactivated schemas
    ep_unactivated = VerifiedEpisode(
        task="task-fail-closed",
        reward=0.0,
        f2p_passed=0,
        f2p_total=1,
        p2p_passed=1,
        p2p_total=1,
        final_analysis="failed",
        patch="",
        source="test",
        groundings=({"grounding_id": "g.never_opened", "abstract_id": "abs.never"},),
        grounding_history=(
            {"step": 1, "gate": 0, "transition": "stay_tracking", "grounding": []},
            {"step": 2, "gate": 0, "transition": "stay_tracking", "grounding": []},
        ),
    )
    assert _classify_step_grounding_credits(ep_unactivated) == []


def test_non_destructive_dormant_view_suppresses_repeatedly_retracted_schema():
    ltm = _build_multi_schema_ltm()
    cache_id = next(a.abstract_id for a in ltm.abstractions.values() if a.capability == "cache-state")
    atom_count_before = len(ltm.records)

    # First test: 1 retraction downweights residual_weight softly without going dormant
    one_retract = GroundingRecord(
        grounding_id="g.ret.1",
        abstract_id=cache_id,
        task="prior-task-1",
        repository="prior",
        capability="cache-state",
        context_digest="c1",
        activation_evidence=("cache",),
        bindings={},
        instantiated_action=(),
        status="retracted",
    )
    diag = (
        "METACORSI_CONFIRMED_FAILURE_EVIDENCE\n"
        "File src/cache/engine.py: AssertionError cache state failed to propagate across recursive scope"
    )
    _, g_clean = ltm.ground(
        task_id="novel-target__trial",
        task_text="repair recursive cache state propagation",
        repository_evidence=diag,
        policy="split_attractor_v25_lenient",
    )
    ltm_one = IndexedLTM(
        version=ltm.version,
        records=ltm.records,
        indexes=ltm.indexes,
        nodes=ltm.nodes,
        edges=ltm.edges,
        anchors=ltm.anchors,
        abstractions=ltm.abstractions,
        groundings=(one_retract,),
        manifest=ltm.manifest,
    )
    _, g_one = ltm_one.ground(
        task_id="novel-target__trial",
        task_text="repair recursive cache state propagation",
        repository_evidence=diag,
        policy="split_attractor_v25_lenient",
    )
    assert len(g_clean) == 1 and len(g_one) == 1
    assert float(g_one[0].bindings["abstract_residual_weight"]) < float(
        g_clean[0].bindings["abstract_residual_weight"]
    )
    assert g_one[0].bindings["retracted_count"] == "1"

    # Second test: 2 retractions + 0 verifications marks schema dormant in V25 runtime view,
    # while preserving all immutable atoms in LTM.
    two_retract = GroundingRecord(
        grounding_id="g.ret.2",
        abstract_id=cache_id,
        task="prior-task-2",
        repository="prior",
        capability="cache-state",
        context_digest="c2",
        activation_evidence=("cache",),
        bindings={},
        instantiated_action=(),
        status="retracted",
    )
    ltm_dormant = IndexedLTM(
        version=ltm.version,
        records=ltm.records,
        indexes=ltm.indexes,
        nodes=ltm.nodes,
        edges=ltm.edges,
        anchors=ltm.anchors,
        abstractions=ltm.abstractions,
        groundings=(one_retract, two_retract),
        manifest=ltm.manifest,
    )
    assert len(ltm_dormant.records) == atom_count_before  # Non-destructive!
    assert cache_id in ltm_dormant.abstractions

    _, sigs, pfg = ltm_dormant.score_candidates(
        task_id="novel-target__trial",
        task_text="repair recursive cache state propagation",
        repository_evidence=diag,
        policy="split_attractor_v25_lenient",
    )
    assert pfg["dormant_skipped_count"] == 1
    assert cache_id in pfg["dormant_abstract_ids"]
    assert all(s.abstract_id != cache_id for s in sigs)
