from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable, Literal

from ..io import atomic_json
from ..rca.evolution import EvolutionDiagnosis, diagnose_verified_outcome
from ..reflection import reflect_outcome
from .bcp import (
    BCPState,
    apply_bcmp_update,
    compute_local_credits,
    run_counterfactual_replay_learning,
)
from .domain_profiles import get_domain_profile, normalize_benchmark_name
from .grounding import (GroundedKnowledgeGraph, abstraction_atom,
                        capability_family)
from .indexed_ltm import GroundingRecord, IndexedLTM, _profile_capability_family
from .store import KnowledgeAtom, VersionedKnowledgeStore, knowledge_tags


@dataclass(frozen=True)
class VerifiedEpisode:
    task: str
    reward: float
    f2p_passed: int
    f2p_total: int
    p2p_passed: int
    p2p_total: int
    final_analysis: str
    patch: str
    source: str
    failed_tests: tuple[str, ...] = ()
    steps: int = 0
    protocol_retries: int = 0
    observed_at: float = 0.0
    groundings: tuple[dict, ...] = ()
    grounding_history: tuple[dict, ...] = ()
    execution_trace: str = ""
    implementation_blueprint: str = ""
    benchmark: str = "deepswe"


def _failed_tests(trial: Path) -> tuple[str, ...]:
    path = trial / "verifier" / "ctrf.json"
    try:
        report = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return ()
    tests = (report.get("results") or {}).get("tests") or ()
    failures = []
    for item in tests:
        if item.get("status") in {"passed", "skipped"}:
            continue
        name = str(item.get("name") or "unnamed verifier failure")
        message = str(item.get("message") or "")
        failures.append(_compact(f"{name} :: {message}", 520))
    return tuple(failures[:24])


def _compact(text: str, limit: int = 700) -> str:
    return re.sub(r"\s+", " ", text).strip()[:limit]


def _execution_trace(history: list[dict]) -> str:
    """Keep a semantic recipe from a successful episode, never executable patch text.

    Final analyses are often only a generic completion sentence.  The useful
    self-generated experience lives in the intermediate observations: which
    contract was inspected, which implementation boundary was changed, and
    which focused checks became green.  Persist those decisions as an episodic
    trace while deliberately excluding shell commands and source hunks.
    """
    selected: list[str] = []
    seen: set[str] = set()
    administrative = (
        "git status", "worktree clean", "commit failed", "set repo-local",
        "create feature branch", "confirm worktree", "commit the feature",
    )
    for item in history:
        analysis = _compact(str(item.get("analysis") or ""), 320)
        if not analysis or analysis.lower() in seen:
            continue
        if any(marker in analysis.lower() for marker in administrative):
            continue
        # Retain decisions backed by an executed command or an explicit final
        # completion.  This is an experience summary, not a speculative chain.
        codes = item.get("return_codes") or ()
        if codes and not any(code == 0 for code in codes):
            continue
        if not codes and not item.get("completion"):
            continue
        seen.add(analysis.lower())
        selected.append(analysis)
    return _compact(" -> ".join(selected[-6:]), 1500)


def _patch_blueprint(patch: str) -> str:
    """Distil structural implementation knowledge without retaining patch text."""
    files: list[str] = []
    symbols: list[str] = []
    cases: list[str] = []
    sites: list[str] = []

    def add(target: list[str], value: str, limit: int) -> None:
        value = re.sub(r"\s+", " ", value).strip(" :{(")
        if value and value not in target and len(target) < limit:
            target.append(value)

    declaration_patterns = (
        r"^(?:export\s+)?(?:async\s+)?(?:function|class|interface|type)\s+([A-Za-z_$][\w$]*)",
        r"^(?:func\s+(?:\([^)]*\)\s*)?|def\s+|class\s+)([A-Za-z_][\w]*)",
        r"^(?:public\s+|private\s+|protected\s+|static\s+|async\s+)*([A-Za-z_$][\w$]*)\s*\([^)]*\)\s*\{?$",
    )
    case_pattern = re.compile(r"\b(?:box|comp|def|register|route)\(\s*['\"]([^'\"]+)['\"]")
    for raw in patch.splitlines():
        if raw.startswith("+++ b/"):
            add(files, raw[6:], 12)
            continue
        if raw.startswith("@@"):
            match = re.match(r"@@[^@]*@@\s*(.*)", raw)
            if match:
                add(sites, match.group(1), 12)
            continue
        if not raw.startswith("+") or raw.startswith("+++"):
            continue
        line = raw[1:].strip()
        for pattern in declaration_patterns:
            match = re.match(pattern, line)
            if match:
                add(symbols, match.group(1), 28)
                break
        match = case_pattern.search(line)
        if match:
            add(cases, match.group(1), 32)
        for route in re.findall(r"['\"](/[^'\"]{1,80})['\"]", line):
            add(cases, route, 32)
    parts = []
    if files:
        parts.append("files=" + ", ".join(files))
    if sites:
        parts.append("change-sites=" + ", ".join(sites))
    if symbols:
        parts.append("symbols=" + ", ".join(symbols))
    if cases:
        parts.append("contract-cases=" + ", ".join(cases))
    return _compact("; ".join(parts), 1800)


