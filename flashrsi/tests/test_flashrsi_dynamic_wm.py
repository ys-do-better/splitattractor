from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from types import SimpleNamespace

from flashrsi.agents.deepseek_harness import DSHMemoryRuntime
from flashrsi.agents.metacorsi import _native
from flashrsi.agents.metacorsi.miniagent import MemoryRuntime
from metacorsi.knowledge.grounding import GroundedKnowledgeGraph
from metacorsi.knowledge.indexed_ltm import IndexedLTM
from metacorsi.knowledge.store import KnowledgeAtom, VersionedKnowledgeStore


def _write_appworld_memory(memory_dir: Path) -> None:
    atoms = (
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
    )
    VersionedKnowledgeStore(atoms, version=1).save_active(memory_dir / "current.json")
    ltm = IndexedLTM.build(
        atoms=atoms, version=1, parent=None, graph=GroundedKnowledgeGraph()
    )
    ltm.commit(memory_dir / "ltm")


class _LocalNativeTarget:
    def __init__(self, config: dict):
        self.config = config

    async def native(self, operation: str, data: dict):
        return _native.main(operation, data)


def test_miniagent_dynamic_step_wm_and_mutable_slot_lifecycle(tmp_path: Path):
    """End-to-end verification of FlashRSI MiniAgent dynamic V25-Lenient + Mutable Slot."""
    memory_dir = tmp_path / "memory"
    _write_appworld_memory(memory_dir)

    target = _LocalNativeTarget(
        {
            "ltm_policy": "split_attractor_v25_lenient",
            "memory_strategy": "split_attractor_lenient",
            "benchmark": "appworld",
            "max_turns": 20,
        }
    )
    task = SimpleNamespace(
        task_id="appworld:heldout-spotify-sum",
        question="compute total duration of all songs in user spotify playlist",
        benchmark="appworld",
    )

    async def _run():
        # Step 0 initialization via step_wm (gate starts closed!)
        step0_payload = await target.native(
            "step_wm",
            {
                "memory": str(memory_dir),
                "task_id": task.task_id,
                "question": task.question,
                "ltm_policy": "split_attractor_v25_lenient",
                "memory_strategy": "split_attractor_lenient",
                "benchmark": "appworld",
                "max_steps": 20,
                "evidence": "",
                "has_live_evidence": False,
                "include_context": True,
            },
        )
        rt = MemoryRuntime(target, task, memory_dir, step0_payload, "")
        assert rt.is_dynamic_sa is True
        assert rt.active_slot == ""

        ctx = SimpleNamespace(turn=1, max_turns=20)
        msgs = [{"role": "system", "content": "BASE SYSTEM"}]
        msgs = await rt.before_llm(msgs, ctx)
        assert "DIAGNOSTIC HYPOTHESIS" not in msgs[0]["content"]

        # Turn 1: non-shell AppWorld tool returns lexical-only API docs (NO error) -> stays closed!
        await rt.after_tool(
            "appworld_execute",
            {"code": "print(apis.api_docs.show_api_doc('spotify', 'show_playlist'))"},
            "API docs: apis.spotify.show_playlist supports page offset cursor pagination",
            ctx,
        )
        assert rt.active_slot == ""
        msgs = await rt.before_llm([{"role": "system", "content": "BASE SYSTEM"}], ctx)
        assert "DIAGNOSTIC HYPOTHESIS" not in msgs[0]["content"]

        # Turn 2: AppWorld API returns pagination diagnostic error -> gate OPENS and writes Mutable Slot!
        ctx.turn = 2
        await rt.after_tool(
            "appworld_execute",
            {"code": "apis.spotify.show_playlist(page=1)"},
            "APIError status_code=400: pagination offset truncated at page 1 for apis.spotify.show_playlist (remaining cursor records omitted)",
            ctx,
        )
        assert "SPLIT-ATTRACTOR V25-LENIENT DIAGNOSTIC HYPOTHESIS" in rt.active_slot
        msgs = await rt.before_llm([{"role": "system", "content": "BASE SYSTEM"}], ctx)
        assert "SPLIT-ATTRACTOR V25-LENIENT DIAGNOSTIC HYPOTHESIS" in msgs[0]["content"]
        assert "authority=DIAGNOSTIC_HYPOTHESIS" in msgs[0]["content"]

        # Turn 3: edit followed by API error triggers explicit counterevidence -> reinhibitory_erase!
        ctx.turn = 3
        await rt.after_tool(
            "edit_file",
            {"path": "solve.py"},
            "edited solve.py",
            ctx,
        )
        ctx.turn = 4
        await rt.after_tool(
            "appworld_execute",
            {"code": "run_solution()"},
            "APIError status_code=400: pagination offset truncated still failing after edit",
            ctx,
        )
        # Mutable Slot must be physically cleared on erase; one-shot retraction notice shown once!
        assert rt.active_slot == ""
        msgs_retract = await rt.before_llm([{"role": "system", "content": "BASE SYSTEM"}], ctx)
        assert "SPLIT-ATTRACTOR V25-LENIENT DIAGNOSTIC HYPOTHESIS" not in msgs_retract[0]["content"]
        assert "SPLIT-ATTRACTOR V25-LENIENT DIAGNOSTIC RETRACTION" in msgs_retract[0]["content"]

        # Turn 5: next before_llm clears even the one-shot retraction notice (zero Ghost Attractor!)
        ctx.turn = 5
        msgs_clean = await rt.before_llm([{"role": "system", "content": "BASE SYSTEM"}], ctx)
        assert "SPLIT-ATTRACTOR V25-LENIENT DIAGNOSTIC HYPOTHESIS" not in msgs_clean[0]["content"]
        assert "SPLIT-ATTRACTOR V25-LENIENT DIAGNOSTIC RETRACTION" not in msgs_clean[0]["content"]

        receipt = rt.receipt()
        assert receipt["policy"] == "split_attractor_v25_lenient"
        assert receipt["benchmark"] == "appworld"
        assert len(receipt["grounding_history"]) >= 4
        metrics = receipt["split_attractor_metrics"]
        assert metrics["disinhibitory_writes"] == 1
        assert metrics["reinhibitory_erases"] == 1
        assert metrics["gate_open_rate"] > 0.0
        assert metrics["retraction_rate"] == 1.0

    asyncio.run(_run())


