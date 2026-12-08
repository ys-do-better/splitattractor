"""End-to-end tests for MetaCoRSI V26 + FlashRSI + DeepSeek Harness + deepseek-v4.1-flash-1017
across AppWorld, Terminal-Bench 2.0, SWE-bench Pro, and HotpotQA (context + fullwiki).
"""

from __future__ import annotations

import asyncio
import json
import stat
from pathlib import Path
from types import SimpleNamespace

import pytest

from flashrsi._startup import _requires_docker
from flashrsi.agents import DSH
from flashrsi.agents.deepseek_harness import _write_cordis_patch
from flashrsi.algorithms import MetaCoRSI
from flashrsi.benchmarks import (
    AppWorldBenchmark,
    HotpotQA,
    SWEBenchPro,
    TerminalBench,
)
from flashrsi.config import load_config
from flashrsi.core import Task, Trajectory
from flashrsi.integrations import hotpotqa as hotpotqa_integration
from flashrsi.integrations import supplied_context
from flashrsi.integrations._hosted_dsh import (
    HostedDSHBridge,
    run_hosted_dsh_loop,
)
from flashrsi.integrations._hosted_miniagent import _TRIAL, HostedTrial
from metacorsi.knowledge.grounding import GroundedKnowledgeGraph
from metacorsi.knowledge.indexed_ltm import IndexedLTM
from metacorsi.knowledge.store import KnowledgeAtom, VersionedKnowledgeStore


@pytest.fixture(scope="module")
def native_project():
    root = Path(__file__).resolve().parents[2]
    for project in (root / "metacorsi", root / "metacorsi/metacorsi"):
        if (project / "metacorsi/knowledge/evolution.py").is_file():
            return project
    pytest.skip("native MetaCoRSI source is not installed")


def _v26_dsh_config(**overrides):
    return {
        "timeout": 60,
        "max_turns": 6,
        "max_extension": 0,
        "enable_memory": True,
        "ltm_policy": "split_attractor_v25_lenient",
        "memory_strategy": "split_attractor_lenient",
        "llm": {
            "model_name": "deepseek-v4.1-flash-1017",
            "api_key": "secret-v26-key",
            "base_url": "https://api.deepseek.com/v1",
            "max_tokens": 4096,
        },
        **overrides,
    }


def _make_fake_dsh(tmp_path: Path, responses: list[dict], *, name: str = "fake_dsh.py") -> Path:
    state_file = tmp_path / f"{name}.state.json"
    state_file.write_text(
        json.dumps({"index": 0, "responses": responses}), encoding="utf-8"
    )
    script = tmp_path / name
    script.write_text(
        f"""#!/usr/bin/env python3
import json, sys
from pathlib import Path

state_path = Path({str(state_file)!r})
state = json.loads(state_path.read_text(encoding="utf-8"))
idx = min(state["index"], len(state["responses"]) - 1)
item = state["responses"][idx]
state["index"] += 1
state_path.write_text(json.dumps(state), encoding="utf-8")
_ = sys.stdin.read()

if item.get("stderr"):
    sys.stderr.write(item["stderr"])
if item.get("raw_stdout") is not None:
    sys.stdout.write(item["raw_stdout"])
    sys.exit(item.get("returncode", 1))

session_id = item.get("session_id", "session-v26-1017")
text = item["text"]
usage = item.get("usage", {{"inputTokens": 800, "outputTokens": 60, "cacheReadTokens": 100, "totalTokens": 960}})
events = [
    {{"type": "session", "sessionId": session_id, "cwd": "."}},
    {{"type": "status", "phase": "step_start", "turn": 1, "step": 1}},
    {{"type": "text", "text": text}},
    {{"type": "status", "phase": "step_end", "turn": 1, "step": 1, "usage": usage}},
    {{"type": "final", "sessionId": session_id, "reason": {{"kind": "completed"}}, "text": text}},
]
for ev in events:
    print(json.dumps(ev))
sys.exit(item.get("returncode", 0))
""",
        encoding="utf-8",
    )
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    return script


