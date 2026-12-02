from __future__ import annotations

from dataclasses import replace
from pathlib import Path

from metacorsi.brain import MetaCoRSIBrain
from metacorsi.knowledge.grounding import GroundedKnowledgeGraph
from metacorsi.knowledge.indexed_ltm import (
    GroundingRecord,
    IndexedLTM,
    render_grounded_application,
    render_split_attractor_directive,
)
from metacorsi.knowledge.split_attractor import CandidateSignal, SplitAttractorWM
from metacorsi.knowledge.store import KnowledgeAtom, VersionedKnowledgeStore
from test_split_attractor_v24 import _build_multi_schema_ltm


def _make_dummy_grounding(abstract_id: str, capability: str) -> GroundingRecord:
    return GroundingRecord(
        grounding_id=f"grounding.{abstract_id}",
        abstract_id=abstract_id,
        task="target-app__trial",
        repository="target-app",
        capability=capability,
        context_digest="deadbeef",
        activation_evidence=("cache", "scope"),
        bindings={
            "memory_strategy": "split_attractor_lenient",
            "module": f"{capability}/state-propagation",
            "local_episode_weight": "0.750",
            "abstract_residual_weight": "0.250",
            "source_episode": "source-a-cache",
            "grounded_atom_ids": "deepswe.source-a-cache.pass.r.base",
            "target_roles": "cache,scope",
            "live_symbols": "src/cache/engine.py",
            "authority": "DIAGNOSTIC_HYPOTHESIS",
        },
        instantiated_action=(
            "DIAGNOSTIC HYPOTHESIS (low-weight prior): verify state propagation.",
        ),
        verification_plan=("one focused counterexample turns green",),
        materialization_protocol=(),
    )


def test_v25_lenient_does_not_open_on_lexical_match_alone():
    """Improvement 1: No longer open the gate just because vocabulary tokens match."""
    ltm = _build_multi_schema_ltm()

    # Routine file browsing with 100% vocabulary overlap but NO failure/RCA evidence
    lexical_only_output = (
        "$ cat src/cache/engine.py\n"
        "def propagate_recursive_scope(cache, state, scope):\n"
        "    # recursive cache state propagation helper\n"
        "    return state\n"
    )

    # V24 opens purely on lexical overlap
    _, v24_groundings = ltm.ground(
        task_id="novel-target__trial",
        task_text="repair recursive cache state propagation",
        repository_evidence=lexical_only_output,
        policy="split_attractor_v24",
    )
    assert len(v24_groundings) == 1

    # V25-Lenient stays CLOSED because there is no diagnostic/failure evidence
    _, v25_signals, pfg = ltm.score_candidates(
        task_id="novel-target__trial",
        task_text="repair recursive cache state propagation",
        repository_evidence=lexical_only_output,
        policy="split_attractor_v25_lenient",
    )
    assert pfg["has_diagnostic_evidence"] is False
    wm = SplitAttractorWM(mode="lenient")
    step_lex = wm.step(
        v25_signals,
        has_live_evidence=True,
        has_diagnostic_evidence=pfg["has_diagnostic_evidence"],
        pfg_summary=pfg,
    )
    assert step_lex.gate == 0
    assert step_lex.active_grounding is None
    assert "lexical overlap" in step_lex.reason

    # Once real diagnostic failure evidence arrives with live causal locus, V25-Lenient opens
    diagnostic_failure = (
        "METACORSI_CONFIRMED_FAILURE_EVIDENCE\n"
        "File src/cache/engine.py, in def propagate_recursive_scope\n"
        "AssertionError: cache state failed to propagate across recursive scope"
    )
    _, diag_signals, diag_pfg = ltm.score_candidates(
        task_id="novel-target__trial",
        task_text="repair recursive cache state propagation",
        repository_evidence=diagnostic_failure,
        policy="split_attractor_v25_lenient",
    )
    assert diag_pfg["has_diagnostic_evidence"] is True
    step_open = wm.step(
        diag_signals,
        has_live_evidence=True,
        has_diagnostic_evidence=diag_pfg["has_diagnostic_evidence"],
        pfg_summary=diag_pfg,
    )
    assert step_open.gate == 1
    assert step_open.transition == "disinhibitory_write"
    assert step_open.active_grounding is not None
    assert step_open.active_grounding.capability == "cache-state"