def test_dsh_memory_runtime_dynamic_step_observation(tmp_path: Path):
    memory_dir = tmp_path / "memory"
    _write_appworld_memory(memory_dir)

    target = _LocalNativeTarget(
        {
            "ltm_policy": "split_attractor_v25_lenient",
            "memory_strategy": "split_attractor_lenient",
            "benchmark": "appworld",
            "max_turns": 20,
        }
    )
    task = SimpleNamespace(
        task_id="appworld:heldout-dsh-1",
        question="sum spotify playlist durations",
        benchmark="appworld",
    )

    async def _run():
        step0 = await target.native(
            "step_wm",
            {
                "memory": str(memory_dir),
                "task_id": task.task_id,
                "question": task.question,
                "ltm_policy": "split_attractor_v25_lenient",
                "memory_strategy": "split_attractor_lenient",
                "benchmark": "appworld",
                "max_steps": 20,
                "evidence": "",
                "has_live_evidence": False,
                "include_context": True,
            },
        )
        rt = DSHMemoryRuntime(target, task, memory_dir, step0, "")
        assert rt.is_dynamic_sa is True

        # Lexical-only turn emits no update
        upd1 = await rt.step_observation(
            ["cat docs.txt"],
            [0],
            "apis.spotify.show_playlist pagination offset cursor",
        )
        assert upd1 == ""

        # Confirmed failure opens gate and returns diagnostic directive
        upd2 = await rt.step_observation(
            ["pytest test_playlist.py"],
            [1],
            "APIError status_code=400: pagination offset truncated at page 1 for apis.spotify.show_playlist (cursor remaining)",
            test_failed=True,
        )
        assert "SPLIT-ATTRACTOR V25-LENIENT DIAGNOSTIC HYPOTHESIS" in upd2
        assert rt.receipt()["split_attractor_metrics"]["disinhibitory_writes"] == 1
        assert len(rt.receipt()["grounding_history"]) == 3

    asyncio.run(_run())
