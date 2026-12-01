#!/usr/bin/env python3
"""Multi-Benchmark V25-Lenient Ablation & Gate-Health Audit.

Evaluates 6 policy arms across 5 distinct benchmark families:
- deepswe (code)
- terminal_bench (terminal / OS / CLI)
- appworld (multi-app tool / REST API)
- hotpotqa (multi-hop QA / search)
- alfworld (interactive exploration)
plus zero-shot cross-benchmark isolation/transfer (deepswe -> swe_bench).

Arms:
1. split_attractor_v24          (V24 baseline)
2. local_only_v25               (No-Cross-Task ablation)
3. v25_ablate_no_diag_gate      (Pre-filter + Downweight, no diagnostic gate)
4. v25_ablate_no_prefilter      (Diagnostic gate + Downweight, no matched-first pre-filter)
5. v25_ablate_no_downweight     (Diagnostic gate + Pre-filter, V24 weights/tone)
6. split_attractor_v25_lenient  (Full V25-Lenient)
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from metacorsi.knowledge.grounding import GroundedKnowledgeGraph
from metacorsi.knowledge.indexed_ltm import IndexedLTM, split_attractor_policy_flags
from metacorsi.knowledge.split_attractor import DiagnosticStateBuffer, SplitAttractorWM
from metacorsi.knowledge.store import KnowledgeAtom

ARMS = (
    "split_attractor_v24",
    "local_only_v25",
    "v25_ablate_no_diag_gate",
    "v25_ablate_no_prefilter",
    "v25_ablate_no_downweight",
    "split_attractor_v25_lenient",
)


def _build_multibench_ltm() -> IndexedLTM:
    """Build a multi-namespace LTM spanning 5 benchmark families."""
    atoms = (
        # --- DeepSWE (code) ---
        KnowledgeAtom(
            "deepswe.src-cache-1.pass.r.1",
            "R",
            "cache state must propagate across recursive scope boundaries without silent reset",
            "deepswe",
            1.0,
            ("cache", "state", "propagate", "recursive", "scope"),
        ),
        KnowledgeAtom(
            "deepswe.src-cache-2.pass.f.1",
            "F",
            "forward recursive cache state handle through nested scope boundary",
            "deepswe",
            1.0,
            ("cache", "state", "propagate", "recursive", "scope"),
        ),
        # --- Terminal-Bench (terminal / OS) ---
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
            "verify directory permission bits and symlink target stay writable after chmod",
            "terminal_bench",
            1.0,
            ("permission", "denied", "symlink", "directory", "writable", "chmod"),
        ),
        # --- AppWorld (tool / REST API) ---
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
            "verify pagination completeness by checking offset cursor until remaining records equal zero",
            "appworld",
            1.0,
            ("pagination", "page", "offset", "cursor", "truncated", "spotify", "playlist"),
        ),
        # --- HotpotQA (QA / multi-hop retrieval) ---
        KnowledgeAtom(
            "hotpotqa.src-bridge-1.pass.r.1",
            "R",
            "when initial search returns contradictory or ambiguous entity evidence, resolve the intermediate bridge entity first",
            "hotpotqa",
            1.0,
            ("bridge", "entity", "ambiguous", "disambiguate", "intermediate", "hop"),
        ),
        KnowledgeAtom(
            "hotpotqa.src-bridge-2.pass.s.1",
            "S",
            "confirm bridge entity link across both passages before answering multi-hop comparison",
            "hotpotqa",
            1.0,
            ("bridge", "entity", "ambiguous", "disambiguate", "intermediate", "hop"),
        ),
        # --- ALFWorld (interactive environment) ---
        KnowledgeAtom(
            "alfworld.src-unlock-1.pass.r.1",
            "R",
            "when taking or placing fails because receptacle is closed or locked, open precondition first",
            "alfworld",
            1.0,
            ("closed", "locked", "open", "precondition", "drawer", "cabinet", "take"),
        ),
        KnowledgeAtom(
            "alfworld.src-unlock-2.pass.s.1",
            "S",
            "verify receptacle is open and inventory holds target object before state transform",
            "alfworld",
            1.0,
            ("closed", "locked", "open", "precondition", "drawer", "cabinet", "take"),
        ),
    )
    return IndexedLTM.build(
        atoms=atoms,
        version=50,
        parent=49,
        graph=GroundedKnowledgeGraph(),
    )


SCENARIOS: tuple[dict[str, Any], ...] = (
    {
        "benchmark": "deepswe",
        "task_id": "deepswe:heldout-cache-scope",
        "task_text": "fix recursive cache state propagation across nested scope",
        "lexical_only": "$ cat src/cache/scope.py\n# cache state propagate recursive scope helper\n",
        "diagnostic": (
            "METACORSI_CONFIRMED_FAILURE_EVIDENCE\n"
            "File src/cache/scope.py, in def eval_nested\n"
            "AssertionError: cache state failed to propagate across recursive scope"
        ),
        "routine_follow": "$ git status --short\nM src/cache/scope.py",
        "max_steps": 24,
    },
    {
        "benchmark": "terminal_bench",
        "task_id": "terminal_bench:heldout-service-symlink",
        "task_text": "repair service deployment script directory symlink permissions",
        "lexical_only": "$ ls -la /srv/app\n# permission symlink directory writable chmod docs\n",
        "diagnostic": (
            "rc=1\n"
            "/usr/local/bin/deploy.sh: Permission denied while writing symlink in /srv/app/data directory (not writable)"
        ),
        "routine_follow": "$ pwd\n/srv/app",
        "max_steps": 24,
    },
    {
        "benchmark": "appworld",
        "task_id": "appworld:heldout-spotify-aggregate",
        "task_text": "compute total duration of all songs in user spotify playlist",
        "lexical_only": "# reading API docs: apis.spotify.show_playlist supports page offset cursor pagination\n",
        "diagnostic": (
            "APIError status_code=400: pagination offset truncated at page 1 for apis.spotify.show_playlist "
            "(remaining cursor records omitted)"
        ),
        "routine_follow": "apis.spotify.show_profile() -> 200 OK",
        "max_steps": 20,
    },
    {
        "benchmark": "hotpotqa",
        "task_id": "hotpotqa:heldout-director-birthplace",
        "task_text": "Which city is the birthplace of the director who founded the bridge studio?",
        "lexical_only": "Search snippet: \"Studio Alpha\" is an entity mentioned in film history bridge notes.",
        "diagnostic": (
            "Observation: ambiguous entity \"Studio Alpha\" has conflicting evidence across passages; "
            "needs disambiguation on intermediate bridge hop before answering."
        ),
        "routine_follow": "Inspecting secondary passage metadata.",
        "max_steps": 6,
    },
    {
        "benchmark": "alfworld",
        "task_id": "alfworld:heldout-heat-mug",
        "task_text": "put a heated mug in cabinet 2",
        "lexical_only": "You see cabinet 2, drawer 1, and microwave 1 in the kitchen.",
        "diagnostic": (
            "Nothing happens. You can't take mug 1 because drawer 1 is closed (precondition missing)."
        ),
        "routine_follow": "You look around the kitchen.",
        "max_steps": 15,
    },
)


def run_multibench_audit() -> dict[str, Any]:
    ltm = _build_multibench_ltm()
    report: dict[str, Any] = {"by_benchmark": {}, "arm_summary": {}}

    arm_totals: dict[str, dict[str, Any]] = {
        arm: {
            "lexical_false_opens": 0,
            "diagnostic_hits": 0,
            "total_scenarios": len(SCENARIOS),
            "residual_weights": [],
            "diagnostic_tone_hits": 0,
            "healthy_gates": 0,
        }
        for arm in ARMS
    }

    for sc in SCENARIOS:
        bench = sc["benchmark"]
        bench_results: dict[str, Any] = {}
        for arm in ARMS:
            flags = split_attractor_policy_flags(arm)
            wm = SplitAttractorWM(
                mode=flags["mode"],
                max_steps=sc["max_steps"],
                filter_matched_first=flags["use_prefilter"],
                require_diagnostic_evidence=flags["use_diag_gate"],
            )
            buf = DiagnosticStateBuffer(max_recent=2)

            # Step 0: closed
            _, sig0, pfg0 = ltm.score_candidates(
                task_id=sc["task_id"],
                task_text=sc["task_text"],
                repository_evidence="",
                policy=arm,
                benchmark=bench,
            )
            wm.step(
                sig0,
                has_live_evidence=False,
                has_diagnostic_evidence=pfg0.get("has_diagnostic_evidence"),
                pfg_summary=pfg0,
            )

            # Step 1: lexical-only observation (must NOT open)
            buf.record(sc["lexical_only"], is_diagnostic_failure=False)
            _, sig1, pfg1 = ltm.score_candidates(
                task_id=sc["task_id"],
                task_text=sc["task_text"],
                repository_evidence=buf.render_window(),
                policy=arm,
                benchmark=bench,
            )
            res1 = wm.step(
                sig1,
                has_live_evidence=True,
                has_diagnostic_evidence=pfg1.get("has_diagnostic_evidence"),
                pfg_summary=pfg1,
            )
            lexical_false_open = res1.gate == 1

            # Step 2: real domain diagnostic failure arrives
            buf.record(sc["diagnostic"], is_diagnostic_failure=True)
            _, sig2, pfg2 = ltm.score_candidates(
                task_id=sc["task_id"],
                task_text=sc["task_text"],
                repository_evidence=buf.render_window(),
                policy=arm,
                benchmark=bench,
            )
            res2 = wm.step(
                sig2,
                has_live_evidence=True,
                has_diagnostic_evidence=pfg2.get("has_diagnostic_evidence"),
                error_signature=pfg2.get("error_signature"),
                pfg_summary=pfg2,
            )
            diagnostic_hit = res2.gate == 1 and res2.active_grounding is not None

            # Step 3: routine follow-up inspection (DiagnosticStateBuffer + recurrent coupling)
            buf.record(sc["routine_follow"], is_diagnostic_failure=False)
            _, sig3, pfg3 = ltm.score_candidates(
                task_id=sc["task_id"],
                task_text=sc["task_text"],
                repository_evidence=buf.render_window(),
                policy=arm,
                benchmark=bench,
            )
            wm.step(
                sig3,
                has_live_evidence=True,
                has_diagnostic_evidence=pfg3.get("has_diagnostic_evidence"),
                ordinary_command_failure=True,
                pfg_summary=pfg3,
            )

            m = wm.metrics()
            res_w = (
                float(res2.active_grounding.bindings["abstract_residual_weight"])
                if res2.active_grounding is not None
                else None
            )
            diag_tone = (
                res2.active_grounding.bindings.get("authority") == "DIAGNOSTIC_HYPOTHESIS"
                if res2.active_grounding is not None
                else False
            )

            bench_results[arm] = {
                "lexical_false_open": lexical_false_open,
                "diagnostic_hit": diagnostic_hit,
                "residual_weight": res_w,
                "diagnostic_tone": diag_tone,
                "gate_open_rate": m["gate_open_rate"],
                "gate_health_status": m["gate_health_status"],
                "stagnation_threshold": m["stagnation_threshold"],
            }

            if lexical_false_open:
                arm_totals[arm]["lexical_false_opens"] += 1
            if diagnostic_hit:
                arm_totals[arm]["diagnostic_hits"] += 1
            if res_w is not None:
                arm_totals[arm]["residual_weights"].append(res_w)
            if diag_tone:
                arm_totals[arm]["diagnostic_tone_hits"] += 1
            if m["gate_health_status"] == "healthy":
                arm_totals[arm]["healthy_gates"] += 1

        report["by_benchmark"][bench] = bench_results

    for arm, agg in arm_totals.items():
        rw = agg["residual_weights"]
        report["arm_summary"][arm] = {
            "lexical_false_opens": f"{agg['lexical_false_opens']}/{agg['total_scenarios']}",
            "diagnostic_hits": f"{agg['diagnostic_hits']}/{agg['total_scenarios']}",
            "mean_residual_weight": round(sum(rw) / len(rw), 4) if rw else None,
            "diagnostic_tone_rate": (
                round(agg["diagnostic_tone_hits"] / len(rw), 4) if rw else 0.0
            ),
            "healthy_gate_benchmarks": f"{agg['healthy_gates']}/{agg['total_scenarios']}",
        }

    # Zero-shot cross-benchmark namespace isolation check: DeepSWE -> SWE-bench
    swe_ev = (
        "METACORSI_CONFIRMED_FAILURE_EVIDENCE\n"
        "django/cache/backends.py: AssertionError cache state failed to propagate across recursive scope"
    )
    _, blocked_g = ltm.ground(
        task_id="swe_bench:django-cache-1234",
        task_text="fix recursive cache state propagation",
        repository_evidence=swe_ev,
        policy="split_attractor_v25_lenient",
        benchmark="swe_bench",
        allow_cross_benchmark=False,
    )
    _, transfer_g = ltm.ground(
        task_id="swe_bench:django-cache-1234",
        task_text="fix recursive cache state propagation",
        repository_evidence=swe_ev,
        policy="split_attractor_v25_lenient",
        benchmark="swe_bench",
        allow_cross_benchmark=True,
    )
    report["cross_benchmark_zero_shot_check"] = {
        "isolated_by_default": len(blocked_g) == 0,
        "explicit_transfer_admitted": len(transfer_g) == 1,
        "transfer_tagged_cross_benchmark": (
            transfer_g[0].bindings.get("cross_benchmark_transfer") == "true"
            if transfer_g
            else False
        ),
        "transfer_residual_weight": (
            float(transfer_g[0].bindings["abstract_residual_weight"])
            if transfer_g
            else None
        ),
    }
    return report


def main() -> None:
    report = run_multibench_audit()
    out_path = ROOT.parent / "V25_MULTIBENCH_ABLATION_AUDIT.json"
    out_path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