def _build_seed_memory(memory_dir: Path, atoms: tuple[KnowledgeAtom, ...]) -> None:
    memory_dir.mkdir(parents=True, exist_ok=True)
    VersionedKnowledgeStore(atoms, version=1).save_active(memory_dir / "current.json")
    ltm = IndexedLTM.build(
        atoms=atoms, version=1, parent=None, graph=GroundedKnowledgeGraph()
    )
    ltm.manifest["memory_layers"] = {
        "profile": "test-multibench-seed",
        "backbone_version": 1,
        "backbone_atom_ids": sorted(ltm.records),
        "backbone_atom_count": len(ltm.records),
        "delta_atom_ids": [],
        "delta_atom_count": 0,
        "delta_tasks": [],
    }
    ltm.commit(memory_dir / "ltm")


def test_v26_quickstart_configs_load_for_all_four_benchmarks():
    quickstarts = Path(__file__).resolve().parents[1] / "examples/quickstarts"
    expected = {
        "v26_dsh_terminal_bench.yaml": "terminal_bench",
        "v26_dsh_swe_bench_pro.yaml": "swe_bench_pro",
        "v26_dsh_appworld.yaml": "appworld",
        "v26_dsh_hotpotqa.yaml": "hotpotqa",
    }
    for filename, bench in expected.items():
        cfg = load_config(quickstarts / filename)
        assert cfg.benchmark.name == bench
        assert cfg.agent.name == "dsh"
        assert cfg.agent.benchmark == bench
        assert cfg.agent.enable_memory is True
        assert cfg.agent.ltm_policy == "split_attractor_v25_lenient"
        assert cfg.agent.memory_strategy == "split_attractor_lenient"
        assert cfg.agent.llm.model_name == "deepseek-v4.1-flash-1017"
        assert cfg.algorithm.name == "metacorsi"
        assert cfg.algorithm.worker.type == "none"

    patch = _write_cordis_patch(
        Path(quickstarts).parent.parent / "tests" / ".tmp_cordis_check.yml",
        model="deepseek-v4.1-flash-1017",
        max_tokens=4096,
    )
    try:
        text = patch.read_text(encoding="utf-8")
        assert '"deepseek-v4.1-flash-1017"' in text
        assert "thinkingFormat: deepseek" in text
    finally:
        patch.unlink(missing_ok=True)


def test_hotpotqa_dsh_does_not_require_docker():
    cfg_ctx = SimpleNamespace(name="hotpotqa", get=lambda k, d=None: "context" if k == "mode" else d)
    cfg_fw = SimpleNamespace(name="hotpotqa", get=lambda k, d=None: "fullwiki" if k == "mode" else d)
    assert _requires_docker(cfg_ctx, agent_name="dsh") is False
    assert _requires_docker(cfg_fw, agent_name="deepseek_harness") is False
    assert _requires_docker(cfg_ctx, agent_name="miniagent") is True


