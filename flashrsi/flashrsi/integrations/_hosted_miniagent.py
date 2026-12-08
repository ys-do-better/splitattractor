"""Run trusted MiniAgent code on the host, with only its shell in Harbor."""

import asyncio
import json
import math
import posixpath
from collections.abc import Mapping
from contextvars import ContextVar
from dataclasses import dataclass
from tempfile import TemporaryDirectory
from types import SimpleNamespace

try:
    from harbor.agents.base import BaseAgent
except ImportError:  # pragma: no cover - allows non-Harbor benches without harbor extra

    class BaseAgent:  # type: ignore[no-redef]
        pass


from flashrsi._records import _config_record
from flashrsi.agents.miniagent import MiniAgent
from flashrsi.agents.miniagent.runtime.agent import run
from flashrsi.core import Trajectory

# The stock MiniAgent runtime configures its SDK clients in module globals.
# Serialize host invocations so concurrent trials cannot share those clients.
_RUN_LOCK = asyncio.Lock()
_TRIAL = ContextVar("flashrsi_hosted_miniagent_trial")


@dataclass
class HostedTrial:
    agent: MiniAgent
    task: object
    prompt: str
    trajectory: Trajectory | None = None
    benchmark_name: str = ""


def validate_resources(snapshot):
    allowed = {"prompt", "skill", "memory"}

    def executable_resources(files):
        return {
            path: entry
            for path, entry in files.items()
            if entry.component not in allowed
        }

    stock = MiniAgent({}).snapshot
    if executable_resources(snapshot.files) != executable_resources(stock.files):
        raise ValueError(
            "Hosted MiniAgent requires bundled runtime, tools and configuration"
        )
    for path, item in snapshot.files.items():
        if item.component not in allowed:
            continue
        directory = {"prompt": "prompts/", "skill": "skills/", "memory": "memory/"}[
            item.component
        ]
        if not path.startswith(directory) or item.executable:
            raise ValueError(
                "Hosted MiniAgent resource layout does not match its component"
            )


class DockerExecAdapter:
    """Minimal Harbor-compatible environment adapter over `docker exec`."""

    def __init__(
        self,
        docker_fn,
        container: str,
        *,
        workdir: str = "/task",
        shell_prefix: str = "",
        env: Mapping[str, str] | None = None,
    ):
        self._docker = docker_fn
        self._container = container
        self._workdir = workdir
        self._shell_prefix = shell_prefix.strip()
        self._env = dict(env or {})

    async def exec(
        self,
        command: str,
        *,
        cwd: str | None = None,
        timeout_sec: float = 60,
    ):
        target_cwd = cwd or self._workdir
        script = f"{self._shell_prefix}\n{command}" if self._shell_prefix else command
        env_args = [arg for k, v in self._env.items() for arg in ("--env", f"{k}={v}")]
        result = await self._docker(
            "exec",
            *env_args,
            "--workdir",
            target_cwd,
            self._container,
            "/bin/bash",
            "-c",
            script,
            timeout=timeout_sec,
            check=False,
        )
        return SimpleNamespace(
            stdout=result.stdout or "",
            stderr=result.stderr or "",
            return_code=result.returncode,
        )


class HostedShell:
    def __init__(self, environment, workdir):
        self.environment = environment
        self.workdir = workdir

    async def __call__(self, args, _ctx):
        command = args.get("command")
        cwd = args.get("cwd", ".")
        timeout = args.get("timeout", 60)
        if not isinstance(command, str) or not command.strip():
            raise ValueError("command must be a non-empty string")
        if not isinstance(cwd, str) or not cwd or type(timeout) not in (int, float):
            raise ValueError("cwd and timeout have invalid types")
        if not math.isfinite(timeout) or timeout <= 0:
            raise ValueError("timeout must be positive and finite")
        directory = posixpath.normpath(posixpath.join(self.workdir, cwd))
        if posixpath.commonpath([self.workdir, directory]) != self.workdir:
            raise ValueError("cwd is outside the task working directory")
        try:
            result = await self.environment.exec(
                command, cwd=directory, timeout_sec=timeout
            )
        except TimeoutError:
            return json.dumps(
                {"exit_code": None, "output": "", "timed_out": True, "truncated": False}
            )
        data = ((result.stdout or "") + (result.stderr or "")).encode()
        return json.dumps(
            {
                "exit_code": result.return_code,
                "output": data[:32768].decode(errors="replace"),
                "timed_out": False,
                "truncated": len(data) > 32768,
            },
            ensure_ascii=False,
        )