def test_v25_lenient_filters_matched_candidates_before_top1_so_high_score_noise_cannot_shadow():
    """Improvement 2: High-score unmatched noise must not hog Top-1 and block a matched candidate."""
    noise_sig = CandidateSignal(
        abstract_id="abstract.noise_high_score",
        u_score=0.92,
        capability_match=0.80,
        causal_match=0.0,
        trigger_match=0.0,
        condition_matched=False,
        grounding=_make_dummy_grounding("abstract.noise_high_score", "parsing-schema"),
        matched_cues=(),
        causal_locus="validation-preservation",
        capability="parsing-schema",
    )
    valid_sig = CandidateSignal(
        abstract_id="abstract.valid_matched",
        u_score=0.55,
        capability_match=0.60,
        causal_match=1.0,
        trigger_match=0.67,
        condition_matched=True,
        grounding=_make_dummy_grounding("abstract.valid_matched", "cache-state"),
        matched_cues=("cache", "recursive"),
        causal_locus="state-propagation",
        capability="cache-state",
    )
    candidates = (noise_sig, valid_sig)

    # V24-SA ranks globally by p_score first, so 0.92 noise hogs Top-1 and blocks opening
    wm_v24 = SplitAttractorWM(mode="sa")
    res_v24 = wm_v24.step(candidates, has_live_evidence=True)
    assert res_v24.gate == 0
    assert res_v24.active_abstract_id is None
    assert "abstract.noise_high_score" in res_v24.reason

    # V25-Lenient filters condition_matched candidates FIRST, then selects Top-1
    wm_v25 = SplitAttractorWM(mode="lenient")
    res_v25 = wm_v25.step(
        candidates,
        has_live_evidence=True,
        has_diagnostic_evidence=True,
    )
    assert res_v25.gate == 1
    assert res_v25.active_abstract_id == "abstract.valid_matched"
    assert res_v25.transition == "disinhibitory_write"
    assert res_v25.pfg_summary["noise_top1_filtered"] is True
    assert res_v25.pfg_summary["filtered_noise_id"] == "abstract.noise_high_score"
    assert res_v25.pfg_summary["filtered_noise_p"] == 0.92
    assert wm_v25.metrics()["noise_top1_filtered_steps"] == 1


