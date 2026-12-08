"""Unit tests for scripts/run_v26_flashrsi_suite.py."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

from flashrsi.core import Snapshot

_SCRIPT_PATH = Path(__file__).resolve().parents[1] / "scripts" / "run_v26_flashrsi_suite.py"


def _load_suite():
    spec = importlib.util.spec_from_file_location("run_v26_flashrsi_suite", _SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    import sys

    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_export_initial_snapshot_roundtrips_with_snapshot_load(tmp_path):
    suite = _load_suite()
    out = suite.export_initial_snapshot(tmp_path / "initial_miniagent.json", agent_kind="miniagent")
    assert out.is_file()
    loaded = Snapshot.load(out)
    assert loaded.agent_type == "miniagent"
    assert loaded.id

    out_meta = suite.export_initial_snapshot(
        tmp_path / "initial_metacorsi.json", agent_kind="metacorsi_miniagent"
    )
    loaded_meta = Snapshot.load(out_meta)
    assert loaded_meta.agent_type == "metacorsi_miniagent"


def test_build_commands_for_calibrate_evolve_and_transfer(tmp_path):
    suite = _load_suite()
    snap = tmp_path / "initial.json"
    cal_cmds = suite.build_calibrate_commands(
        benchmarks=["terminal_bench", "appworld", "hotpotqa", "swe_bench", "bfcl"],
        initial_snapshot=snap,
        runs_root=tmp_path / "runs",
        swe_limit=30,
        check_only=True,
    )
    assert len(cal_cmds) == 5
    by_name = dict(cal_cmds)
    assert "agent.max_turns=100" in by_name["terminal_bench"]
    assert "agent.max_turns=10" in by_name["hotpotqa"]
    assert "benchmark.limit=30" in by_name["swe_bench"]
    assert "--check-only" in by_name["bfcl"]

    evo_cmds = suite.build_evolve_commands(
        benchmarks=["terminal_bench", "appworld", "hotpotqa"],
        runs_root=tmp_path / "runs",
        limit=2,
        ltm_policy="modular_reverse_v23",
    )
    assert len(evo_cmds) == 3
    assert "benchmark.limit=2" in evo_cmds[0][1]
    assert "agent.ltm_policy=modular_reverse_v23" in evo_cmds[0][1]

    tr_cmds = suite.build_transfer_commands(
        targets=["swe_bench", "bfcl"],
        snapshots={"swe_bench": tmp_path / "tb2.json", "bfcl": tmp_path / "aw.json"},
        runs_root=tmp_path / "runs",
        allow_cross_benchmark=False,
        swe_limit=30,
    )
    assert len(tr_cmds) == 2
    assert "agent.allow_cross_benchmark=false" in tr_cmds[0][1]
    assert "benchmark.limit=30" in tr_cmds[0][1]
    assert "benchmark.limit=30" not in tr_cmds[1][1]


def test_resolve_selected_snapshot_and_summarize_report(tmp_path):
    suite = _load_suite()
    runs_root = tmp_path / "runs"

    # Mock calibration run on terminal_bench (2 tasks: t1=1, t2=0 -> 50%)
    cal_dir = runs_root / "calibrate" / "terminal_bench" / "run-001"
    (cal_dir / "trajectories").mkdir(parents=True)
    (cal_dir / "result.json").write_text(
        json.dumps(
            {
                "status": "finished",
                "primary_metric": "reward",
                "test_score": 0.5,
                "test_tasks": 2,
                "snapshot_id": "orig-snap",
            }
        ),
        encoding="utf-8",
    )
    (cal_dir / "trajectories" / "000001-test.json").write_text(
        json.dumps(
            {
                "trajectories": [
                    {
                        "task": {"task_id": "tb-1"},
                        "metrics": {"reward": 1.0},
                        "usage": {"model_calls": [{"usage": {"total_tokens": 1000}}]},
                        "messages": [],
                    },
                    {
                        "task": {"task_id": "tb-2"},
                        "metrics": {"reward": 0.0},
                        "usage": {"model_calls": [{"usage": {"total_tokens": 1200}}]},
                        "messages": [],
                    },
                ]
            }
        ),
        encoding="utf-8",
    )

    # Mock evolved V26 run on terminal_bench (2 tasks: t1=1, t2=1 -> 100%)
    evo_dir = runs_root / "evolve" / "terminal_bench" / "run-002"
    (evo_dir / "trajectories").mkdir(parents=True)
    (evo_dir / "snapshots").mkdir(parents=True)
    snap_file = evo_dir / "snapshots" / "v26-snap.json"
    snap_file.write_text("{}", encoding="utf-8")
    (evo_dir / "result.json").write_text(
        json.dumps(
            {
                "status": "finished",
                "primary_metric": "reward",
                "test_score": 1.0,
                "test_tasks": 2,
                "snapshot_id": "v26-snap",
            }
        ),
        encoding="utf-8",
    )
    (evo_dir / "trajectories" / "000001-train.json").write_text(
        json.dumps(
            {
                "trajectories": [
                    {
                        "task": {"task_id": "tb-train-1"},
                        "metrics": {"reward": 1.0},
                        "usage": {"model_calls": [{"usage": {"total_tokens": 50000000}}]},
                        "messages": [],
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    (evo_dir / "trajectories" / "000002-test.json").write_text(
        json.dumps(
            {
                "trajectories": [
                    {
                        "task": {"task_id": "tb-1"},
                        "metrics": {"reward": 1.0},
                        "usage": {"model_calls": [{"usage": {"total_tokens": 2000}}]},
                        "messages": [
                            {
                                "type": "MetaCoRSIMemory",
                                "grounding_history": [{"step": 0, "gate": 0}],
                                "split_attractor_metrics": {
                                    "disinhibitory_writes": 0,
                                    "reinhibitory_erases": 0,
                                },
                            }
                        ],
                    },
                    {
                        "task": {"task_id": "tb-2"},
                        "metrics": {"reward": 1.0},
                        "usage": {"model_calls": [{"usage": {"total_tokens": 3000}}]},
                        "messages": [
                            {
                                "type": "MetaCoRSIMemory",
                                "grounding_history": [
                                    {"step": 0, "gate": 0},
                                    {"step": 1, "gate": 1, "transition": "disinhibitory_write"},
                                    {"step": 3, "gate": 0, "transition": "reinhibitory_erase"},
                                ],
                                "split_attractor_metrics": {
                                    "disinhibitory_writes": 1,
                                    "reinhibitory_erases": 1,
                                },
                            }
                        ],
                    },
                ]
            }
        ),
        encoding="utf-8",
    )

    assert suite.resolve_selected_snapshot(runs_root / "evolve" / "terminal_bench") == snap_file

    report_path = tmp_path / "summary.md"
    rc = suite.main(["--runs-root", str(runs_root), "summarize", "--output", str(report_path)])
    assert rc == 0
    content = report_path.read_text(encoding="utf-8")
    assert "Original MiniAgent" in content
    assert "100.00 (+50.00)" in content
    assert "0.050" in content
    assert "2/2" in content
    assert "W/L=1/0" in content