def test_terminal_bench_hosted_dsh_v26_gating_and_evolution(tmp_path, native_project):
    seed_dir = tmp_path / "seed_tb"
    _build_seed_memory(
        seed_dir,
        (
            KnowledgeAtom(
                "terminal_bench.src-perm-1.pass.r.1",
                "R",
                "chmod and chown permission denied errors require checking directory ownership and executable bit",
                "terminal_bench verifier:src-perm-1",
                1.0,
                ("terminal_bench", "permission", "denied", "chmod", "directory", "writable"),
            ),
            KnowledgeAtom(
                "terminal_bench.src-perm-2.pass.s.1",
                "S",
                "verify file permissions and exit status after fixing permission denied",
                "terminal_bench verifier:src-perm-2",
                1.0,
                ("terminal_bench", "permission", "denied", "chmod", "directory", "writable"),
            ),
        ),
    )
    fake_dsh = _make_fake_dsh(
        tmp_path,
        [
            {
                "text": json.dumps(
                    {
                        "analysis": "Run deploy script to observe failure",
                        "commands": ["./deploy.sh"],
                        "done": False,
                    }
                )
            },
            {
                "text": json.dumps(
                    {
                        "analysis": "Fix executable permission and verify script succeeds",
                        "commands": ["chmod +x ./deploy.sh && ./deploy.sh"],
                        "done": True,
                    }
                )
            },
        ],
        name="fake_dsh_tb.py",
    )
    target = DSH(
        _v26_dsh_config(
            cli_path=str(fake_dsh),
            project_dir=str(native_project),
            knowledge_dir=str(seed_dir),
            benchmark="terminal_bench",
        )
    )
    task = Task(
        "tb-fix-deploy-perm",
        "Fix permission denied when running ./deploy.sh in the working directory.",
        env="/fake/tb",
        metadata={"task_checksum": "chk-tb-1", "source": {"config": "terminal_bench"}},
    )
    executed: list[str] = []

    async def fake_exec(command: str, timeout_sec: int = 60):
        executed.append(command)
        if command == "./deploy.sh":
            return SimpleNamespace(
                return_code=126,
                stdout="",
                stderr="/bin/sh: 1: ./deploy.sh: Permission denied",
            )
        return SimpleNamespace(return_code=0, stdout="deployed ok\n", stderr="")

    bridge = HostedDSHBridge(logs_dir=tmp_path / "tb_logs")
    asyncio.run(bridge.setup(SimpleNamespace(exec=fake_exec)))
    hosted = HostedTrial(target, task, task.question, benchmark_name="terminal_bench")
    ctx = SimpleNamespace(metadata={})
    token = _TRIAL.set(hosted)
    try:
        asyncio.run(bridge.run(task.question, SimpleNamespace(exec=fake_exec), ctx))
    finally:
        _TRIAL.reset(token)

    traj = hosted.trajectory
    assert traj is not None and traj.status == "finished"
    # Terminal-Bench must NOT run DeepSWE git commit / /app audit
    assert not any("git commit" in cmd for cmd in executed)
    assert not any("cd /app" in cmd for cmd in executed)
    mem_msg = next(m for m in traj.messages if m.get("type") == "MetaCoRSIMemory")
    assert mem_msg["benchmark"] == "terminal_bench"
    assert mem_msg["split_attractor_metrics"]["disinhibitory_writes"] >= 1

    # Online MetaCoRSI evolution on TerminalBench
    bench = TerminalBench({"name": "terminal_bench", "version": "2.0"})
    bench._splits = {
        role: (
            Task(
                f"tb-{role}",
                f"Fix shell permission for {role}",
                env="/fake/tb",
                metadata={"task_checksum": f"chk-{role}"},
            ),
        )
        for role in ("train", "dev", "test")
    }
    bench._tasks_by_id = {t.task_id: t for s in bench._splits.values() for t in s}

    async def tb_runner(agent, t):
        return Trajectory(
            output="chmod +x deploy.sh succeeded",
            messages=(
                {"role": "assistant", "step": 1, "analysis": "Fixed chmod permission"},
                {"type": "MetaCoRSIMemory", "benchmark": "terminal_bench", "groundings": [], "grounding_history": []},
                {
                    "type": "HarborVerifier",
                    "task_id": t.task_id,
                    "task_checksum": t.metadata["task_checksum"],
                    "snapshot_id": agent.snapshot.id,
                    "rewards": {"reward": 1.0},
                },
            ),
            usage={"turns": 1},
        )

    target._env_runner = tb_runner
    algo = MetaCoRSI(
        {"max_steps": 1, "evolution_policy": "grounding_feedback"},
        target=target,
        worker=None,
        benchmark=bench,
    )
    evolved = asyncio.run(algo.evolve())
    inspected = asyncio.run(target.check_native(snapshot=evolved))
    assert "tb-train" in inspected["tasks"]
    assert inspected["version"] >= 2


