#!/usr/bin/env python3
"""Unified launcher & reporter for the MetaCoRSI V26 FlashRSI MiniAgent comparison suite.

Implements the dual-harness ICML comparison protocol:
  1. `export-initial-snapshot`: export a clean, un-evolved Original MiniAgent Snapshot JSON
     so `flashrsi evaluate` can run zero-evolution 1017 backbone calibration.
  2. `calibrate`: run Original MiniAgent on `deepseek-v4.1-flash-1017` across source &
     transfer benchmarks to anchor comparisons against published FlashRSI baselines.
  3. `evolve`: run MetaCoRSI V26 (`metacorsi_miniagent`) 1-pass evolution + held-out test on
     Terminal-Bench 2.0 (44/15/30), AppWorld (90/57/168), and HotpotQA (150/300/300).
  4. `transfer`: evaluate frozen evolved V26 Snapshots with zero extra evolution cost on
     `Terminal-Bench 2.0 -> SWE-bench Verified` (30 or full 200) and
     `AppWorld -> BFCL V4 Multi-Turn` (80).
  5. `summarize`: scan completed run directories, compute exact Evolution vs Evaluation token
     billions, SA-WM gating telemetry (step-0 closed rate, disinhibitory writes, reinhibitory
     erases), paired McNemar & 10,000-resample bootstrap 95% CIs, and emit Markdown + LaTeX
     tables aligned with the published FlashRSI 12-baseline matrix.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import random
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping, Sequence

_FLASHRSI_ROOT = Path(__file__).resolve().parents[1]
_QUICKSTARTS = _FLASHRSI_ROOT / "examples" / "quickstarts"
_DEFAULT_RUNS_ROOT = _FLASHRSI_ROOT.parent / "runs" / "v26_flashrsi_suite"
_HF_SOURCE = "RUC-NLPIR/FlashRSI"
_HF_REVISION = "5976205472dde244a54652715aec9b3bcc721fc7"
_DEFAULT_MODEL = "deepseek-v4.1-flash-1017"
_DEFAULT_BASE_URL = "https://api.deepseek.com"

# Published FlashRSI Mini-Agent baseline scores (%) from flashrsi/README.md (Overall results).
# Each entry maps benchmark key -> (score_pct, delta_pp_from_initial).
PUBLISHED_FLASHRSI_MINIAGENT: dict[str, dict[str, tuple[float, float | None]]] = {
    "Original harness": {
        "hotpotqa": (59.00, None),
        "terminal_bench": (66.67, None),
        "appworld": (65.48, None),
        "swe_bench": (80.00, None),
        "bfcl": (70.00, None),
    },
    "OPRO": {
        "hotpotqa": (65.33, 6.33),
        "terminal_bench": (66.67, 0.00),
        "appworld": (59.52, -5.96),
        "swe_bench": (80.00, 0.00),
        "bfcl": (68.75, -1.25),
    },
    "GEPA": {
        "hotpotqa": (66.67, 7.67),
        "terminal_bench": (70.00, 3.33),
        "appworld": (75.00, 9.52),
        "swe_bench": (70.00, -10.00),
        "bfcl": (62.50, -7.50),
    },
    "EvoPrompt": {
        "hotpotqa": (58.67, -0.33),
        "terminal_bench": (76.67, 10.00),
        "appworld": (64.29, -1.19),
        "swe_bench": (86.67, 6.67),
        "bfcl": (63.75, -6.25),
    },
    "ACE": {
        "hotpotqa": (66.33, 7.33),
        "terminal_bench": (70.00, 3.33),
        "appworld": (91.67, 26.19),
        "swe_bench": (70.00, -10.00),
        "bfcl": (67.50, -2.50),
    },
    "SkillOpt": {
        "hotpotqa": (65.33, 6.33),
        "terminal_bench": (66.67, 0.00),
        "appworld": (91.67, 26.19),
        "swe_bench": (86.67, 6.67),
        "bfcl": (68.75, -1.25),
    },
    "Evo-Harness": {
        "hotpotqa": (63.33, 4.33),
        "terminal_bench": (66.67, 0.00),
        "appworld": (77.38, 11.90),
        "swe_bench": (76.67, -3.33),
        "bfcl": (72.50, 2.50),
    },
    "AHE": {
        "hotpotqa": (64.33, 5.33),
        "terminal_bench": (60.00, -6.67),
        "appworld": (71.43, 5.95),
        "swe_bench": (83.33, 3.33),
        "bfcl": (72.50, 2.50),
    },
    "ADAS": {
        "hotpotqa": (67.67, 8.67),
        "terminal_bench": (66.67, 0.00),
        "appworld": (79.76, 14.28),
        "swe_bench": (73.33, -6.67),
        "bfcl": (70.00, 0.00),
    },
    "DarwinX": {
        "hotpotqa": (66.00, 7.00),
        "terminal_bench": (66.67, 0.00),
        "appworld": (69.05, 3.57),
        "swe_bench": (83.33, 3.33),
        "bfcl": (67.50, -2.50),
    },
    "Meta-Harness": {
        "hotpotqa": (63.33, 4.33),
        "terminal_bench": (73.33, 6.66),
        "appworld": (88.10, 22.62),
        "swe_bench": (76.67, -3.33),
        "bfcl": (73.75, 3.75),
    },
    "ModularRSI": {
        "hotpotqa": (63.33, 4.33),
        "terminal_bench": (70.00, 3.33),
        "appworld": (69.05, 3.57),
        "swe_bench": (73.33, -6.67),
        "bfcl": (75.00, 5.00),
    },
    "RRSI": {
        "hotpotqa": (65.67, 6.67),
        "terminal_bench": (73.33, 6.66),
        "appworld": (84.52, 19.04),
        "swe_bench": (76.67, -3.33),
        "bfcl": (66.25, -3.75),
    },
}

# Benchmark-specific parameters for Original MiniAgent calibration on 1017.
_CALIB_SPECS: dict[str, dict[str, Any]] = {
    "terminal_bench": {
        "benchmark.name": "terminal_bench",
        "benchmark.version": "2.0",
        "benchmark.dataset.config": "terminal_bench_2_0",
        "agent.max_turns": 100,
        "agent.timeout": 1800,
        "agent.llm.max_tokens": 16384,
    },
    "appworld": {
        "benchmark.name": "appworld",
        "benchmark.dataset.config": "appworld",
        "agent.max_turns": 30,
        "agent.timeout": 600,
        "agent.llm.max_tokens": 8192,
    },
    "hotpotqa": {
        "benchmark.name": "hotpotqa",
        "benchmark.mode": "context",
        "benchmark.dataset.config": "hotpotqa",
        "agent.max_turns": 10,
        "agent.timeout": 300,
        "agent.llm.max_tokens": 8192,
    },
    "swe_bench": {
        "benchmark.name": "swe_bench",
        "benchmark.dataset.config": "swe_bench",
        "agent.max_turns": 50,
        "agent.timeout": 1800,
        "agent.llm.max_tokens": 16384,
    },
    "bfcl": {
        "benchmark.name": "bfcl",
        "benchmark.dataset.config": "bfcl",
        "agent.max_turns": 30,
        "agent.timeout": 600,
        "agent.llm.max_tokens": 8192,
    },
}

_EVOLVE_CONFIGS: dict[str, Path] = {
    "terminal_bench": _QUICKSTARTS / "v26_miniagent_terminal_bench.yaml",
    "appworld": _QUICKSTARTS / "v26_miniagent_appworld.yaml",
    "hotpotqa": _QUICKSTARTS / "v26_miniagent_hotpotqa.yaml",
}

_TRANSFER_CONFIGS: dict[str, tuple[str, Path]] = {
    "swe_bench": ("terminal_bench", _QUICKSTARTS / "v26_miniagent_eval_swe_bench.yaml"),
    "bfcl": ("appworld", _QUICKSTARTS / "v26_miniagent_eval_bfcl.yaml"),
}


def export_initial_snapshot(output_path: Path, *, agent_kind: str = "miniagent") -> Path:
    """Export an un-evolved MiniAgent (or MetaCoRSIMiniAgent) Snapshot JSON for `flashrsi evaluate`."""
    output_path = Path(output_path).expanduser().resolve()
    output_path.parent.mkdir(parents=True, exist_ok=True)
    if agent_kind == "miniagent":
        from flashrsi.agents.miniagent import MiniAgent

        snapshot = MiniAgent({}).snapshot
    elif agent_kind == "metacorsi_miniagent":
        from flashrsi.agents.metacorsi.miniagent import MetaCoRSIMiniAgent

        snapshot = MetaCoRSIMiniAgent(
            {
                "ltm_policy": "split_attractor_v25_lenient",
                "memory_strategy": "split_attractor_lenient",
                "llm": {"model_name": _DEFAULT_MODEL, "api_key": "placeholder"},
            }
        ).snapshot
    else:
        raise ValueError(f"Unsupported agent_kind: {agent_kind}")
    snapshot.save(output_path)
    return output_path


def find_latest_run_dir(parent_dir: Path) -> Path | None:
    """Locate the newest run directory under `parent_dir` containing `result.json`."""
    if not parent_dir.is_dir():
        return None
    if (parent_dir / "result.json").is_file():
        return parent_dir
    candidates = [
        p.parent
        for p in parent_dir.glob("*/result.json")
        if p.is_file()
    ]
    if not candidates:
        return None
    candidates.sort(key=lambda d: (d / "result.json").stat().st_mtime, reverse=True)
    return candidates[0]


def resolve_selected_snapshot(run_or_parent: Path) -> Path:
    """Resolve the selected Snapshot JSON path from a FlashRSI run (or its parent output_dir)."""
    run_dir = find_latest_run_dir(run_or_parent)
    if run_dir is None:
        raise FileNotFoundError(f"No completed run with result.json found under {run_or_parent}")
    result = json.loads((run_dir / "result.json").read_text(encoding="utf-8"))
    snap_id = result.get("snapshot_id") or (result.get("final_snapshot") or {}).get("id")
    if not snap_id:
        raise ValueError(f"No snapshot_id recorded in {run_dir / 'result.json'}")
    snap_path = run_dir / "snapshots" / f"{snap_id}.json"
    if not snap_path.is_file():
        raise FileNotFoundError(f"Snapshot file missing: {snap_path}")
    return snap_path


def _flashrsi_cmd(python_exe: str) -> list[str]:
    return [python_exe, "-m", "flashrsi.cli"]


def build_calibrate_commands(
    *,
    benchmarks: Sequence[str],
    initial_snapshot: Path,
    runs_root: Path,
    python_exe: str = sys.executable,
    model_name: str = _DEFAULT_MODEL,
    base_url: str = _DEFAULT_BASE_URL,
    swe_limit: int | None = None,
    limit: int | None = None,
    check_only: bool = False,
) -> list[tuple[str, list[str]]]:
    """Build `flashrsi evaluate` commands for Original MiniAgent 1017 anchor calibration."""
    config_path = _QUICKSTARTS / "v26_miniagent_calib_original.yaml"
    commands: list[tuple[str, list[str]]] = []
    for bench in benchmarks:
        if bench not in _CALIB_SPECS:
            raise ValueError(f"Unsupported calibration benchmark: {bench}")
        spec = _CALIB_SPECS[bench]
        out_dir = runs_root / "calibrate" / bench
        cmd = [
            *_flashrsi_cmd(python_exe),
            "evaluate",
            "--config",
            str(config_path),
            "--snapshot",
            str(initial_snapshot),
            "--output-dir",
            str(out_dir),
            "--set",
            f"agent.llm.model_name={model_name}",
            "--set",
            f"agent.llm.base_url={base_url}",
            "--set",
            f"benchmark.dataset.source={_HF_SOURCE}",
            "--set",
            f"benchmark.dataset.revision={_HF_REVISION}",
        ]
        for key, value in spec.items():
            cmd.extend(["--set", f"{key}={value}"])
        eff_limit = swe_limit if (bench == "swe_bench" and swe_limit is not None) else limit
        if eff_limit is not None:
            cmd.extend(["--set", f"benchmark.limit={eff_limit}"])
        if check_only:
            cmd.append("--check-only")
        commands.append((bench, cmd))
    return commands


def build_evolve_commands(
    *,
    benchmarks: Sequence[str],
    runs_root: Path,
    python_exe: str = sys.executable,
    model_name: str = _DEFAULT_MODEL,
    base_url: str = _DEFAULT_BASE_URL,
    limit: int | None = None,
    ltm_policy: str | None = None,
    check_only: bool = False,
) -> list[tuple[str, list[str]]]:
    """Build `flashrsi run` commands for MetaCoRSI V26 MiniAgent source-domain evolution."""
    commands: list[tuple[str, list[str]]] = []
    for bench in benchmarks:
        if bench not in _EVOLVE_CONFIGS:
            raise ValueError(f"Unsupported evolution benchmark: {bench}")
        cfg = _EVOLVE_CONFIGS[bench]
        out_dir = runs_root / "evolve" / bench
        cmd = [
            *_flashrsi_cmd(python_exe),
            "run",
            "--config",
            str(cfg),
            "--output-dir",
            str(out_dir),
            "--set",
            f"agent.llm.model_name={model_name}",
            "--set",
            f"agent.llm.base_url={base_url}",
        ]
        if limit is not None:
            cmd.extend(["--set", f"benchmark.limit={limit}"])
        if ltm_policy:
            cmd.extend(["--set", f"agent.ltm_policy={ltm_policy}"])
        if check_only:
            cmd.append("--check-only")
        commands.append((bench, cmd))
    return commands


def build_transfer_commands(
    *,
    targets: Sequence[str],
    snapshots: Mapping[str, Path],
    runs_root: Path,
    python_exe: str = sys.executable,
    model_name: str = _DEFAULT_MODEL,
    base_url: str = _DEFAULT_BASE_URL,
    allow_cross_benchmark: bool = False,
    swe_limit: int | None = None,
    limit: int | None = None,
    check_only: bool = False,
) -> list[tuple[str, list[str]]]:
    """Build `flashrsi evaluate` commands for zero-evolution frozen transfer evaluation."""
    commands: list[tuple[str, list[str]]] = []
    tag = "cross_on" if allow_cross_benchmark else "isolated"
    for target in targets:
        if target not in _TRANSFER_CONFIGS:
            raise ValueError(f"Unsupported transfer target: {target}")
        source_bench, cfg = _TRANSFER_CONFIGS[target]
        if target not in snapshots:
            raise ValueError(
                f"Missing frozen snapshot for transfer {source_bench} -> {target}"
            )
        out_dir = runs_root / "transfer" / f"{source_bench}_to_{target}_{tag}"
        cmd = [
            *_flashrsi_cmd(python_exe),
            "evaluate",
            "--config",
            str(cfg),
            "--snapshot",
            str(snapshots[target]),
            "--output-dir",
            str(out_dir),
            "--set",
            f"agent.llm.model_name={model_name}",
            "--set",
            f"agent.llm.base_url={base_url}",
            "--set",
            f"agent.allow_cross_benchmark={'true' if allow_cross_benchmark else 'false'}",
        ]
        eff_limit = swe_limit if (target == "swe_bench" and swe_limit is not None) else limit
        if eff_limit is not None:
            cmd.extend(["--set", f"benchmark.limit={eff_limit}"])
        if check_only:
            cmd.append("--check-only")
        commands.append((f"{source_bench}->{target}", cmd))
    return commands


def _extract_tokens_from_usage(usage: Mapping[str, Any] | None) -> int:
    if not isinstance(usage, Mapping):
        return 0
    total = 0
    if isinstance(usage.get("samples"), list):
        for sample in usage["samples"]:
            total += _extract_tokens_from_usage(sample)
        return total
    calls = usage.get("model_calls")
    if isinstance(calls, list):
        for call in calls:
            u = (call.get("usage") if isinstance(call, Mapping) else None) or {}
            if isinstance(u, Mapping):
                if isinstance(u.get("total_tokens"), (int, float)):
                    total += int(u["total_tokens"])
                else:
                    total += int(u.get("prompt_tokens", u.get("input_tokens", 0)) or 0)
                    total += int(u.get("completion_tokens", u.get("output_tokens", 0)) or 0)
        return total
    if isinstance(usage.get("total_tokens"), (int, float)):
        return int(usage["total_tokens"])
    return int(usage.get("prompt_tokens", usage.get("input_tokens", 0)) or 0) + int(
        usage.get("completion_tokens", usage.get("output_tokens", 0)) or 0
    )


@dataclass
class RunMetrics:
    run_dir: Path
    status: str
    primary_metric: str
    test_score: float | None
    test_tasks: int
    evol_tokens: int
    eval_tokens: int
    per_task_scores: dict[str, float]
    step0_closed_tasks: int
    dynamic_write_tasks: int
    total_writes: int
    total_erases: int
    memory_tasks: int

    @property
    def test_pct(self) -> float | None:
        return None if self.test_score is None else self.test_score * 100.0

    @property
    def evol_tokens_b(self) -> float:
        return self.evol_tokens / 1e9

    @property
    def eval_tokens_b(self) -> float:
        return self.eval_tokens / 1e9


def inspect_run(run_dir: Path) -> RunMetrics:
    """Parse result.json and trajectories/*.json from one FlashRSI run directory."""
    run_dir = Path(run_dir)
    result = json.loads((run_dir / "result.json").read_text(encoding="utf-8"))
    primary_metric = str(result.get("primary_metric") or "reward")
    test_score = result.get("test_score")
    test_tasks = int(result.get("test_tasks") or 0)
    status = str(result.get("status") or "unknown")

    evol_tokens = 0
    eval_tokens = 0
    per_task_scores: dict[str, float] = {}
    step0_closed = 0
    dynamic_write_tasks = 0
    total_writes = 0
    total_erases = 0
    memory_tasks = 0

    traj_dir = run_dir / "trajectories"
    if traj_dir.is_dir():
        for path in sorted(traj_dir.glob("*.json")):
            record = json.loads(path.read_text(encoding="utf-8"))
            is_test_file = path.stem.endswith("-test")
            trajs = record.get("trajectories") or []
            if "trajectory" in record:
                evol_tokens += _extract_tokens_from_usage(
                    (record["trajectory"] or {}).get("usage")
                )
            for traj in trajs:
                if not isinstance(traj, Mapping):
                    continue
                tok = _extract_tokens_from_usage(traj.get("usage"))
                if is_test_file:
                    eval_tokens += tok
                    task = traj.get("task") or {}
                    task_id = str(task.get("task_id") or "")
                    metrics = traj.get("metrics") or {}
                    if task_id and primary_metric in metrics:
                        per_task_scores[task_id] = float(metrics[primary_metric])
                    for msg in traj.get("messages") or ():
                        if isinstance(msg, Mapping) and msg.get("type") == "MetaCoRSIMemory":
                            memory_tasks += 1
                            history = msg.get("grounding_history") or []
                            if history and isinstance(history[0], Mapping):
                                if int(history[0].get("gate", 0)) == 0:
                                    step0_closed += 1
                            elif not msg.get("groundings"):
                                step0_closed += 1
                            sa = msg.get("split_attractor_metrics") or {}
                            writes = int(sa.get("disinhibitory_writes", 0) or 0)
                            erases = int(sa.get("reinhibitory_erases", 0) or 0)
                            if writes == 0 and history:
                                writes = sum(
                                    1
                                    for h in history
                                    if isinstance(h, Mapping)
                                    and h.get("transition") == "disinhibitory_write"
                                )
                            if erases == 0 and history:
                                erases = sum(
                                    1
                                    for h in history
                                    if isinstance(h, Mapping)
                                    and h.get("transition") == "reinhibitory_erase"
                                )
                            total_writes += writes
                            total_erases += erases
                            if writes > 0:
                                dynamic_write_tasks += 1
                else:
                    evol_tokens += tok

    return RunMetrics(
        run_dir=run_dir,
        status=status,
        primary_metric=primary_metric,
        test_score=float(test_score) if test_score is not None else None,
        test_tasks=test_tasks,
        evol_tokens=evol_tokens,
        eval_tokens=eval_tokens,
        per_task_scores=per_task_scores,
        step0_closed_tasks=step0_closed,
        dynamic_write_tasks=dynamic_write_tasks,
        total_writes=total_writes,
        total_erases=total_erases,
        memory_tasks=memory_tasks,
    )


def exact_mcnemar_pvalue(b: int, c: int) -> float:
    """Two-sided exact binomial McNemar p-value for discordant counts (b, c)."""
    n = b + c
    if n == 0:
        return 1.0
    k = min(b, c)
    tail = sum(math.comb(n, i) for i in range(k + 1)) / (2**n)
    return min(1.0, 2.0 * tail)


def paired_comparison(
    baseline_scores: Mapping[str, float],
    candidate_scores: Mapping[str, float],
    *,
    resamples: int = 10000,
    seed: int = 42,
) -> dict[str, Any]:
    """Compute exact paired McNemar p-value and paired bootstrap 95% CI over shared tasks."""
    shared = sorted(set(baseline_scores).intersection(candidate_scores))
    if not shared:
        return {"n": 0, "delta_pp": 0.0, "ci95_pp": [0.0, 0.0], "mcnemar_p": 1.0, "wins": 0, "losses": 0}
    diffs = [candidate_scores[t] - baseline_scores[t] for t in shared]
    wins = sum(1 for t in shared if candidate_scores[t] > baseline_scores[t])
    losses = sum(1 for t in shared if candidate_scores[t] < baseline_scores[t])
    mean_diff = sum(diffs) / len(diffs)
    rng = random.Random(seed)
    n = len(diffs)
    boot = []
    for _ in range(resamples):
        s = sum(diffs[rng.randrange(n)] for _ in range(n)) / n
        boot.append(s * 100.0)
    boot.sort()
    lo = boot[int(0.025 * resamples)]
    hi = boot[min(resamples - 1, int(0.975 * resamples))]
    return {
        "n": n,
        "delta_pp": round(mean_diff * 100.0, 2),
        "ci95_pp": [round(lo, 2), round(hi, 2)],
        "mcnemar_p": exact_mcnemar_pvalue(wins, losses),
        "wins": wins,
        "losses": losses,
    }


def _fmt_score(val: float | None, delta: float | None = None) -> str:
    if val is None:
        return "TBD"
    if delta is None:
        return f"{val:.2f}"
    return f"{val:.2f} ({delta:+.2f})"


def render_markdown_report(
    *,
    calib: Mapping[str, RunMetrics],
    evolved: Mapping[str, RunMetrics],
    transfer: Mapping[str, RunMetrics],
) -> str:
    """Render Markdown summary covering calibration, source table, transfer table, and SA-WM telemetry."""
    lines = [
        "# MetaCoRSI V26 — FlashRSI MiniAgent Baseline Comparison Summary",
        "",
        "## 1. Backbone Version Calibration (`Original MiniAgent` on `deepseek-v4.1-flash-1017`)",
        "",
        "| Benchmark | FlashRSI Published Original (%) | Local 1017 Original (%) | Shift (pp) | Tasks |",
        "| :--- | ---: | ---: | ---: | ---: |",
    ]
    for bench in ("hotpotqa", "terminal_bench", "appworld", "swe_bench", "bfcl"):
        pub = PUBLISHED_FLASHRSI_MINIAGENT["Original harness"][bench][0]
        m = calib.get(bench)
        if m and m.test_pct is not None:
            shift = m.test_pct - pub
            lines.append(f"| `{bench}` | {pub:.2f} | {m.test_pct:.2f} | {shift:+.2f} | {m.test_tasks} |")
        else:
            lines.append(f"| `{bench}` | {pub:.2f} | TBD | — | — |")

    lines += [
        "",
        "## 2. Table 1 (Right Half): FlashRSI Source Benchmarks on Mini-Agent",
        "",
        "| Method | HotpotQA (300) | Terminal-Bench 2.0 (30) | AppWorld (168) | V26 Evol. Tok. (B) |",
        "| :--- | ---: | ---: | ---: | ---: |",
    ]
    for method, scores in PUBLISHED_FLASHRSI_MINIAGENT.items():
        hp = _fmt_score(*scores["hotpotqa"])
        tb = _fmt_score(*scores["terminal_bench"])
        aw = _fmt_score(*scores["appworld"])
        lines.append(f"| {method} | {hp} | {tb} | {aw} | — |")

    base_orig = PUBLISHED_FLASHRSI_MINIAGENT["Original harness"]
    v26_cells = []
    total_evol_b = 0.0
    has_any_evol = False
    for bench in ("hotpotqa", "terminal_bench", "appworld"):
        m = evolved.get(bench)
        if m and m.test_pct is not None:
            anchor = calib[bench].test_pct if (bench in calib and calib[bench].test_pct is not None) else base_orig[bench][0]
            v26_cells.append(_fmt_score(m.test_pct, m.test_pct - anchor))
            total_evol_b += m.evol_tokens_b
            has_any_evol = True
        else:
            v26_cells.append("TBD")
    tok_str = f"{total_evol_b:.3f}" if has_any_evol else "TBD"
    lines.append(f"| **MetaCoRSI V26 (Ours)** | **{v26_cells[0]}** | **{v26_cells[1]}** | **{v26_cells[2]}** | **{tok_str}** |")

    lines += [
        "",
        "## 3. Table 2: Frozen Near-Domain Transfer (Zero Extra Evolution Cost)",
        "",
        "| Method | Terminal-Bench 2.0 → SWE-bench Verified | AppWorld → BFCL Multi-Turn (80) |",
        "| :--- | ---: | ---: |",
    ]
    for method, scores in PUBLISHED_FLASHRSI_MINIAGENT.items():
        swe = _fmt_score(*scores["swe_bench"])
        bfcl = _fmt_score(*scores["bfcl"])
        lines.append(f"| {method} | {swe} | {bfcl} |")

    tr_cells = []
    for key, bench in (("terminal_bench_to_swe_bench_isolated", "swe_bench"), ("appworld_to_bfcl_isolated", "bfcl")):
        m = transfer.get(key) or transfer.get(bench)
        if m and m.test_pct is not None:
            anchor = calib[bench].test_pct if (bench in calib and calib[bench].test_pct is not None) else base_orig[bench][0]
            tr_cells.append(_fmt_score(m.test_pct, m.test_pct - anchor))
        else:
            tr_cells.append("TBD")
    lines.append(f"| **MetaCoRSI V26 (Ours, Isolated)** | **{tr_cells[0]}** | **{tr_cells[1]}** |")

    lines += [
        "",
        "## 4. V26 SA-WM Runtime Telemetry & Paired Statistics",
        "",
        "| Run | Tasks | Step-0 Closed (`g_0=0`) | Dynamic Writes | Reinhibitory Erases | Evol. Tok. (B) | Eval. Tok. (B) | Paired vs 1017 Original |",
        "| :--- | ---: | ---: | ---: | ---: | ---: | ---: | :--- |",
    ]
    all_runs = [
        *[("evolve:" + k, k, v) for k, v in evolved.items()],
        *[("transfer:" + k, "swe_bench" if "swe_bench" in k else "bfcl", v) for k, v in transfer.items()],
    ]
    for label, bench_key, m in all_runs:
        g0 = f"{m.step0_closed_tasks}/{m.memory_tasks}" if m.memory_tasks else "—"
        paired_txt = "—"
        if bench_key in calib and calib[bench_key].per_task_scores and m.per_task_scores:
            stats = paired_comparison(calib[bench_key].per_task_scores, m.per_task_scores)
            if stats["n"] > 0:
                paired_txt = (
                    f"{stats['delta_pp']:+.2f} pp, 95% CI [{stats['ci95_pp'][0]:+.2f}, {stats['ci95_pp'][1]:+.2f}], "
                    f"McNemar p={stats['mcnemar_p']:.4g} (W/L={stats['wins']}/{stats['losses']})"
                )
        lines.append(
            f"| `{label}` | {m.test_tasks} | {g0} | {m.total_writes} ({m.dynamic_write_tasks} tasks) | "
            f"{m.total_erases} | {m.evol_tokens_b:.3f} | {m.eval_tokens_b:.3f} | {paired_txt} |"
        )
    if not all_runs:
        lines.append("| *(no completed V26 runs yet)* | — | — | — | — | — | — | — |")

    return "\n".join(lines) + "\n"


def _run_commands(commands: Sequence[tuple[str, list[str]]], *, dry_run: bool) -> int:
    env = os.environ.copy()
    existing_pp = env.get("PYTHONPATH", "")
    roots = [str(_FLASHRSI_ROOT), str(_FLASHRSI_ROOT.parent / "metacorsi")]
    env["PYTHONPATH"] = os.pathsep.join([*roots, *([existing_pp] if existing_pp else [])])
    for label, cmd in commands:
        print(f"[{label}] {' '.join(cmd)}", flush=True)
        if dry_run:
            continue
        proc = subprocess.run(cmd, cwd=str(_FLASHRSI_ROOT), env=env, check=False)
        if proc.returncode != 0:
            print(f"[{label}] FAILED with exit code {proc.returncode}", file=sys.stderr)
            return proc.returncode
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--runs-root",
        type=Path,
        default=_DEFAULT_RUNS_ROOT,
        help="Root directory for suite runs and exported snapshots.",
    )
    parser.add_argument("--python", default=sys.executable, help="Python executable for flashrsi CLI.")
    parser.add_argument("--model", default=_DEFAULT_MODEL, help="Target model name.")
    parser.add_argument("--base-url", default=_DEFAULT_BASE_URL, help="Target OpenAI-compatible base URL.")

    sub = parser.add_subparsers(dest="command", required=True)

    p_exp = sub.add_parser("export-initial-snapshot", help="Export clean Original MiniAgent Snapshot JSON.")
    p_exp.add_argument("--output", type=Path, default=None)
    p_exp.add_argument("--agent-kind", choices=("miniagent", "metacorsi_miniagent"), default="miniagent")

    p_cal = sub.add_parser("calibrate", help="Run Original MiniAgent 1017 anchor calibration.")
    p_cal.add_argument(
        "--benchmarks",
        nargs="+",
        default=["terminal_bench", "appworld", "hotpotqa", "swe_bench", "bfcl"],
        choices=tuple(_CALIB_SPECS),
    )
    p_cal.add_argument("--snapshot", type=Path, default=None)
    p_cal.add_argument("--swe-limit", type=int, default=None, help="Optional task limit for SWE-bench Verified (e.g. 30).")
    p_cal.add_argument("--limit", type=int, default=None, help="Optional task limit for quick smoke tests.")
    p_cal.add_argument("--check-only", action="store_true")
    p_cal.add_argument("--dry-run", action="store_true")

    p_evo = sub.add_parser("evolve", help="Run MetaCoRSI V26 MiniAgent source-domain evolution.")
    p_evo.add_argument(
        "--benchmarks",
        nargs="+",
        default=["terminal_bench", "appworld", "hotpotqa"],
        choices=tuple(_EVOLVE_CONFIGS),
    )
    p_evo.add_argument("--limit", type=int, default=None, help="Optional split limit for smoke tests.")
    p_evo.add_argument("--ltm-policy", default=None, help="Override agent.ltm_policy (e.g. modular_reverse_v23 for V23 ablation).")
    p_evo.add_argument("--check-only", action="store_true")
    p_evo.add_argument("--dry-run", action="store_true")

    p_tr = sub.add_parser("transfer", help="Run zero-evolution frozen transfer evaluation.")
    p_tr.add_argument(
        "--targets",
        nargs="+",
        default=["swe_bench", "bfcl"],
        choices=tuple(_TRANSFER_CONFIGS),
    )
    p_tr.add_argument("--tb2-snapshot", type=Path, default=None, help="Frozen Terminal-Bench 2.0 Snapshot JSON.")
    p_tr.add_argument("--appworld-snapshot", type=Path, default=None, help="Frozen AppWorld Snapshot JSON.")
    p_tr.add_argument("--allow-cross-benchmark", action="store_true", help="Enable cross-benchmark LTM retrieval (default: false).")
    p_tr.add_argument("--swe-limit", type=int, default=None, help="Optional task limit for SWE-bench Verified (30 for FlashRSI alignment; omit for 200).")
    p_tr.add_argument("--limit", type=int, default=None)
    p_tr.add_argument("--check-only", action="store_true")
    p_tr.add_argument("--dry-run", action="store_true")

    p_sum = sub.add_parser("summarize", help="Aggregate runs into Markdown report + paired statistics.")
    p_sum.add_argument("--output", type=Path, default=None, help="Optional Markdown file path to write.")

    args = parser.parse_args(argv)
    runs_root = Path(args.runs_root).expanduser().resolve()

    if args.command == "export-initial-snapshot":
        dest = args.output or (runs_root / "snapshots" / f"initial_{args.agent_kind}.json")
        saved = export_initial_snapshot(dest, agent_kind=args.agent_kind)
        print(f"Exported initial snapshot: {saved}")
        return 0

    if args.command == "calibrate":
        snap = args.snapshot
        if snap is None:
            snap = runs_root / "snapshots" / "initial_miniagent.json"
            if not args.dry_run and not snap.is_file():
                export_initial_snapshot(snap, agent_kind="miniagent")
        cmds = build_calibrate_commands(
            benchmarks=args.benchmarks,
            initial_snapshot=snap,
            runs_root=runs_root,
            python_exe=args.python,
            model_name=args.model,
            base_url=args.base_url,
            swe_limit=args.swe_limit,
            limit=args.limit,
            check_only=args.check_only,
        )
        return _run_commands(cmds, dry_run=args.dry_run)

    if args.command == "evolve":
        cmds = build_evolve_commands(
            benchmarks=args.benchmarks,
            runs_root=runs_root,
            python_exe=args.python,
            model_name=args.model,
            base_url=args.base_url,
            limit=args.limit,
            ltm_policy=args.ltm_policy,
            check_only=args.check_only,
        )
        return _run_commands(cmds, dry_run=args.dry_run)

    if args.command == "transfer":
        snapshots: dict[str, Path] = {}
        explicit = {"swe_bench": args.tb2_snapshot, "bfcl": args.appworld_snapshot}
        for target in args.targets:
            source_bench, _ = _TRANSFER_CONFIGS[target]
            if explicit[target] is not None:
                snapshots[target] = explicit[target].expanduser().resolve()
            elif args.dry_run:
                snapshots[target] = runs_root / "evolve" / source_bench / "<latest>/snapshots/<selected>.json"
            else:
                snapshots[target] = resolve_selected_snapshot(runs_root / "evolve" / source_bench)
        cmds = build_transfer_commands(
            targets=args.targets,
            snapshots=snapshots,
            runs_root=runs_root,
            python_exe=args.python,
            model_name=args.model,
            base_url=args.base_url,
            allow_cross_benchmark=args.allow_cross_benchmark,
            swe_limit=args.swe_limit,
            limit=args.limit,
            check_only=args.check_only,
        )
        return _run_commands(cmds, dry_run=args.dry_run)

    if args.command == "summarize":
        calib: dict[str, RunMetrics] = {}
        for bench in _CALIB_SPECS:
            d = find_latest_run_dir(runs_root / "calibrate" / bench)
            if d is not None:
                calib[bench] = inspect_run(d)
        evolved: dict[str, RunMetrics] = {}
        for bench in _EVOLVE_CONFIGS:
            d = find_latest_run_dir(runs_root / "evolve" / bench)
            if d is not None:
                evolved[bench] = inspect_run(d)
        transfer: dict[str, RunMetrics] = {}
        transfer_root = runs_root / "transfer"
        if transfer_root.is_dir():
            for child in sorted(transfer_root.iterdir()):
                if child.is_dir():
                    d = find_latest_run_dir(child)
                    if d is not None:
                        transfer[child.name] = inspect_run(d)
        md = render_markdown_report(calib=calib, evolved=evolved, transfer=transfer)
        if args.output:
            out = Path(args.output).expanduser().resolve()
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_text(md, encoding="utf-8")
            print(f"Wrote summary report to {out}")
        else:
            print(md)
        return 0

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
