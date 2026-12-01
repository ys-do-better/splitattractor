from __future__ import annotations

from metacorsi.brain import MetaCoRSIBrain
from metacorsi.knowledge.domain_profiles import (
    budget_stagnation_threshold,
    extract_error_signature,
    get_domain_profile,
    infer_benchmark_name,
)
from metacorsi.knowledge.grounding import GroundedKnowledgeGraph
from metacorsi.knowledge.indexed_ltm import (
    GroundingRecord,
    IndexedLTM,
    render_grounded_application,
    split_attractor_policy_flags,
)
from metacorsi.knowledge.split_attractor import (
    CandidateSignal,
    DiagnosticStateBuffer,
    SplitAttractorWM,
)
from metacorsi.knowledge.store import KnowledgeAtom, VersionedKnowledgeStore


def _build_multibench_ltm() -> IndexedLTM:
    atoms = (
        KnowledgeAtom(
            "deepswe.src-cache-1.pass.r.1",
            "R",
            "cache state must propagate across recursive scope boundary",
            "deepswe",
            1.0,
            ("cache", "state", "propagate", "recursive", "scope"),
        ),
        KnowledgeAtom(
            "deepswe.src-cache-2.pass.f.1",
            "F",
            "forward recursive cache state handle across nested scope",
            "deepswe",
            1.0,
            ("cache", "state", "propagate", "recursive", "scope"),
        ),
        KnowledgeAtom(
            "appworld.src-page-1.pass.r.1",
            "R",
            "paginated API responses truncate records unless cursor or offset loop fetches every page",
            "appworld",
            1.0,
            ("pagination", "page", "offset", "cursor", "truncated", "spotify", "playlist"),
        ),
        KnowledgeAtom(
            "appworld.src-page-2.pass.s.1",
            "S",
            "verify pagination completeness until remaining cursor records equal zero",
            "appworld",
            1.0,
            ("pagination", "page", "offset", "cursor", "truncated", "spotify", "playlist"),
        ),
        KnowledgeAtom(
            "hotpotqa.src-bridge-1.pass.r.1",
            "R",
            "resolve intermediate bridge entity first when passages show ambiguous or conflicting evidence",
            "hotpotqa",
            1.0,
            ("bridge", "entity", "ambiguous", "disambiguate", "intermediate", "hop"),
        ),
        KnowledgeAtom(
            "hotpotqa.src-bridge-2.pass.s.1",
            "S",
            "verify bridge entity link across both passages before answering",
            "hotpotqa",
            1.0,
            ("bridge", "entity", "ambiguous", "disambiguate", "intermediate", "hop"),
        ),
        KnowledgeAtom(
            "terminal_bench.src-perm-1.pass.r.1",
            "R",
            "permission denied on symlink path requires checking parent directory writable bits",
            "terminal_bench",
            1.0,
            ("permission", "denied", "symlink", "directory", "writable", "chmod"),
        ),
        KnowledgeAtom(
            "terminal_bench.src-perm-2.pass.s.1",
            "S",
            "verify directory permission bits and symlink target remain writable",
            "terminal_bench",
            1.0,
            ("permission", "denied", "symlink", "directory", "writable", "chmod"),
        ),
        KnowledgeAtom(
            "alfworld.src-unlock-1.pass.r.1",
            "R",
            "open closed receptacle precondition before taking or placing object",
            "alfworld",
            1.0,
            ("closed", "locked", "open", "precondition", "drawer", "cabinet"),
        ),
        KnowledgeAtom(
            "alfworld.src-unlock-2.pass.s.1",
            "S",
            "verify receptacle is open before state transform",
            "alfworld",
            1.0,
            ("closed", "locked", "open", "precondition", "drawer", "cabinet"),
        ),
    )
    return IndexedLTM.build(
        atoms=atoms,
        version=50,
        parent=49,
        graph=GroundedKnowledgeGraph(),
    )


def test_domain_profiles_detect_per_benchmark_diagnostics_and_symbols():
    assert infer_benchmark_name("appworld:spotify_01") == "appworld"
    assert infer_benchmark_name("terminal-bench:nginx_tls") == "terminal_bench"
    assert infer_benchmark_name("hotpotqa/q_42") == "hotpotqa"

    app_p = get_domain_profile("appworld")
    assert app_p.has_diagnostic_evidence("APIError status_code=400: invalid parameter")
    assert not app_p.has_diagnostic_evidence("apis.spotify.show_playlist() -> 200 OK")
    assert "spotify.show_playlist" in app_p.extract_symbols(
        "Failed calling apis.spotify.show_playlist with pagination offset"
    )

    qa_p = get_domain_profile("hotpotqa")
    assert qa_p.has_diagnostic_evidence("conflicting evidence for ambiguous entity \"Alpha\"")
    assert not qa_p.has_diagnostic_evidence("Retrieved passage describing Alpha.")
    assert "Alpha" in qa_p.extract_symbols('ambiguous entity "Alpha" needs disambiguation')

    term_p = get_domain_profile("terminal_bench")
    assert term_p.has_diagnostic_evidence("rc=1\n/usr/bin/run.sh: Permission denied")
    assert not term_p.has_diagnostic_evidence("$ ls -la /srv/app\nREADME.md")
    assert "/srv/app/run.sh" in term_p.extract_symbols("Permission denied: /srv/app/run.sh")