def test_appworld_hosted_dsh_v26_gating_and_evolution(tmp_path, native_project):
    seed_dir = tmp_path / "seed_aw"
    _build_seed_memory(
        seed_dir,
        (
            KnowledgeAtom(
                "appworld.src-page-1.pass.r.1",
                "R",
                "paginated API responses truncate records unless cursor or offset loop fetches every page",
                "appworld verifier:src-page-1",
                1.0,
                ("appworld", "pagination", "page", "offset", "cursor", "truncated", "spotify"),
            ),
            KnowledgeAtom(
                "appworld.src-page-2.pass.s.1",
                "S",
                "verify pagination completeness until remaining cursor records equal zero",
                "appworld verifier:src-page-2",
                1.0,
                ("appworld", "pagination", "page", "offset", "cursor", "truncated", "spotify"),
            ),
        ),
    )
    fake_dsh = _make_fake_dsh(
        tmp_path,
        [
            {
                "text": json.dumps(
                    {
                        "analysis": "Check spotify API docs first",
                        "commands": ["python3 /opt/flashrsi-lite/appworld_client.py docs spotify"],
                        "done": False,
                    }
                )
            },
            {
                "text": json.dumps(
                    {
                        "analysis": "Query playlist page 1 via heredoc",
                        "commands": [
                            "python3 /opt/flashrsi-lite/appworld_client.py execute <<'PY'\nprint(apis.spotify.show_playlist(page=1))\nPY"
                        ],
                        "done": False,
                    }
                )
            },
            {
                "text": json.dumps(
                    {
                        "analysis": "Paginate all pages and complete supervisor task",
                        "commands": [
                            "python3 /opt/flashrsi-lite/appworld_client.py execute <<'PY'\napis.supervisor.complete_task(answer='42')\nPY"
                        ],
                        "done": True,
                    }
                )
            },
        ],
        name="fake_dsh_aw.py",
    )
    target = DSH(
        _v26_dsh_config(
            cli_path=str(fake_dsh),
            project_dir=str(native_project),
            knowledge_dir=str(seed_dir),
            benchmark="appworld",
        )
    )
    task = Task(
        "aw_spotify_sum_1",
        "Sum all song durations in the user spotify playlist across all pages.",
        env="/fake/appworld/tasks/aw_spotify_sum_1",
        metadata={"task_checksum": "chk-aw-1"},
    )

    async def fake_aw_exec(command: str, timeout_sec: int = 120):
        if "docs spotify" in command:
            return SimpleNamespace(
                return_code=0,
                stdout='{"docs": "apis.spotify.show_playlist supports page offset cursor pagination"}',
                stderr="",
            )
        if "page=1" in command:
            return SimpleNamespace(
                return_code=1,
                stdout='{"error": "APIError status_code=400: pagination offset truncated at page 1 for apis.spotify.show_playlist (remaining cursor records omitted)"}',
                stderr="",
            )
        return SimpleNamespace(return_code=0, stdout='{"output": "completed"}', stderr="")

    traj, meta = asyncio.run(
        run_hosted_dsh_loop(
            target=target,
            task=task,
            prompt=task.question,
            exec_fn=fake_aw_exec,
            logs_dir=tmp_path / "aw_logs",
            benchmark_name="appworld",
            working_dir="/task",
            auto_commit_override=False,
        )
    )
    assert traj.status == "finished"
    assert meta["benchmark"] == "appworld"
    mem_msg = next(m for m in traj.messages if m.get("type") == "MetaCoRSIMemory")
    assert mem_msg["benchmark"] == "appworld"
    # Step 1 (clean docs) must stay closed; Step 2 (APIError pagination) must open gate!
    history = mem_msg["grounding_history"]
    assert history[1]["gate"] == 0
    assert history[2]["gate"] == 1
    assert mem_msg["split_attractor_metrics"]["disinhibitory_writes"] == 1

    # Online MetaCoRSI evolution on AppWorld
    bench = AppWorldBenchmark({"name": "appworld", "data_path": str(tmp_path)})
    bench._splits = {
        role: (
            Task(
                f"aw-{role}",
                f"Solve spotify playlist pagination for {role}",
                env=f"/fake/tasks/aw-{role}",
                metadata={"task_checksum": f"chk-{role}"},
            ),
        )
        for role in ("train", "dev", "test")
    }
    bench._tasks_by_id = {t.task_id: t for s in bench._splits.values() for t in s}

    async def aw_runner(agent, t):
        return Trajectory(
            output="Paginated spotify playlist and completed supervisor task",
            messages=(
                {"role": "assistant", "step": 1, "analysis": "Iterated cursor pages"},
                {"type": "MetaCoRSIMemory", "benchmark": "appworld", "groundings": [], "grounding_history": []},
                {
                    "type": "AppWorldVerifier",
                    "task_id": t.task_id,
                    "task_checksum": t.metadata["task_checksum"],
                    "snapshot_id": agent.snapshot.id,
                    "success": True,
                    "appworld_version": "0.1.3.post1",
                    "official_evaluation_performed": True,
                },
            ),
            usage={"turns": 2},
        )

    target._env_runner = aw_runner
    algo = MetaCoRSI(
        {"max_steps": 1, "evolution_policy": "grounding_feedback"},
        target=target,
        worker=None,
        benchmark=bench,
    )
    evolved = asyncio.run(algo.evolve())
    inspected = asyncio.run(target.check_native(snapshot=evolved))
    assert "aw-train" in inspected["tasks"]


