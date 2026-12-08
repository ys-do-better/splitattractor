"""Tests for V26 MetaCoRSIMiniAgent multi-benchmark FlashRSI integration."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from flashrsi.agents.metacorsi.miniagent import MetaCoRSIMiniAgent
from flashrsi.algorithms.metacorsi import MetaCoRSI
from flashrsi.algorithms.metacorsi.episode_adapter import verified_episode
from flashrsi.core import Benchmark, Task, Trajectory
from flashrsi.integrations import _hosted_miniagent


class _DummyBenchmark(Benchmark):
    def __init__(self, name: str, primary_metric: str = "reward"):
        super().__init__()
        self.name = name
        self.primary_metric = primary_metric
        self._splits = {
            "train": (Task("t-train-1", "Solve train task."),),
            "dev": (Task("t-dev-1", "Solve dev task."),),
            "test": (Task("t-test-1", "Solve test task."),),
        }

    def load(self):
        return self._splits

    def grade(self, trajs):
        return trajs


def test_metacorsi_miniagent_auto_project_and_max_turns_100(monkeypatch):
    monkeypatch.setenv("FLASHRSI_AGENT_API_KEY", "test-key-from-env")
    agent = MetaCoRSIMiniAgent(
        {
            "max_turns": 100,
            "benchmark": "terminal_bench",
            "ltm_policy": "split_attractor_v25_lenient",
            "memory_strategy": "split_attractor_lenient",
            "llm": {"model_name": "deepseek-v4.1-flash-1017", "base_url": "https://api.deepseek.com"},
        }
    )
    assert (agent.project / "metacorsi/knowledge/evolution.py").is_file()
    assert agent.config["max_turns"] == 100
    assert agent.config["llm"]["api_key"] == "test-key-from-env"


@pytest.mark.parametrize(
    "bench_name",
    ["terminal_bench", "appworld", "hotpotqa", "swe_bench", "bfcl"],
)
def test_metacorsi_algorithm_accepts_miniagent_across_benchmarks(bench_name):
    agent = MetaCoRSIMiniAgent(
        {
            "max_turns": 30,
            "llm": {"model_name": "deepseek-v4.1-flash-1017", "api_key": "k"},
        }
    )
    bench = _DummyBenchmark(bench_name)
    algo = MetaCoRSI(
        {"max_steps": 1, "evolution_policy": "grounding_feedback"},
        target=agent,
        worker=None,
        benchmark=bench,
    )
    assert algo.target.config["benchmark"] == bench_name
    assert algo.target.config["ltm_policy"] == "split_attractor_v25_lenient"
    assert algo.target.config["memory_strategy"] == "split_attractor_lenient"


def test_supplied_context_binds_hosted_miniagent_without_docker(monkeypatch):
    from flashrsi.integrations import supplied_context

    agent = MetaCoRSIMiniAgent(
        {
            "max_turns": 10,
            "ltm_policy": "split_attractor_v25_lenient",
            "memory_strategy": "split_attractor_lenient",
            "llm": {"model_name": "deepseek-v4.1-flash-1017", "api_key": "k"},
        }
    )
    monkeypatch.setattr("shutil.which", lambda _cmd: None)
    supplied_context.bind(agent, benchmark_name="hotpotqa")
    assert agent._env_runner is not None

    async def fake_run(
        prompt,
        *,
        workspace_dir,
        runs_root,
        llm_config,
        max_turns,
        bundle_transform,
        force_answer,
    ):
        assert force_answer is True
        bundle = SimpleNamespace(extra_tools={}, middlewares=[])
        bundle_transform(bundle)
        assert "shell" not in bundle.extra_tools
        assert len(bundle.middlewares) == 1
        msgs = [{"role": "system", "content": "Base QA system."}]
        ctx = SimpleNamespace(turn=1, max_turns=max_turns)
        updated = await bundle.middlewares[0].before_llm(msgs, ctx)
        assert "commit according to the task" not in updated[0]["content"]
        assert ctx.max_turns == 10
        return {
            "stop_reason": "completed",
            "termination_reason": "answer",
            "answer": "Paris",
            "messages": [{"role": "assistant", "content": "Paris"}],
            "usage": {"total_tokens": 42},
            "turns": 1,
            "tool_calls": 0,
        }

    monkeypatch.setattr(_hosted_miniagent, "run", fake_run)
    task = Task("hp-1", "What is the capital of France?", env="supplied_context")
    traj = asyncio.run(agent._env_runner(agent, task))
    assert traj.status == "finished"
    assert traj.output == "Paris"
    mem_events = [m for m in traj.messages if m.get("type") == "MetaCoRSIMemory"]
    assert len(mem_events) == 1
    assert mem_events[0]["benchmark"] == "hotpotqa"
    assert mem_events[0]["policy"] == "split_attractor_v25_lenient"


def test_hotpotqa_fullwiki_binds_hosted_miniagent_with_search_tool(monkeypatch):
    from flashrsi.integrations import hotpotqa

    agent = MetaCoRSIMiniAgent(
        {
            "max_turns": 10,
            "ltm_policy": "split_attractor_v25_lenient",
            "memory_strategy": "split_attractor_lenient",
            "llm": {"model_name": "deepseek-v4.1-flash-1017", "api_key": "k"},
        }
    )
    task = Task("hp-fw-1", "Who wrote Example Book?")
    bench = SimpleNamespace(
        config={
            "retrieval": {
                "url": "http://127.0.0.1:9999/search",
                "corpus_version": "wiki-2017",
                "top_k": 5,
            }
        },
        _tasks_by_id={task.task_id: task},
    )
    hotpotqa.bind(agent, bench)

    monkeypatch.setattr(
        hotpotqa,
        "_search",
        lambda _cfg, query, top_k: {
            "results": [
                {"title": "Example Book", "sentences": [f"Match for {query}"], "sentence_ids": [0]}
            ][:top_k]
        },
    )

    async def fake_run(
        prompt,
        *,
        workspace_dir,
        runs_root,
        llm_config,
        max_turns,
        bundle_transform,
        force_answer,
    ):
        bundle = SimpleNamespace(extra_tools={}, middlewares=[])
        bundle_transform(bundle)
        assert "search" in bundle.extra_tools
        raw = await bundle.extra_tools["search"]({"query": "Example Book"}, None)
        parsed = json.loads(raw)
        assert parsed["results"][0]["title"] == "Example Book"
        return {
            "stop_reason": "completed",
            "termination_reason": "answer",
            "answer": '{"answer": "Alice", "sp": [["Example Book", 0]]}',
            "messages": [],
            "usage": {"total_tokens": 50},
            "turns": 2,
            "tool_calls": 1,
        }

    monkeypatch.setattr(_hosted_miniagent, "run", fake_run)
    traj = asyncio.run(agent._env_runner(agent, task))
    assert traj.status == "finished"
    assert "Alice" in traj.output


def test_docker_exec_adapter_and_hosted_shell():
    calls = []

    async def fake_docker(*args, **kwargs):
        calls.append((args, kwargs))
        return SimpleNamespace(stdout="ok\n", stderr="", returncode=0)

    adapter = _hosted_miniagent.DockerExecAdapter(
        fake_docker,
        "test-container",
        workdir="/testbed",
        shell_prefix="source /opt/miniconda3/bin/activate testbed",
    )
    shell = _hosted_miniagent.HostedShell(adapter, "/testbed")
    out = json.loads(asyncio.run(shell({"command": "pytest -q"}, None)))
    assert out["exit_code"] == 0
    assert out["output"] == "ok\n"
    assert "activate testbed\npytest -q" in calls[0][0][-1]


def test_episode_adapter_supports_swe_bench_and_bfcl():
    swe_task = Task("django__django-123", "Fix bug", metadata={"task_checksum": "chk1"})
    swe_traj = Trajectory(
        task=swe_task,
        status="finished",
        output="Fixed",
        messages=(
            {"type": "SWEBenchPatch", "model_patch": "diff --git a/a.py b/a.py\n"},
            {
                "type": "SWEBenchVerifier",
                "task_id": "django__django-123",
                "task_checksum": "chk1",
                "resolved": True,
            },
        ),
        usage={"turns": 5},
    )
    swe_ep = verified_episode(swe_traj, "snap1", benchmark_name="swe_bench")
    assert swe_ep is not None
    assert swe_ep["benchmark"] == "swe_bench"
    assert swe_ep["reward"] == 1.0
    assert swe_ep["patch"].startswith("diff --git")

    bfcl_task = Task("multi_turn_base_0", "Complete call", metadata={"task_checksum": "chk2"})
    bfcl_traj = Trajectory(
        task=bfcl_task,
        status="finished",
        output="Done",
        messages=(
            {
                "type": "BFCLVerifier",
                "task_id": "multi_turn_base_0",
                "task_checksum": "chk2",
                "snapshot_id": "snap2",
                "valid": False,
            },
        ),
        usage={"turns": 4},
    )
    bfcl_ep = verified_episode(bfcl_traj, "snap2", benchmark_name="bfcl")
    assert bfcl_ep is not None
    assert bfcl_ep["benchmark"] == "bfcl"
    assert bfcl_ep["reward"] == 0.0


def test_v26_miniagent_quickstart_yamls_are_valid_and_secret_free():
    quickstarts = Path(__file__).resolve().parents[1] / "examples" / "quickstarts"
    names = [
        "v26_miniagent_terminal_bench.yaml",
        "v26_miniagent_appworld.yaml",
        "v26_miniagent_hotpotqa.yaml",
        "v26_miniagent_eval_swe_bench.yaml",
        "v26_miniagent_eval_bfcl.yaml",
        "v26_miniagent_calib_original.yaml",
    ]
    for name in names:
        path = quickstarts / name
        assert path.is_file(), f"Missing {name}"
        raw = path.read_text(encoding="utf-8")
        assert "sk-" not in raw
        data = yaml.safe_load(raw)
        assert data["agent"]["llm"]["model_name"] == "deepseek-v4.1-flash-1017"
        assert data["benchmark"]["dataset"]["source"] == "RUC-NLPIR/FlashRSI"