def test_multibench_v25_lenient_opens_on_domain_diagnostics_not_lexical_overlap():
    ltm = _build_multibench_ltm()

    cases = (
        (
            "appworld",
            "appworld:heldout-spotify-sum",
            "sum durations of all songs in playlist",
            "API docs: apis.spotify.show_playlist supports page offset cursor pagination",
            "APIError status_code=400: pagination offset truncated at page 1 for apis.spotify.show_playlist (cursor remaining)",
            0.25,
        ),
        (
            "hotpotqa",
            "hotpotqa:heldout-bridge-q",
            "Which city is the birthplace of the director who founded the bridge studio?",
            'Snippet mentions "Studio Alpha" bridge entity in film history.',
            'Observation: ambiguous entity "Studio Alpha" has conflicting evidence; needs disambiguation on intermediate bridge hop.',
            0.16,
        ),
        (
            "terminal_bench",
            "terminal_bench:heldout-deploy",
            "fix deploy script symlink directory permissions",
            "Notes about chmod permission symlink directory writable.",
            "rc=1\n/srv/app/deploy.sh: Permission denied writing symlink in directory (not writable)",
            0.26,
        ),
        (
            "alfworld",
            "alfworld:heldout-heat-mug",
            "put a heated mug in cabinet 2",
            "You see drawer 1 and cabinet 2 in the kitchen.",
            "Nothing happens. You can't take mug 1 because drawer 1 is closed (precondition missing).",
            0.22,
        ),
    )

    for bench, tid, prose, lex_obs, diag_obs, max_res in cases:
        _, g_lex = ltm.ground(
            task_id=tid,
            task_text=prose,
            repository_evidence=lex_obs,
            policy="split_attractor_v25_lenient",
            benchmark=bench,
        )
        assert g_lex == (), f"{bench} falsely opened on lexical-only observation"

        _, g_diag = ltm.ground(
            task_id=tid,
            task_text=prose,
            repository_evidence=diag_obs,
            policy="split_attractor_v25_lenient",
            benchmark=bench,
        )
        assert len(g_diag) == 1, f"{bench} failed to open on genuine diagnostic evidence"
        rec = g_diag[0]
        assert rec.bindings["benchmark"] == bench
        assert rec.bindings["authority"] == "DIAGNOSTIC_HYPOTHESIS"
        assert float(rec.bindings["abstract_residual_weight"]) <= max_res
        assert rec.materialization_protocol == ()


def test_cross_benchmark_namespace_isolation_and_explicit_zero_shot_transfer():
    ltm = _build_multibench_ltm()
    swe_ev = (
        "METACORSI_CONFIRMED_FAILURE_EVIDENCE\n"
        "django/cache/backends.py: AssertionError cache state failed to propagate across recursive scope"
    )
    # Default: DeepSWE abstractions do NOT leak into swe_bench namespace
    _, isolated = ltm.ground(
        task_id="swe_bench:django-cache-99",
        task_text="fix recursive cache state propagation",
        repository_evidence=swe_ev,
        policy="split_attractor_v25_lenient",
        benchmark="swe_bench",
        allow_cross_benchmark=False,
    )
    assert isolated == ()

    # Explicit zero-shot transfer: validated DeepSWE abstraction is admitted & tagged
    _, transferred = ltm.ground(
        task_id="swe_bench:django-cache-99",
        task_text="fix recursive cache state propagation",
        repository_evidence=swe_ev,
        policy="split_attractor_v25_lenient",
        benchmark="swe_bench",
        allow_cross_benchmark=True,
    )
    assert len(transferred) == 1
    assert transferred[0].bindings["cross_benchmark_transfer"] == "true"
    assert transferred[0].bindings["source_benchmarks"] == "deepswe"