def test_swe_bench_pro_hosted_capture_agent_and_evolution(tmp_path, native_project):
    from flashrsi.integrations import swe_bench_pro as sbp_int

    try:
        from harbor.agents.base import BaseAgent
    except ImportError:
        pytest.skip("harbor not installed")

    assert issubclass(sbp_int._HostedDSHCaptureAgent, BaseAgent)

    fake_dsh = _make_fake_dsh(
        tmp_path,
        [
            {
                "text": json.dumps(
                    {
                        "analysis": "Apply fix in /testbed and run pytest",
                        "commands": ["cd /testbed && pytest -q"],
                        "done": True,
                    }
                )
            }
        ],
        name="fake_dsh_sbp.py",
    )
    target = DSH(
        _v26_dsh_config(
            cli_path=str(fake_dsh),
            project_dir=str(native_project),
            benchmark="swe_bench_pro",
        )
    )
    task = Task(
        "sbp__django-1234",
        "Fix queryset filter bug in /testbed.",
        env="/fake/sbp",
        metadata={"task_checksum": "chk-sbp-1"},
    )
    captured: list[str] = []
    downloaded: list[tuple[str, str]] = []

    async def fake_exec(command: str, timeout_sec: int = 60):
        captured.append(command)
        if "rev-parse --show-toplevel" in command:
            return SimpleNamespace(return_code=0, stdout="/testbed\n", stderr="")
        return SimpleNamespace(return_code=0, stdout="1 passed\n", stderr="")

    async def fake_download(remote: str, local: Path):
        downloaded.append((remote, str(local)))
        Path(local).write_text("diff --git a/a.py b/a.py\n+++ b/a.py\n+x = 1\n", encoding="utf-8")

    env = SimpleNamespace(exec=fake_exec, download_file=fake_download)
    agent_bridge = sbp_int._HostedDSHCaptureAgent(
        logs_dir=tmp_path / "sbp_logs",
        capture_command="git diff > /logs/agent/model.patch",
        budget=600,
    )
    asyncio.run(agent_bridge.setup(env))
    assert agent_bridge.working_dir == "/testbed"

    hosted = HostedTrial(target, task, task.question, benchmark_name="swe_bench_pro")
    ctx = SimpleNamespace(metadata={})
    token = _TRIAL.set(hosted)
    try:
        asyncio.run(agent_bridge.run(task.question, env, ctx))
    finally:
        _TRIAL.reset(token)

    assert hosted.trajectory is not None and hosted.trajectory.status == "finished"
    assert not any("git commit" in c for c in captured)
    assert any("git diff > /logs/agent/model.patch" in c for c in captured)
    assert downloaded and (tmp_path / "sbp_logs/model.patch").is_file()

    # Online MetaCoRSI evolution on SWEBenchPro
    bench = SWEBenchPro({"name": "swe_bench_pro"})
    bench._splits = {
        role: (
            Task(
                f"sbp-{role}",
                f"Fix bug for {role}",
                env="/fake/sbp",
                metadata={"task_checksum": f"chk-{role}"},
            ),
        )
        for role in ("train", "dev", "test")
    }
    bench._tasks_by_id = {t.task_id: t for s in bench._splits.values() for t in s}

    async def sbp_runner(agent, t):
        patch_text = "diff --git a/a.py b/a.py\n+++ b/a.py\n+fixed = True\n"
        return Trajectory(
            output="Fixed queryset bug",
            messages=(
                {"role": "assistant", "step": 1, "analysis": "Patched queryset filter"},
                {"type": "MetaCoRSIMemory", "benchmark": "swe_bench_pro", "groundings": [], "grounding_history": []},
                {
                    "type": "SWEBenchProVerifier",
                    "task_id": t.task_id,
                    "task_checksum": t.metadata["task_checksum"],
                    "resolved": True,
                    "official_evaluation_performed": True,
                    "model_patch": patch_text,
                },
            ),
            usage={"turns": 1},
        )

    target._env_runner = sbp_runner
    algo = MetaCoRSI(
        {"max_steps": 1, "evolution_policy": "grounding_feedback"},
        target=target,
        worker=None,
        benchmark=bench,
    )
    evolved = asyncio.run(algo.evolve())
    inspected = asyncio.run(target.check_native(snapshot=evolved))
    assert "sbp-train" in inspected["tasks"]


