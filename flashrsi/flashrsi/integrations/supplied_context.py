"""Run supplied-context tasks with isolated files and model-only access."""

import asyncio
import math
import os
import shutil
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from flashrsi.integrations import _model_egress
from flashrsi.integrations._container import _agent_class
from flashrsi.integrations._container_payload import _stage
from flashrsi.integrations._docker import _docker
from flashrsi.integrations._docker_harness import _cleanup, _run, _setup


def bind(agent, *, benchmark_name: str | None = None):
    from flashrsi.agents.deepseek_harness import DeepSeekHarness, _resolve_dsh_api_key
    from flashrsi.agents.metacorsi.miniagent import MetaCoRSIMiniAgent
    from flashrsi.integrations._hosted_dsh import run_hosted_dsh_text_task
    from flashrsi.integrations._hosted_miniagent import run_hosted_miniagent

    if isinstance(agent, DeepSeekHarness):
        if not _resolve_dsh_api_key(agent.config.get("llm")):
            raise ValueError(
                "Set agent.llm.api_key or METACORSI_DSH_API_KEY for DeepSeek Harness"
            )

        async def run_dsh(target, task):
            if task.env != "supplied_context":
                raise ValueError("Expected a supplied-context task")
            return await run_hosted_dsh_text_task(
                target, task, task.question, benchmark_name=benchmark_name
            )

        agent._env_runner = run_dsh
        return

    if isinstance(agent, MetaCoRSIMiniAgent):
        async def run_mini(target, task):
            if task.env != "supplied_context":
                raise ValueError("Expected a supplied-context task")
            return await run_hosted_miniagent(
                target,
                task,
                task.question,
                shell=None,
                benchmark_name=benchmark_name or "",
                force_answer=True,
            )

        agent._env_runner = run_mini
        return

    _check(agent)
    _model_egress._origins(agent.config)
    agent._env_runner = _solve


def _check(agent):
    agent._check_container()
    cls = type(agent)
    if _agent_class(f"{cls.__module__}:{cls.__qualname__}") is not cls:
        raise ValueError("Supplied-context execution requires an importable Agent")
    if shutil.which("docker") is None:
        raise ValueError("Supplied-context execution requires Docker")


async def _solve(agent, task):
    if task.env != "supplied_context":
        raise ValueError("Expected a supplied-context task")
    return await _run_prompt(agent, task.question, model_only=True)


async def _run_prompt(
    agent, prompt, *, workspace=None, collect=None, execute=None, model_only=False
):
    config = agent.config
    timeout = config.get("timeout", 300)
    if type(timeout) not in (int, float) or not math.isfinite(timeout) or timeout <= 0:
        raise ValueError("agent.timeout must be a positive finite number")
    origins = _model_egress._origins(config) if model_only else None
    name = f"flashrsi-context-{uuid4().hex}"
    grace = 30
    with TemporaryDirectory(prefix="flashrsi-context-") as temporary:
        # Only the selected harness and public prompt cross the boundary.
        _stage(Path(temporary), agent, config, prompt)
        try:
            options = {"drop_net_raw": True} if model_only else {}
            await _setup(_docker, name, None, Path(temporary), config, 600, **options)
            if workspace is not None:
                await _docker(
                    "cp", str(workspace) + os.sep + ".", f"{name}:/task", timeout=600
                )
            if model_only:
                if execute is None:
                    return await _model_egress.run(
                        _docker, name, timeout, grace, origins
                    )
                # The custom relay finishes (including in-flight actions) before
                # restricted() removes its container and network.
                async with _model_egress.restricted(
                    _docker, name, grace, origins
                ) as env:
                    return await execute(_docker, name, timeout, grace, env=env)
            result = await (execute or _run)(_docker, name, timeout, grace)
            if collect is not None and result.status == "finished":
                await collect(_docker, name, grace)
            return result
        finally:
            failure = sys.exception()
            cleanup = asyncio.create_task(_cleanup(_docker, (name,), None, grace))
            try:
                await asyncio.shield(cleanup)
            except asyncio.CancelledError:
                await cleanup
                raise
            except Exception as exc:
                if failure is None:
                    raise
                failure.add_note(str(exc))