def test_v25_ablation_arms_isolate_each_mechanism():
    ltm = _build_multibench_ltm()
    lex_obs = "API docs: apis.spotify.show_playlist supports page offset cursor pagination"
    diag_obs = (
        "APIError status_code=400: pagination offset truncated at page 1 "
        "for apis.spotify.show_playlist (cursor remaining)"
    )

    # 1. local_only_v25 disables cross-task grounding even on confirmed diagnostic evidence
    _, g_local = ltm.ground(
        task_id="appworld:heldout-1",
        task_text="sum all playlist songs",
        repository_evidence=diag_obs,
        policy="local_only_v25",
        benchmark="appworld",
    )
    assert g_local == ()

    # 2. v25_ablate_no_diag_gate opens on lexical-only observation (unlike full V25-Lenient)
    _, g_no_diag = ltm.ground(
        task_id="appworld:heldout-1",
        task_text="sum all playlist songs",
        repository_evidence=lex_obs,
        policy="v25_ablate_no_diag_gate",
        benchmark="appworld",
    )
    assert len(g_no_diag) == 1

    # 3. v25_ablate_no_downweight keeps V24 high residual weight and imperative tone
    b_no_dw, g_no_dw = ltm.ground(
        task_id="appworld:heldout-1",
        task_text="sum all playlist songs",
        repository_evidence=diag_obs,
        policy="v25_ablate_no_downweight",
        benchmark="appworld",
    )
    assert len(g_no_dw) == 1
    assert float(g_no_dw[0].bindings["abstract_residual_weight"]) > 0.40
    assert g_no_dw[0].bindings["authority"] == "ROLE_BOUND_RESIDUAL"
    rendered_no_dw = render_grounded_application(b_no_dw, g_no_dw, "v25_ablate_no_downweight")
    assert "ROLE_BOUND_RESIDUAL" in rendered_no_dw

    # 4. v25_ablate_no_prefilter lets high-score unmatched noise block matched candidate
    flags_no_pf = split_attractor_policy_flags("v25_ablate_no_prefilter")
    assert flags_no_pf["use_prefilter"] is False
    wm_no_pf = SplitAttractorWM(
        mode=flags_no_pf["mode"],
        filter_matched_first=flags_no_pf["use_prefilter"],
        require_diagnostic_evidence=flags_no_pf["use_diag_gate"],
    )
    dummy_g = g_no_dw[0]
    noise = CandidateSignal("abs.noise", 0.90, 0.8, 0.0, 0.0, False, dummy_g)
    valid = CandidateSignal("abs.valid", 0.55, 0.7, 1.0, 0.8, True, dummy_g)
    res_no_pf = wm_no_pf.step((noise, valid), has_live_evidence=True, has_diagnostic_evidence=True)
    assert res_no_pf.gate == 0


def test_budget_normalized_stagnation_error_delta_and_gate_health_metrics():
    assert budget_stagnation_threshold(10) == 1
    assert budget_stagnation_threshold(24) == 2
    assert budget_stagnation_threshold(36) == 3
    assert budget_stagnation_threshold(50) == 4

    # DiagnosticStateBuffer preserves unresolved failure anchor across 2 routine file reads
    buf = DiagnosticStateBuffer(max_recent=2)
    buf.record("AssertionError: cache state missing in scope.py", is_diagnostic_failure=True)
    buf.record("$ cat README.md", is_diagnostic_failure=False)
    buf.record("$ git status --short", is_diagnostic_failure=False)
    window = buf.render_window()
    assert "METACORSI_UNRESOLVED_FAILURE_ANCHOR" in window
    assert "AssertionError: cache state missing" in window
    assert buf.active_error_signature == extract_error_signature(
        "AssertionError: cache state missing in scope.py"
    )

    # Once resolved, failure anchor is cleared
    buf.record("pytest: 12 passed", is_diagnostic_failure=False, resolved=True)
    assert "METACORSI_UNRESOLVED_FAILURE_ANCHOR" not in buf.render_window()

    # Gate health detects always_closed_warning when diagnostics arrive but gate never opens
    wm_closed = SplitAttractorWM(mode="lenient", max_steps=36)
    assert wm_closed.stagnation_threshold == 3
    dummy_g = GroundingRecord("g1", "a1", "t", "r", "c", "d", (), {}, ())
    unmatched = (CandidateSignal("a1", 0.20, 0.1, 0.0, 0.0, False, dummy_g),)
    for _ in range(3):
        wm_closed.step(unmatched, has_live_evidence=True, has_diagnostic_evidence=True)
    m = wm_closed.metrics()
    assert m["gate_open_rate"] == 0.0
    assert m["gate_health_status"] == "always_closed_warning"
    assert m["diagnostic_evidence_steps"] == 3


def test_brain_passes_benchmark_profile_and_stagnation_budget(tmp_path, monkeypatch):
    monkeypatch.setenv("METACORSI_LTM_POLICY", "split_attractor_v25_lenient")
    ltm = _build_multibench_ltm()
    store_path = tmp_path / "current.json"
    VersionedKnowledgeStore(tuple(r.atom for r in ltm.records.values()), version=50).save_active(
        store_path
    )
    ltm.commit(tmp_path / "ltm")

    brain = MetaCoRSIBrain(knowledge_path=store_path, benchmark="hotpotqa", max_steps=6)
    assert brain.split_attractor.mode == "lenient"
    assert brain.split_attractor.stagnation_threshold == 1

    _, step0 = brain.step_working_memory(
        "Which city is the birthplace of the director who founded the bridge studio?",
        task_id="hotpotqa:q_99",
        repository_evidence="",
        has_live_evidence=False,
    )
    assert step0.gate == 0

    prompt1, step1 = brain.step_working_memory(
        "Which city is the birthplace of the director who founded the bridge studio?",
        task_id="hotpotqa:q_99",
        repository_evidence='ambiguous entity "Studio Alpha" has conflicting evidence; needs disambiguation on bridge hop',
        has_live_evidence=True,
    )
    assert step1.gate == 1
    assert "DIAGNOSTIC HYPOTHESIS" in prompt1
    assert float(step1.active_grounding.bindings["abstract_residual_weight"]) <= 0.16