def test_v25_lenient_downweights_proposal_and_uses_diagnostic_tone():
    """Improvement 3: After opening, downweight cross-task proposal and render diagnostic tone."""
    ltm = _build_multi_schema_ltm()
    live_failure = (
        "METACORSI_CONFIRMED_FAILURE_EVIDENCE\n"
        "File src/cache/engine.py, in def propagate_recursive_scope\n"
        "AssertionError: cache state failed to propagate across recursive scope"
    )

    # Compare on a novel task (no verified task-local memory)
    b24_novel, g24_novel = ltm.ground(
        task_id="novel-target__trial",
        task_text="repair recursive cache state propagation",
        repository_evidence=live_failure,
        policy="split_attractor_v24",
    )
    b25_novel, g25_novel = ltm.ground(
        task_id="novel-target__trial",
        task_text="repair recursive cache state propagation",
        repository_evidence=live_failure,
        policy="split_attractor_v25_lenient",
    )
    assert len(g24_novel) == 1 and len(g25_novel) == 1
    res24_novel = float(g24_novel[0].bindings["abstract_residual_weight"])
    res25_novel = float(g25_novel[0].bindings["abstract_residual_weight"])
    loc25_novel = float(g25_novel[0].bindings["local_episode_weight"])
    assert res25_novel <= 0.28
    assert res25_novel < res24_novel
    assert loc25_novel >= 0.72

    # Compare on a known task (with verified task-local memory)
    _, g24_known = ltm.ground(
        task_id="target-app__trial",
        task_text="repair recursive cache state propagation",
        repository_evidence=live_failure,
        policy="split_attractor_v24",
    )
    _, g25_known = ltm.ground(
        task_id="target-app__trial",
        task_text="repair recursive cache state propagation",
        repository_evidence=live_failure,
        policy="split_attractor_v25_lenient",
    )
    assert len(g24_known) == 1 and len(g25_known) == 1
    res24_known = float(g24_known[0].bindings["abstract_residual_weight"])
    res25_known = float(g25_known[0].bindings["abstract_residual_weight"])
    assert res25_known <= 0.12
    assert res25_known < res24_known

    # Verify non-imperative diagnostic tone and empty materialization protocol
    rec = g25_novel[0]
    assert rec.materialization_protocol == ()
    assert rec.bindings["authority"] == "DIAGNOSTIC_HYPOTHESIS"
    assert rec.bindings["proposal_downweighted"] == "true"
    assert rec.bindings["diagnostic_tone"] == "true"
    joined_actions = "\n".join(rec.instantiated_action)
    assert "DIAGNOSTIC HYPOTHESIS" in joined_actions
    assert "DIAGNOSTIC CHECK" in joined_actions
    assert "TARGET ROLE BINDING" not in joined_actions
    assert "Bind directly" not in joined_actions

    rendered_app = render_grounded_application(
        b25_novel, g25_novel, policy="split_attractor_v25_lenient"
    )
    assert "SPLIT-ATTRACTOR V25-LENIENT DIAGNOSTIC PRIOR" in rendered_app
    assert "authority=DIAGNOSTIC_HYPOTHESIS" in rendered_app
    assert "NOT an edit command" in rendered_app
    assert "(downweighted)" in rendered_app
    assert "ROLE_BOUND_RESIDUAL" not in rendered_app

    # Also verify dynamic directive rendering
    _, sigs, pfg = ltm.score_candidates(
        task_id="novel-target__trial",
        task_text="repair recursive cache state propagation",
        repository_evidence=live_failure,
        policy="split_attractor_v25_lenient",
    )
    wm = SplitAttractorWM(mode="lenient")
    step_res = wm.step(
        sigs,
        has_live_evidence=True,
        has_diagnostic_evidence=pfg["has_diagnostic_evidence"],
        pfg_summary=pfg,
    )
    directive = render_split_attractor_directive(
        b25_novel, step_res, policy="split_attractor_v25_lenient"
    )
    assert "[SPLIT-ATTRACTOR V25-LENIENT DIAGNOSTIC HYPOTHESIS" in directive
    assert "authority=DIAGNOSTIC_HYPOTHESIS" in directive
    assert "NOT an edit command" in directive
    assert "SPLIT-ATTRACTOR DISINHIBITORY WRITE" not in directive
    assert "ROLE_BOUND_RESIDUAL" not in directive