def test_hotpotqa_context_and_fullwiki_with_dsh_v26_and_429_retry(
    tmp_path, native_project, monkeypatch
):
    # 1. HotpotQA context mode + 429 transient retry
    fake_dsh_ctx = _make_fake_dsh(
        tmp_path,
        [
            {"raw_stdout": "", "stderr": "HTTP 429 Too Many Requests", "returncode": 1},
            {"text": "Scott Derrickson"},
        ],
        name="fake_dsh_hp_ctx.py",
    )
    monkeypatch.setattr("asyncio.sleep", lambda *_a, **_kw: asyncio.sleep(0) if False else _noop_sleep())

    async def _noop_sleep(*_a, **_kw):
        return None

    monkeypatch.setattr("asyncio.sleep", _noop_sleep)

    target_ctx = DSH(
        _v26_dsh_config(
            cli_path=str(fake_dsh_ctx),
            project_dir=str(native_project),
            benchmark="hotpotqa",
        )
    )
    supplied_context.bind(target_ctx, benchmark_name="hotpotqa")
    hp_ctx = HotpotQA({"name": "hotpotqa", "mode": "context"})
    t_ctx = Task(
        "hp-ctx-1",
        "Answer the question.\n\nContext:\nScott Derrickson directed Doctor Strange.\n\nQuestion:\nWho directed Doctor Strange?",
        ground_truth="Scott Derrickson",
        env="supplied_context",
        metadata={"answers": ("Scott Derrickson",)},
    )
    hp_ctx._splits = {"train": (t_ctx,), "dev": (t_ctx,), "test": (t_ctx,)}
    hp_ctx._tasks_by_id = {t_ctx.task_id: t_ctx}

    (traj_ctx,) = asyncio.run(target_ctx.rollout((t_ctx,)))
    (graded_ctx,) = hp_ctx.grade((traj_ctx,))
    assert graded_ctx.status == "finished"
    assert graded_ctx.output == "Scott Derrickson"
    assert graded_ctx.metrics["exact_match"] == 1.0
    assert any(m.get("type") == "MetaCoRSIMemory" for m in graded_ctx.messages)

    # 2. HotpotQA fullwiki mode + V26 dynamic gate on empty search + non-search command block
    seed_hp = tmp_path / "seed_hp"
    _build_seed_memory(
        seed_hp,
        (
            KnowledgeAtom(
                "hotpotqa.src-bridge-1.pass.r.1",
                "R",
                "when initial query returns empty or no results reformulate around the bridge entity title",
                "hotpotqa verifier:src-bridge-1",
                1.0,
                ("hotpotqa", "bridge", "empty", "reformulate", "entity", "query"),
            ),
            KnowledgeAtom(
                "hotpotqa.src-bridge-2.pass.s.1",
                "S",
                "verify supporting sentence_ids after bridge entity query reformulation",
                "hotpotqa verifier:src-bridge-2",
                1.0,
                ("hotpotqa", "bridge", "empty", "reformulate", "entity", "query"),
            ),
        ),
    )
    fake_dsh_fw = _make_fake_dsh(
        tmp_path,
        [
            {
                "text": json.dumps(
                    {
                        "analysis": "Try initial search and a disallowed shell command",
                        "commands": ['search "nonexistent bridge query"', "cat /etc/passwd"],
                        "done": False,
                    }
                )
            },
            {
                "text": json.dumps(
                    {
                        "analysis": "Reformulate query around Doctor Strange",
                        "commands": ['search "Doctor Strange" --top-k 2'],
                        "done": False,
                    }
                )
            },
            {
                "text": json.dumps(
                    {
                        "analysis": "Return final answer and supporting facts",
                        "commands": [],
                        "done": True,
                        "final_answer": {
                            "answer": "Scott Derrickson",
                            "sp": [["Doctor Strange", 0]],
                        },
                    }
                )
            },
        ],
        name="fake_dsh_hp_fw.py",
    )
    target_fw = DSH(
        _v26_dsh_config(
            cli_path=str(fake_dsh_fw),
            project_dir=str(native_project),
            knowledge_dir=str(seed_hp),
            benchmark="hotpotqa",
        )
    )
    hp_fw = HotpotQA(
        {
            "name": "hotpotqa",
            "mode": "fullwiki",
            "retrieval": {
                "url": "http://127.0.0.1:9999/search",
                "corpus_version": "wiki-2017-test",
                "top_k": 5,
            },
        }
    )
    t_fw = Task(
        "hp-fw-1",
        "Who directed Doctor Strange?",
        ground_truth="Scott Derrickson",
        env="hotpotqa_fullwiki",
        metadata={"answers": ("Scott Derrickson",)},
    )
    hp_fw._splits = {"train": (t_fw,), "dev": (t_fw,), "test": (t_fw,)}
    hp_fw._tasks_by_id = {t_fw.task_id: t_fw}
    hp_fw._supports_by_id = {t_fw.task_id: [("Doctor Strange", 0)]}

    def fake_search(_cfg, query, top_k):
        if "nonexistent" in query:
            return {"results": []}
        return {
            "results": [
                {
                    "title": "Doctor Strange",
                    "sentences": ["Doctor Strange is a 2016 film directed by Scott Derrickson."],
                    "sentence_ids": [0],
                }
            ]
        }

    monkeypatch.setattr(hotpotqa_integration, "_search", fake_search)
    hotpotqa_integration.bind(target_fw, hp_fw)
    (traj_fw,) = asyncio.run(target_fw.rollout((t_fw,)))
    (graded_fw,) = hp_fw.grade((traj_fw,))
    assert graded_fw.status == "finished"
    assert graded_fw.metrics["exact_match"] == 1.0
    assert graded_fw.metrics["sp_f1"] == 1.0
    assert graded_fw.metrics["joint_f1"] == 1.0
    # Verify non-search shell command was blocked (rc=126)
    tool_msgs = [m for m in graded_fw.messages if m.get("role") == "tool"]
    assert 126 in tool_msgs[0]["return_codes"]
    mem_msg = next(m for m in graded_fw.messages if m.get("type") == "MetaCoRSIMemory")
    assert mem_msg["benchmark"] == "hotpotqa"
    assert mem_msg["split_attractor_metrics"]["disinhibitory_writes"] >= 1