async def run_hosted_miniagent(
    target: MiniAgent,
    task: object,
    prompt: str,
    *,
    shell=None,
    extra_tools: Mapping | None = None,
    benchmark_name: str = "",
    force_answer: bool = False,
) -> Trajectory:
    """Execute bundled MiniAgent on the host with optional container shell and SA-WM."""
    validate_resources(target.snapshot)
    resolved_bench = (
        benchmark_name
        or target.config.get("benchmark")
        or getattr(task, "benchmark", "")
        or ""
    )
    async with _RUN_LOCK:
        with TemporaryDirectory(prefix="flashrsi-hosted-miniagent-") as temporary:
            with target.snapshot._export(full=True) as directory:
                runtime = (
                    await target.memory_runtime(
                        task, directory, shell, benchmark_name=resolved_bench
                    )
                    if hasattr(target, "memory_runtime")
                    else None
                )

                def configure_bundle(bundle):
                    if shell is not None:
                        bundle.extra_tools["shell"] = shell
                    if extra_tools:
                        for tool_name, tool_fn in extra_tools.items():
                            bundle.extra_tools[tool_name] = tool_fn
                    if runtime is not None:
                        bundle.middlewares.append(runtime.middleware)

                result = await asyncio.wait_for(
                    run(
                        prompt,
                        workspace_dir=directory,
                        runs_root=temporary,
                        llm_config=dict(target.config["llm"]),
                        max_turns=target.config.get("max_turns", 24),
                        bundle_transform=configure_bundle,
                        force_answer=force_answer,
                    ),
                    timeout=target.config.get("timeout", 1800),
                )
                success = result["stop_reason"] == "completed"
                messages = [
                    {
                        "type": "RunConfig",
                        "config": _config_record(target.config),
                        "snapshot_id": target.snapshot.id,
                    },
                    *result["messages"],
                ]
                messages.append(
                    {
                        "type": "MiniAgentTermination",
                        "reason": result["termination_reason"],
                    }
                )
                if runtime is not None:
                    messages.append(runtime.receipt())
                return Trajectory(
                    status="finished" if success else "error",
                    output=result["answer"] if success else "",
                    messages=tuple(messages),
                    usage={
                        "model_calls": result["usage"],
                        "turns": result["turns"],
                        "tool_calls": result["tool_calls"],
                    },
                    error_message=None if success else result["stop_reason"],
                )


class HostedMiniAgentBridge(BaseAgent):
    @staticmethod
    def name():
        return "flashrsi-hosted-miniagent"

    def version(self):
        return "1"

    async def setup(self, environment):
        pass

    async def run(self, instruction, environment, context):
        trial = _TRIAL.get()
        target = trial.agent
        validate_resources(target.snapshot)
        working = await environment.exec("pwd", timeout_sec=10)
        workdir = (working.stdout or "").strip()
        if working.return_code or not workdir.startswith("/") or "\n" in workdir:
            raise ValueError(
                "Harbor did not provide an absolute task working directory"
            )
        shell = HostedShell(environment, workdir)
        trial.trajectory = await run_hosted_miniagent(
            target,
            trial.task,
            trial.prompt,
            shell=shell,
            benchmark_name=getattr(trial, "benchmark_name", "") or "",
            force_answer=False,
        )