def test_v25_lenient_brain_lifecycle_coupling_and_retraction(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("METACORSI_LTM_POLICY", "split_attractor_v25_lenient")
    ltm = _build_multi_schema_ltm()
    store_path = tmp_path / "current.json"
    store = VersionedKnowledgeStore(
        tuple(r.atom for r in ltm.records.values()),
        version=30,
    )
    store.save_active(store_path)
    ltm.commit(tmp_path / "ltm")

    brain = MetaCoRSIBrain(knowledge_path=store_path)
    assert brain.split_attractor.mode == "lenient"
    brain.generate_agent("dsh", "novel-target__trial", "repair recursive cache state")

    # Step 0: closed
    prompt0, step0 = brain.step_working_memory(
        "repair recursive cache state",
        task_id="novel-target__trial",
        repository_evidence="",
        has_live_evidence=False,
    )
    assert step0.gate == 0
    assert "No abstraction was applicable" in prompt0

    # Step 1: lexical-only browsing output stays closed
    prompt1, step1 = brain.step_working_memory(
        "repair recursive cache state",
        task_id="novel-target__trial",
        repository_evidence="cat src/cache.py\ncache state propagate recursive scope",
        has_live_evidence=True,
    )
    assert step1.gate == 0
    assert prompt1 == ""

    # Step 2: confirmed failure opens with diagnostic tone
    prompt2, step2 = brain.step_working_memory(
        "repair recursive cache state",
        task_id="novel-target__trial",
        repository_evidence=(
            "METACORSI_CONFIRMED_FAILURE_EVIDENCE\n"
            "src/cache/engine.py: cache state failed to propagate across recursive scope"
        ),
        has_live_evidence=True,
    )
    assert step2.gate == 1
    assert "SPLIT-ATTRACTOR V25-LENIENT DIAGNOSTIC HYPOTHESIS" in prompt2
    assert "authority=DIAGNOSTIC_HYPOTHESIS" in prompt2
    latched_id = step2.active_abstract_id

    # Step 3: ordinary command failure with low u_score preserves latch via w1 > 0 coupling
    _, sigs_neutral, pfg_neutral = brain.indexed_ltm.score_candidates(
        task_id="novel-target__trial",
        task_text="repair recursive cache state",
        repository_evidence="M src/main.py",
        policy="split_attractor_v25_lenient",
    )
    low_signals = tuple(replace(s, u_score=0.12, condition_matched=False) for s in sigs_neutral)
    step3 = brain.split_attractor.step(
        low_signals,
        has_live_evidence=True,
        has_diagnostic_evidence=False,
        ordinary_command_failure=True,
        pfg_summary=pfg_neutral,
    )
    assert step3.gate == 1
    assert step3.active_abstract_id == latched_id
    assert step3.transition == "sustained_latch"

    # Step 4: explicit counterevidence retracts cleanly in diagnostic tone
    prompt4, step4 = brain.step_working_memory(
        "repair recursive cache state",
        task_id="novel-target__trial",
        repository_evidence="METACORSI_CONFIRMED_FAILURE_EVIDENCE\npytest failed after edit",
        has_live_evidence=True,
        explicit_counterevidence=True,
    )
    assert step4.gate == 0
    assert "[SPLIT-ATTRACTOR V25-LENIENT DIAGNOSTIC RETRACTION]" in prompt4


def test_v25_lenient_on_frozen_k29_blocks_lexical_opens_and_downweights_diagnostic_prior():
    k29_root = (
        Path(__file__).resolve().parents[1]
        / "knowledge"
        / "releases"
        / "k29_cls_nearmiss3"
        / "ltm"
    )
    if not (k29_root / "CURRENT.json").exists():
        return
    ltm = IndexedLTM.load(k29_root, expected_version=29)

    # Routine lexical browsing with overlapping words must stay closed
    _, lex_groundings = ltm.ground(
        task_id="heldout-clack-autocomplete__trial",
        task_text="fix async autocomplete prompt lifecycle cancellation",
        repository_evidence="cat src/prompts/autocomplete.ts\nasync lifecycle state propagate scope types command",
        policy="split_attractor_v25_lenient",
    )
    assert lex_groundings == ()

    # Confirmed failure opens with downweighted diagnostic prior
    _, diag_groundings = ltm.ground(
        task_id="heldout-clack-autocomplete__trial",
        task_text="fix async autocomplete prompt lifecycle cancellation",
        repository_evidence=(
            "METACORSI_CONFIRMED_FAILURE_EVIDENCE\n"
            "src/prompts/autocomplete.ts: async task lifecycle snapshot state propagation failed on cancel"
        ),
        policy="split_attractor_v25_lenient",
    )
    assert len(diag_groundings) == 1
    g = diag_groundings[0]
    assert float(g.bindings["abstract_residual_weight"]) <= 0.28
    assert float(g.bindings["local_episode_weight"]) >= 0.72
    assert g.bindings["authority"] == "DIAGNOSTIC_HYPOTHESIS"
    assert g.materialization_protocol == ()


def test_v26_preserves_pure_v25_deepswe_strictness_and_retraction_hygiene(tmp_path: Path, monkeypatch):
    """Regression guard: multi-bench V26 additions must not loosen DeepSWE gating."""
    from metacorsi.knowledge.domain_profiles import extract_error_signature
    from metacorsi.knowledge.split_attractor import DiagnosticStateBuffer

    # 1. Line-number shifts must normalize identically so stagnation erasure is not delayed
    sig_a = extract_error_signature('File "src/foo.py", line 42\nsrc/foo.py:42: AssertionError: expected 1 got 2')
    sig_b = extract_error_signature('File "src/foo.py", line 49\nsrc/foo.py:49: AssertionError: expected 1 got 2')
    assert sig_a == sig_b and "<line>" in sig_a

    # 2. DeepSWE retains 2-step stagnation threshold even under 42-step horizon
    monkeypatch.setenv("METACORSI_LTM_POLICY", "split_attractor_v25_lenient")
    ltm_local = _build_multi_schema_ltm()
    store_path = tmp_path / "current.json"
    VersionedKnowledgeStore(tuple(r.atom for r in ltm_local.records.values()), version=30).save_active(store_path)
    ltm_local.commit(tmp_path / "ltm")
    brain_swe = MetaCoRSIBrain(knowledge_path=store_path, max_steps=42)
    assert brain_swe.split_attractor.stagnation_threshold == 2

    # 3. DiagnosticStateBuffer expires stale anchor after TTL=2 non-failing steps and clears on erasure
    buf = DiagnosticStateBuffer(max_recent=2, anchor_ttl=2)
    buf.record("METACORSI_CONFIRMED_FAILURE_EVIDENCE\nAssertionError: mismatch", is_diagnostic_failure=True)
    buf.record("cat a.py", is_diagnostic_failure=False)
    buf.record("cat b.py", is_diagnostic_failure=False)
    assert "METACORSI_UNRESOLVED_FAILURE_ANCHOR" in buf.render_window()
    buf.record("cat c.py", is_diagnostic_failure=False)
    assert "METACORSI_UNRESOLVED_FAILURE_ANCHOR" not in buf.render_window()

    buf.record("METACORSI_CONFIRMED_FAILURE_EVIDENCE\nAssertionError: mismatch", is_diagnostic_failure=True)
    buf.clear_anchor(clear_recent=True)
    assert buf.render_window() == ""

    # 4. Frozen k29: 7 common DeepSWE error logs (None/null/handler/legacy/build/escape/1-cue)
    # must stay closed (0/7), matching pure V25-Lenient (8d659a0).
    k29_root = Path(__file__).resolve().parents[1] / "knowledge" / "releases" / "k29_cls_nearmiss3" / "ltm"
    if not (k29_root / "CURRENT.json").exists():
        return
    k29 = IndexedLTM.load(k29_root, expected_version=29)
    noisy_cases = (
        ("sqlfmt-create-table-ddl-formatting__t1", "format create table ddl statements",
         "METACORSI_CONFIRMED_FAILURE_EVIDENCE\nsrc/sqlfmt/formatter.py:118\nAssertionError: expected check (price > 0) got None"),
        ("obsidian-linter-auto-table-of-contents__t1", "auto table of contents marker handling",
         "METACORSI_CONFIRMED_FAILURE_EVIDENCE\nsrc/rules/auto-toc.ts:88\nTypeError: Cannot read properties of null (reading 'handler')"),
        ("bandit-structured-nosec-directives__t1", "structured nosec-begin and nosec-end directives",
         "METACORSI_CONFIRMED_FAILURE_EVIDENCE\nbandit/core/manager.py:210\nAssertionError: legacy constraint failed for statement"),
        ("anko-typed-variable-bindings__t1", "typed variable bindings parser and vm",
         "vm/vm.go:95\nTypeError: parser expected int64 got string in boundary check"),
        ("participle-grammar-conflict-analysis__t1", "grammar conflict analysis formatting",
         "METACORSI_CONFIRMED_FAILURE_EVIDENCE\nconflict.go:40\nFAIL: build compile failed on String() output"),
        ("python-statemachine-state-data-scoping__t1", "state data scoping in statemachine",
         "statemachine/state.py:55\nRuntimeError: session inherit context lost for parser"),
        ("pest-character-class-coalescing__t1", "character class coalescing in pest parser",
         "METACORSI_CONFIRMED_FAILURE_EVIDENCE\nmeta/src/optimizer/mod.rs:80\nFAILED: escape sequence mismatch in error message"),
    )
    for tid, q, ev in noisy_cases:
        _, g = k29.ground(
            task_id=tid,
            task_text=q,
            repository_evidence=ev,
            policy="split_attractor_v25_lenient",
        )
        assert g == (), f"DeepSWE regression: falsely opened on {tid}: {g}"