def _episode(result_path: Path) -> VerifiedEpisode | None:
    try:
        result = json.loads(result_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    task = str(result.get("task_name") or "")
    rewards = (result.get("verifier_result") or {}).get("rewards") or {}
    reward = rewards.get("reward")
    if not task.startswith("datacurve/") or not isinstance(reward, (int, float)):
        return None
    trial = result_path.parent
    bridge_path = trial / "agent" / "dsh_bridge.json"
    bridge = {}
    if bridge_path.exists():
        try:
            bridge = json.loads(bridge_path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            pass
    history = bridge.get("history") or []
    final_analysis = next((str(item.get("analysis") or "") for item in reversed(history)
                           if item.get("analysis")), "")
    patch_path = trial / "artifacts" / "logs" / "artifacts" / "model.patch"
    patch = patch_path.read_text(encoding="utf-8", errors="replace") if patch_path.exists() else ""
    raw_path = trial / "agent" / "dsh_raw.jsonl"
    raw_calls = 0
    if raw_path.exists():
        raw_calls = sum(1 for line in raw_path.read_text(encoding="utf-8", errors="replace").splitlines()
                        if line.strip())
    return VerifiedEpisode(
        task.removeprefix("datacurve/"), float(reward),
        int(rewards.get("f2p_passed") or 0), int(rewards.get("f2p_total") or 0),
        int(rewards.get("p2p_passed") or 0), int(rewards.get("p2p_total") or 0),
        _compact(final_analysis), patch, str(trial), _failed_tests(trial), len(history),
        max(0, raw_calls - len(history)), result_path.stat().st_mtime,
        tuple(item for item in (bridge.get("grounding") or ()) if isinstance(item, dict)),
        tuple(item for item in (bridge.get("grounding_history") or ()) if isinstance(item, dict)),
        _execution_trace(history),
        _patch_blueprint(patch),
    )


def collect_episodes(roots: Iterable[Path]) -> tuple[VerifiedEpisode, ...]:
    by_task: dict[str, VerifiedEpisode] = {}
    for root in roots:
        for result_path in root.rglob("result.json"):
            episode = _episode(result_path)
            if episode is None:
                continue
            previous = by_task.get(episode.task)
            episode_key = (episode.reward,
                           episode.f2p_passed / max(1, episode.f2p_total),
                           episode.p2p_passed / max(1, episode.p2p_total),
                           bool(episode.patch), episode.observed_at)
            previous_key = ((previous.reward,
                             previous.f2p_passed / max(1, previous.f2p_total),
                             previous.p2p_passed / max(1, previous.p2p_total),
                             bool(previous.patch), previous.observed_at)
                            if previous is not None else None)
            if previous is None or episode_key > previous_key:
                by_task[episode.task] = episode
    return tuple(by_task[key] for key in sorted(by_task))


def _changed_files(patch: str) -> tuple[str, ...]:
    return tuple(dict.fromkeys(re.findall(r"^\+\+\+ b/(.+)$", patch, re.M)))[:12]


def _atom_id(
    task: str,
    kind: str,
    outcome: str,
    content: str,
    benchmark: str = "deepswe",
) -> str:
    bench = normalize_benchmark_name(benchmark) or "deepswe"
    safe_task = re.sub(r"\s+", "-", task.strip()) if bench != "deepswe" else task
    digest = hashlib.sha256(f"{task}|{kind}|{outcome}|{content}".encode()).hexdigest()[:12]
    return f"{bench}.{safe_task}.{outcome}.{kind.lower()}.{digest}"


def diagnose_episode(ep: VerifiedEpisode) -> EvolutionDiagnosis:
    return diagnose_verified_outcome(
        reward=ep.reward, f2p_passed=ep.f2p_passed, f2p_total=ep.f2p_total,
        p2p_passed=ep.p2p_passed, p2p_total=ep.p2p_total, patch=ep.patch,
        steps=ep.steps, failed_tests=ep.failed_tests,
        protocol_retries=ep.protocol_retries,
    )


def distill_episode(ep: VerifiedEpisode) -> tuple[KnowledgeAtom, ...]:
    bench = normalize_benchmark_name(ep.benchmark) or "deepswe"
    outcome = "pass" if ep.reward >= 1 else "fail"
    files = _changed_files(ep.patch)
    if bench != "deepswe":
        tag_text = " ".join(
            (
                bench,
                ep.task,
                ep.final_analysis,
                ep.execution_trace,
                ep.implementation_blueprint,
                " ".join(files),
                " ".join(ep.failed_tests[:3]),
            )
        )
        tags = tuple(dict.fromkeys((bench, *knowledge_tags(tag_text)[:31])))
        provenance = f"{bench} verifier:{ep.task}"
        diagnosis = diagnose_episode(ep)
        failures = "; ".join(ep.failed_tests[:3]) or "no named verifier failure"
        trace = ep.execution_trace or ep.final_analysis
        blueprint = ep.implementation_blueprint or (
            f"files={', '.join(files)}" if files else f"benchmark={bench}"
        )
        atoms: list[KnowledgeAtom] = []
        perception = _compact(
            f"For {bench} task {ep.task}, inspect task contract, diagnostic signals, "
            f"and verification boundary before closing. Outcome: reward={ep.reward:g}, "
            f"root={diagnosis.root_kind}, evidence={failures}.",
            700,
        )
        atoms.append(
            KnowledgeAtom(
                _atom_id(ep.task, "P", outcome, perception, benchmark=bench),
                "P",
                perception,
                provenance,
                1.0 if ep.reward >= 1 else 0.9,
                tags,
            )
        )
        if ep.reward >= 1:
            memory = _compact(
                f"Verified {bench} episode {ep.task}: reward={ep.reward:g}, "
                f"steps={ep.steps}, blueprint={blueprint}.",
                700,
            )
            reasoning = _compact(
                f"Verified reasoning pattern for {bench} task {ep.task}: "
                f"Blueprint: {blueprint}. Verified trajectory: "
                f"{trace or 'inspect the contract, execute minimal actions, and verify outputs.'}",
                1500,
            )
            fix = _compact(
                f"Reusable verified procedure for {bench} task {ep.task}: "
                f"Blueprint: {blueprint}. Semantic execution trace: {trace}",
                1500,
            )
            safety = _compact(
                f"Promotion evidence for {bench} task {ep.task} requires independent "
                f"verifier score reward={ep.reward:g}; verify end-to-end state before closing.",
                700,
            )
            for kind, content, confidence in (
                ("M", memory, 1.0),
                ("R", reasoning, 0.95),
                ("F", fix, 1.0),
                ("S", safety, 1.0),
            ):
                atoms.append(
                    KnowledgeAtom(
                        _atom_id(ep.task, kind, outcome, content, benchmark=bench),
                        kind,
                        content,
                        provenance,
                        confidence,
                        tags,
                    )
                )
        else:
            negative_tags = tuple(
                dict.fromkeys((*tags, "negative-evidence", diagnosis.root_kind, diagnosis.root_stage))
            )
            reasoning = _compact(
                f"RCA for {bench} task {ep.task}: root={diagnosis.root_kind} at {diagnosis.root_stage} "
                f"(reward={ep.reward:g}). {diagnosis.explanation} Observed failures: {failures}",
                700,
            )
            recovery = _compact(
                f"RCA recovery policy for {bench} task {ep.task}: {diagnosis.recovery} "
                f"Prior trace: {trace}",
                700,
            )
            safety = _compact(
                f"RCA transition guard for {bench} task {ep.task}: {diagnosis.safety}",
                700,
            )
            for kind, content in (("R", reasoning), ("F", recovery), ("S", safety)):
                atoms.append(
                    KnowledgeAtom(
                        _atom_id(ep.task, kind, outcome, content, benchmark=bench),
                        kind,
                        content,
                        provenance,
                        diagnosis.confidence,
                        negative_tags,
                    )
                )
        return tuple(atoms)

    tag_text = " ".join((ep.task, ep.final_analysis, ep.implementation_blueprint, " ".join(files)))
    tags = knowledge_tags(tag_text)[:32]
    provenance = f"DeepSWE verifier:{ep.task}"
    f2p = f"{ep.f2p_passed}/{ep.f2p_total}"
    p2p = f"{ep.p2p_passed}/{ep.p2p_total}"
    atoms: list[KnowledgeAtom] = []
    diagnosis = diagnose_episode(ep)
    reflection = reflect_outcome(
        root_kind=diagnosis.root_kind, task=ep.task,
        f2p_passed=ep.f2p_passed, f2p_total=ep.f2p_total,
        p2p_passed=ep.p2p_passed, p2p_total=ep.p2p_total,
        failures=ep.failed_tests,
    )

    failures = "; ".join(ep.failed_tests[:3]) or "no named verifier counterexample"
    perception = (f"For {ep.task}, observe patch materialization, step budget, public integration, "
                  f"and verifier counterexamples before editing. Last evidence: F2P={f2p}, P2P={p2p}, "
                  f"root={diagnosis.root_kind}, examples={failures}. Reflected invariant: {reflection.invariant}")
    atoms.append(KnowledgeAtom(_atom_id(ep.task, "P", outcome, perception), "P", perception,
                               provenance, 1.0 if ep.reward == 1 else .9, tags))

    if ep.reward == 1:
        patch_digest = hashlib.sha256(ep.patch.encode()).hexdigest()[:16]
        memory = (f"Verified episode {ep.task}: F2P={f2p}, P2P={p2p}, "
                  f"patch={patch_digest}, changed_files={list(files)}.")
        trace = ep.execution_trace or ep.final_analysis
        blueprint = ep.implementation_blueprint or f"files={', '.join(files)}"
        reasoning = (f"Verified reasoning pattern for {ep.task}: "
                     f"Implementation blueprint: {blueprint}. Verified trajectory: "
                     f"{trace or 'derive the causal contract, implement it, and verify both new and old behavior.'}")
        fix = (f"Reusable verified repair pattern for {ep.task}: change {list(files) or ['the causal implementation site']}; "
               f"preserve the behaviors summarized by P2P={p2p}. Implementation blueprint: {blueprint}. "
               f"Semantic execution trace: {trace}")
        safety = (f"Promotion evidence for {ep.task} requires both complete new capability F2P={f2p} "
                  f"and retained behavior P2P={p2p}; do not accept self-judgment alone.")
        for kind, content, confidence in (("M", memory, 1.0), ("R", reasoning, .95),
                                          ("F", fix, 1.0), ("S", safety, 1.0)):
            content = _compact(content, 1500 if kind in {"R", "F"} else 700)
            atoms.append(KnowledgeAtom(_atom_id(ep.task, kind, outcome, content), kind,
                                       content, provenance, confidence, tags))
    else:
        negative_tags = tags + ("negative-evidence", diagnosis.root_kind, diagnosis.root_stage)
        reasoning = _compact(
            f"RCA for {ep.task}: root={diagnosis.root_kind} at {diagnosis.root_stage} "
            f"(confidence={diagnosis.confidence:.2f}). {diagnosis.explanation} "
            f"Counterexample invariant: {reflection.invariant}"
        )
        recovery = _compact(
            f"RCA recovery policy for {ep.task}: {diagnosis.recovery} Reflection strategy: "
            f"{reflection.next_strategy} Alternative hypotheses: {list(reflection.alternative_hypotheses)}"
        )
        safety = _compact(f"RCA transition guard for {ep.task}: {diagnosis.safety}")
        for kind, content in (("R", reasoning), ("F", recovery), ("S", safety)):
            atoms.append(KnowledgeAtom(_atom_id(ep.task, kind, outcome, content), kind,
                                       content, provenance, diagnosis.confidence, negative_tags))
    return tuple(atoms)


def _classify_step_grounding_credits(
    ep: VerifiedEpisode,
) -> list[tuple[dict, str, str]]:
    """Compute step-level credit status for every grounding activated in an episode.

    Prevents 'free-riding' where a schema that misled the agent and was retracted
    via reinhibitory_erase still receives positive credit because the agent later
    solved the task on its own.

    Returns a list of (raw_grounding_dict, status, credit_reason) tuples:
    - 'retracted': retracted mid-episode via reinhibitory_erase (negative credit even if reward == 1)
    - 'verified': latched and corroborated by post-latch progress or final latch in passing episode
    - 'weak_verified': latched in passing episode without observed post-latch corroboration
    - 'rejected': latched in failing episode without retraction
    Unactivated schemas (gate == 0 throughout) are excluded so they are never penalized.
    """
    dynamic_history = [
        row
        for row in ep.grounding_history
        if isinstance(row, dict) and ("transition" in row or "gate" in row)
    ]
    if not dynamic_history:
        # Backward-compatible fallback for static V23/V20/V21 episodes without step history.
        default_status = "verified" if ep.reward == 1 else "rejected"
        return [
            (raw, default_status, "episode_outcome_fallback")
            for raw in ep.groundings
            if isinstance(raw, dict)
        ]

    # Collect every grounding record that actually opened the gate (gate == 1)
    # and track step-level lifecycle events per abstract_id.
    records_by_gid: dict[str, dict] = {}
    activated_ids: set[str] = set()
    retracted_ids: set[str] = set()
    corroborated_ids: set[str] = set()
    latch_steps: dict[str, list[int]] = {}

    for idx, row in enumerate(dynamic_history):
        transition = str(row.get("transition") or "")
        gate = int(row.get("gate") or 0)
        active_id = row.get("active_abstract_id")
        prev_id = row.get("previous_abstract_id")

        if transition == "reinhibitory_erase" and prev_id:
            retracted_ids.add(str(prev_id))

        if gate == 1 and active_id:
            aid = str(active_id)
            activated_ids.add(aid)
            latch_steps.setdefault(aid, []).append(idx)
            for g in row.get("grounding") or ():
                if isinstance(g, dict) and g.get("grounding_id"):
                    records_by_gid[str(g["grounding_id"])] = g

    # Also capture final active groundings reported in ep.groundings if activated
    for g in ep.groundings:
        if isinstance(g, dict) and g.get("grounding_id"):
            aid = str(g.get("abstract_id") or "")
            if aid in activated_ids or aid in retracted_ids:
                records_by_gid.setdefault(str(g["grounding_id"]), g)

    # Check post-latch corroboration: within 1..3 steps after latching, did the
    # error signature change or diagnostic failure clear while the schema stayed active?
    for aid, indices in latch_steps.items():
        if aid in retracted_ids:
            continue
        first_idx = indices[0]
        window = dynamic_history[first_idx + 1 : first_idx + 4]
        for nxt in window:
            pfg = nxt.get("pfg") or {}
            sig_changed = bool(pfg.get("error_signature_changed"))
            diag_cleared = (
                pfg.get("has_diagnostic_evidence") is False
                and pfg.get("confirmed_failure") is False
            )
            if sig_changed or diag_cleared:
                corroborated_ids.add(aid)
                break

    classified: list[tuple[dict, str, str]] = []
    for gid in sorted(records_by_gid):
        raw = records_by_gid[gid]
        aid = str(raw.get("abstract_id") or "")
        if aid in retracted_ids:
            classified.append(
                (raw, "retracted", "reinhibitory_erase_retracted_mid_episode")
            )
        elif aid not in activated_ids:
            # Never opened the gate: neither reward nor penalize.
            continue
        elif ep.reward == 1:
            if aid in corroborated_ids:
                classified.append(
                    (raw, "verified", "latched_with_post_latch_progress_and_pass")
                )
            else:
                classified.append(
                    (raw, "weak_verified", "latched_until_pass_without_step_corroboration")
                )
        else:
            classified.append(
                (raw, "rejected", "latched_in_failing_episode")
            )
    return classified


def _merge_grounding_history(store_path: Path, store: VersionedKnowledgeStore,
                             episodes: tuple[VerifiedEpisode, ...]) -> tuple[GroundingRecord, ...]:
    root = store_path.parent / "ltm"
    existing: tuple[GroundingRecord, ...] = ()
    if (root / "CURRENT.json").exists():
        try:
            existing = IndexedLTM.load(root, expected_version=store.active.version).groundings
        except (OSError, RuntimeError, ValueError, json.JSONDecodeError):
            existing = ()
    by_id = {item.grounding_id: item for item in existing}
    for ep in episodes:
        for raw, credit_status, credit_reason in _classify_step_grounding_credits(ep):
            try:
                grounding_id = str(raw["grounding_id"])
                item = GroundingRecord(
                    grounding_id=grounding_id,
                    abstract_id=str(raw["abstract_id"]),
                    task=ep.task,
                    repository=str(raw.get("repository") or ep.task.split("-", 1)[0]),
                    capability=str(raw.get("capability") or "repository-contract"),
                    context_digest=str(raw.get("context_digest") or ""),
                    activation_evidence=tuple(raw.get("activation_evidence") or ()),
                    bindings={str(k): str(v) for k, v in (raw.get("bindings") or {}).items()},
                    instantiated_action=tuple(raw.get("instantiated_action") or ()),
                    status=credit_status,
                    reward=ep.reward,
                    source=ep.source,
                    source_atom_ids=tuple(raw.get("source_atom_ids") or ()),
                    scope_guard=tuple(raw.get("scope_guard") or ()),
                    verification_plan=tuple(raw.get("verification_plan") or ()),
                    materialization_protocol=tuple(raw.get("materialization_protocol") or ()),
                    outcome_evidence=(
                        f"reward={ep.reward:g}; F2P={ep.f2p_passed}/{ep.f2p_total}; "
                        f"P2P={ep.p2p_passed}/{ep.p2p_total}; credit={credit_status}:{credit_reason}",
                        *ep.failed_tests[:3],
                    ),
                )
            except (KeyError, TypeError, ValueError):
                continue
            by_id[grounding_id] = item
    return tuple(by_id[key] for key in sorted(by_id))


EvolutionPolicy = Literal[
    "standard",
    "positive_only",
    "quarantine_negative",
    "grounding_feedback",
    "grounding_observation",
    "bcp_plasticity",
    "bcp_full",
    "bcp_ablate_plain_score",
]

_BCP_EVOLUTION_POLICIES = {
    "bcp_plasticity",
    "bcp_full",
    "bcp_ablate_plain_score",
}


def _load_existing_ltm_meta(
    store_path: Path, store: VersionedKnowledgeStore
) -> tuple[BCPState | None, set[str]]:
    root = store_path.parent / "ltm"
    if not (root / "CURRENT.json").exists():
        return None, {a.atom_id for a in store.active.atoms if a.atom_id.startswith("k7.")}
    try:
        existing = IndexedLTM.load(root, expected_version=store.active.version)
    except (OSError, RuntimeError, ValueError, json.JSONDecodeError):
        return None, {a.atom_id for a in store.active.atoms if a.atom_id.startswith("k7.")}
    layers = existing.manifest.get("memory_layers") or {}
    backbone = set(layers.get("backbone_atom_ids") or ())
    backbone.update(a.atom_id for a in store.active.atoms if a.atom_id.startswith("k7."))
    return existing.bcp_state, backbone


def _apply_bcp_evolution(
    *,
    policy: str,
    existing_bcp: BCPState | None,
    backbone_atom_ids: set[str],
    episodes: tuple[VerifiedEpisode, ...],
    indexed_preview: IndexedLTM,
) -> tuple[BCPState, dict]:
    bcp_policy_name = {
        "bcp_full": "v27_bcp_full",
        "bcp_plasticity": "v27_bcp_plasticity",
        "bcp_ablate_plain_score": "bcp_ablate_plain_score",
    }[policy]
    state = (
        BCPState.from_dict(existing_bcp.to_dict())
        if existing_bcp is not None
        else BCPState(policy=bcp_policy_name)
    )
    state.policy = bcp_policy_name
    plain_mode = policy == "bcp_ablate_plain_score"
    enable_interference = policy == "bcp_full"
    enable_replay = policy == "bcp_full"

    all_signals = []
    for ep in episodes:
        diag = diagnose_episode(ep)
        signals, replay_entry = compute_local_credits(
            episode=ep,
            root_kind=diag.root_kind,
            abstractions=indexed_preview.abstractions,
            records=indexed_preview.records,
            feedback_pathway=state.feedback_pathway,
            plain_mode=plain_mode,
        )
        all_signals.extend(signals)
        if replay_entry.get("activated_ids") or replay_entry.get("retracted_ids"):
            state.replay_buffer.append(replay_entry)
    state.replay_buffer = state.replay_buffer[-64:]

    bcmp_report = apply_bcmp_update(
        state,
        all_signals,
        abstractions=indexed_preview.abstractions,
        records=indexed_preview.records,
        backbone_atom_ids=backbone_atom_ids,
        enable_interference_control=enable_interference,
        plain_mode=plain_mode,
    )
    replay_report = (
        run_counterfactual_replay_learning(state)
        if enable_replay
        else {"executed": False, "reason": f"disabled_for_{policy}"}
    )
    return state, {
        "policy": bcp_policy_name,
        "bcmp_update": bcmp_report,
        "counterfactual_replay": replay_report,
        "summary": state.summary(),
    }


def evolve(store_path: Path, result_roots: Iterable[Path],
           policy: EvolutionPolicy = "standard") -> dict:
    roots = tuple(result_roots)
    return evolve_from_episodes(store_path, collect_episodes(roots), policy=policy,
                                sources=tuple(str(root) for root in roots))


def evolve_from_episodes(store_path: Path, episodes: Iterable[VerifiedEpisode],
                         policy: EvolutionPolicy = "standard",
                         *, sources: tuple[str, ...] = ()) -> dict:
    """Apply the original update to independently verified, harness-neutral evidence."""
    collected = tuple(episodes)
    if not collected:
        raise RuntimeError("no independently verified DeepSWE episodes found")
    if policy not in {
        "standard", "positive_only", "quarantine_negative", "grounding_feedback",
        "grounding_observation", *_BCP_EVOLUTION_POLICIES,
    }:
        raise ValueError(f"unknown evolution policy: {policy}")
    store = VersionedKnowledgeStore.from_file(store_path)
    existing_bcp, backbone_atom_ids = _load_existing_ltm_meta(store_path, store)
    is_bcp_policy = policy in _BCP_EVOLUTION_POLICIES
    if policy == "standard":
        episodes = collected
        candidate_episodes = collected
    elif policy == "positive_only":
        episodes = tuple(ep for ep in collected if ep.reward == 1)
        candidate_episodes = episodes
    elif policy == "grounding_observation":
        # Frozen evaluation is evidence about whether an existing grounding was
        # successfully re-instantiated.  It must not manufacture another copy
        # of task knowledge merely because the task passed again.
        episodes = ()
        candidate_episodes = collected
    else:
        episodes = tuple(ep for ep in collected if ep.reward == 1)
        candidate_episodes = collected
    candidate_updates = update_candidate_registry(
        store_path.with_name("candidates.json"), candidate_episodes
    )
    quarantined = sum(ep.reward != 1 for ep in collected)
    grounding_policies = {"grounding_feedback", "grounding_observation", *_BCP_EVOLUTION_POLICIES}
    if not episodes and policy not in grounding_policies:
        return {
            "status": "quarantined-no-promotion" if policy == "quarantine_negative" else "no-positive-evidence",
            "policy": policy,
            "version": store.active.version,
            "episodes": len(collected),
            "passes": 0,
            "new_atoms": 0,
            "candidate_updates": candidate_updates,
            "quarantined_episodes": quarantined,
            "path": str(store_path),
        }
    grounding_episodes = collected if policy in grounding_policies else episodes
    grounding_history = _merge_grounding_history(store_path, store, grounding_episodes)
    graph_path = store_path.with_name("grounding_graph.json")
    graph = GroundedKnowledgeGraph.from_file(graph_path)
    if not episodes:
        indexed = IndexedLTM.build(
            atoms=store.active.atoms, version=store.active.version,
            parent=store.active.parent, graph=graph, groundings=grounding_history,
            bcp_state=existing_bcp,
        )
        bcp_receipt = None
        if is_bcp_policy:
            next_bcp, bcp_receipt = _apply_bcp_evolution(
                policy=policy,
                existing_bcp=existing_bcp,
                backbone_atom_ids=backbone_atom_ids,
                episodes=collected,
                indexed_preview=indexed,
            )
            indexed.bcp_state = next_bcp
        indexed_path = indexed.commit(store_path.parent / "ltm")
        return {
            "status": "grounding-consolidated-no-promotion", "policy": policy,
            "version": store.active.version, "episodes": len(collected), "passes": 0,
            "new_atoms": 0, "candidate_updates": candidate_updates,
            "quarantined_episodes": quarantined, "path": str(store_path),
            "grounding_graph": str(graph_path), "graph_nodes": len(graph.nodes),
            "indexed_ltm": str(indexed_path), "retention_tasks": len(indexed.anchors),
            "grounding_feedback": len(grounding_history),
            **({"bcp": bcp_receipt} if bcp_receipt is not None else {}),
        }
    existing = {atom.atom_id for atom in store.active.atoms}
    episode_atoms = tuple((ep, distill_episode(ep)) for ep in episodes)
    for ep, atoms in episode_atoms:
        diagnosis = diagnose_episode(ep)
        bench = normalize_benchmark_name(ep.benchmark) or "deepswe"
        cap_text = " ".join(
            (ep.task, ep.final_analysis, ep.execution_trace, " ".join(_changed_files(ep.patch)))
        )
        if bench == "deepswe":
            capability = capability_family(cap_text)
        else:
            capability = _profile_capability_family(cap_text, get_domain_profile(bench))
        for atom in atoms:
            graph.register_task_atom(
                atom,
                task=ep.task,
                capability=capability,
                root_kind=diagnosis.root_kind,
                positive=ep.reward >= 1,
                source=ep.source,
            )

    abstraction_atoms: list[KnowledgeAtom] = []
    groups: dict[tuple[str, str], dict[str, set[str]]] = {}
    for atom_id, node in graph.nodes.items():
        if node.get("level") != "task":
            continue
        scope = node.get("scope") or {}
        key = (str(scope.get("capability") or "repository-contract"),
               str(scope.get("failure_mode") or "unknown"))
        group = groups.setdefault(key, {"positive": set(), "negative": set(), "children": set()})
        group["positive"].update(node.get("positive_groundings") or ())
        group["negative"].update(node.get("negative_groundings") or ())
        group["children"].add(atom_id)
    for (capability, root_kind), group in groups.items():
        positives = group["positive"]
        if not positives:
            continue
        negatives = group["negative"] - positives
        atom = abstraction_atom(capability, root_kind)
        graph.register_abstraction(
            atom,
            capability=capability,
            root_kind=root_kind,
            positive_tasks=positives,
            negative_tasks=negatives,
            child_ids=group["children"],
        )
        abstraction_atoms.append(atom)

    distilled = tuple(atom for _, atoms in episode_atoms for atom in atoms) + tuple(abstraction_atoms)
    new_atoms = tuple(atom for atom in distilled if atom.atom_id not in existing)
    graph.save(graph_path)
    if not new_atoms:
        indexed = IndexedLTM.build(
            atoms=store.active.atoms, version=store.active.version,
            parent=store.active.parent, graph=graph, groundings=grounding_history,
            bcp_state=existing_bcp,
        )
        bcp_receipt = None
        if is_bcp_policy:
            next_bcp, bcp_receipt = _apply_bcp_evolution(
                policy=policy,
                existing_bcp=existing_bcp,
                backbone_atom_ids=backbone_atom_ids,
                episodes=collected,
                indexed_preview=indexed,
            )
            indexed.bcp_state = next_bcp
        indexed_path = indexed.commit(store_path.parent / "ltm")
        return {"status": "consolidated", "policy": policy,
                "version": store.active.version, "episodes": len(collected), "new_atoms": 0,
                "candidate_updates": candidate_updates, "path": str(store_path),
                "quarantined_episodes": quarantined,
                "grounding_graph": str(graph_path), "graph_nodes": len(graph.nodes),
                "indexed_ltm": str(indexed_path), "retention_tasks": len(indexed.anchors),
                **({"bcp": bcp_receipt} if bcp_receipt is not None else {})}
    for atom in new_atoms:
        store.stage(atom)
    evidence = hashlib.sha256("\n".join(
        f"{ep.task}:{ep.reward}:{ep.f2p_passed}/{ep.f2p_total}:{ep.p2p_passed}/{ep.p2p_total}"
        for ep in episodes
    ).encode()).hexdigest()
    version = store.commit(evidence, {
        "profile": "RCA-distilled-self-evolution",
        "knowledge_policy": f"abstraction-grounding-v1:{policy}",
        "episodes": len(collected),
        "passes": sum(ep.reward == 1 for ep in episodes),
        "new_atoms": len(new_atoms),
        "sources": list(sources),
        "committed_at": datetime.now(timezone.utc).isoformat(),
    })
    store.save_active(store_path)
    indexed = IndexedLTM.build(
        atoms=version.atoms, version=version.version, parent=version.parent, graph=graph,
        groundings=grounding_history, bcp_state=existing_bcp,
    )
    bcp_receipt = None
    if is_bcp_policy:
        next_bcp, bcp_receipt = _apply_bcp_evolution(
            policy=policy,
            existing_bcp=existing_bcp,
            backbone_atom_ids=backbone_atom_ids,
            episodes=collected,
            indexed_preview=indexed,
        )
        indexed.bcp_state = next_bcp
    indexed_path = indexed.commit(store_path.parent / "ltm")
    return {"status": "promoted", "policy": policy,
            "version": version.version, "episodes": len(collected),
            "passes": sum(ep.reward == 1 for ep in episodes),
            "new_atoms": len(new_atoms), "candidate_updates": candidate_updates,
            "quarantined_episodes": quarantined,
            "path": str(store_path), "grounding_graph": str(graph_path),
            "graph_nodes": len(graph.nodes), "indexed_ltm": str(indexed_path),
            "retention_tasks": len(indexed.anchors),
            **({"bcp": bcp_receipt} if bcp_receipt is not None else {})}


def update_candidate_registry(path: Path, episodes: Iterable[VerifiedEpisode]) -> int:
    """Quarantine partial patches for same-task continuation, never skill promotion."""
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        payload = {"schema_version": 1, "tasks": {}}
    tasks = payload.setdefault("tasks", {})
    updates = 0
    for ep in episodes:
        if ep.reward == 1:
            if ep.task in tasks:
                del tasks[ep.task]
                updates += 1
            continue
        if not ep.patch.strip() or ep.f2p_passed <= 0:
            continue
        diagnosis = diagnose_episode(ep)
        reflection = reflect_outcome(
            root_kind=diagnosis.root_kind, task=ep.task,
            f2p_passed=ep.f2p_passed, f2p_total=ep.f2p_total,
            p2p_passed=ep.p2p_passed, p2p_total=ep.p2p_total,
            failures=ep.failed_tests,
        )
        candidate = {
            "status": "quarantined-partial", "task": ep.task, "patch": ep.patch,
            "patch_digest": hashlib.sha256(ep.patch.encode()).hexdigest(),
            "f2p_passed": ep.f2p_passed, "f2p_total": ep.f2p_total,
            "p2p_passed": ep.p2p_passed, "p2p_total": ep.p2p_total,
            "root_kind": diagnosis.root_kind, "source": ep.source,
            "observed_at": ep.observed_at, "result_signature": reflection.result_signature,
            "reflection": reflection.json(),
        }
        old = tasks.get(ep.task) or {}
        if old.get("candidates"):
            candidates = list(old["candidates"])
        elif old.get("patch"):
            candidates = [dict(old)]
        else:
            candidates = []
        prior_active = old.get("active_patch_digest") or old.get("patch_digest")
        if prior_active:
            candidate["parent_patch_digest"] = prior_active
        existing_index = next((i for i, item in enumerate(candidates)
                               if item.get("patch_digest") == candidate["patch_digest"]), None)
        if existing_index is None:
            candidates.append(candidate)
        else:
            candidates[existing_index] = candidate

        def quality(item: dict) -> tuple[float, float]:
            return (item.get("f2p_passed", 0) / max(1, item.get("f2p_total", 1)),
                    item.get("p2p_passed", 0) / max(1, item.get("p2p_total", 1)))

        pareto = []
        for item in candidates:
            q = quality(item)
            dominated = any(
                quality(other)[0] >= q[0] and quality(other)[1] >= q[1] and
                quality(other) != q for other in candidates if other is not item
            )
            if not dominated:
                pareto.append(item)
        pareto.sort(key=lambda item: (*quality(item), item.get("observed_at", 0)), reverse=True)
        pareto = pareto[:3]
        active = pareto[0]
        previous_signature = old.get("last_signature")
        previous_observed = float(old.get("last_observed_at", 0))
        is_new_episode = ep.observed_at > previous_observed
        stagnation = int(old.get("stagnation_count", 0))
        if is_new_episode:
            stagnation = stagnation + 1 if previous_signature == reflection.result_signature else 0
        updated = {
            "status": "quarantined-portfolio", "task": ep.task,
            "active_patch_digest": active["patch_digest"], "candidates": pareto,
            "last_signature": reflection.result_signature,
            "last_observed_at": max(previous_observed, ep.observed_at),
            "stagnation_count": stagnation, "reflection": reflection.json(),
        }
        if updated != old:
            tasks[ep.task] = updated
            updates += 1
    payload["updated_at"] = datetime.now(timezone.utc).isoformat()
    atomic_json(path, payload)
    return updates
