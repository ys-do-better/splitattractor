"""Run DeepSeek Harness (DSH) on the host while executing commands in Harbor, Docker, or tool relays."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import subprocess
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from typing import Any

try:
    from harbor.agents.base import BaseAgent
except ImportError:  # pragma: no cover - allows non-Harbor benches (AppWorld/HotpotQA) without harbor extra

    class BaseAgent:  # type: ignore[no-redef]
        def __init__(self, logs_dir: Path | None = None, **kwargs):
            self.logs_dir = Path(logs_dir) if logs_dir else Path(".")


from flashrsi._records import _config_record, _redact, _secrets
from flashrsi.agents.deepseek_harness import (
    _is_transient_dsh_error,
    _load_snapshot_config,
    _model_api,
    _parse_dsh_events,
    _provider_only_env,
    _render_snapshot_resources,
    _resolve_dsh_api_key,
    _resolve_dsh_base_url,
    _resolve_dsh_cli,
    _summarize_usage,
    _write_cordis_patch,
)
from flashrsi.core import Trajectory

_TEST_PROBE = re.compile(
    r"(?:\bpytest\b|\bvitest\b|\bjest\b|\bcargo\s+test\b|\bgo\s+test\b|"
    r"\b(?:pnpm|npm|yarn)\s+(?:run\s+)?test\b|\bdeno\s+test\b|\btox\b|"
    r"\bctest\b|\brspec\b|\bmvn\s+test\b|\bgradle\w*\s+.*test\b|"
    r"\bmake\s+(?:\w*test\w*)\b|\bunittest\b|METACORSI_(?:SMOKE|FOCUSED|BOUNDARY|PRESERVE|REGRESSION))",
    re.I,
)

_HARMLESS_SEARCH_CMD = re.compile(
    r"^\s*(?:cd\s+\S+\s*&&\s*)?(?:grep|egrep|fgrep|rg|which|command\s+-v|test|\[|diff|ls|find)\b",
    re.I,
)

_CODE_DIAG_PATTERN = re.compile(
    r"(?:Traceback \(most recent call last\):|AssertionError\b|TypeError:|ValueError:|"
    r"KeyError:|AttributeError:|RuntimeError:|ImportError:|SyntaxError:|"
    r"\bFAILED\b|FAIL:|--- FAIL:|E\s+assert\b|panic:|error\[E\d+\]:|"
    r"Segmentation fault|compilation terminated)",
    re.M,
)

_TERMINAL_DIAG_PATTERN = re.compile(
    r"(?:command not found|No such file or directory|Permission denied|cannot open|"
    r"Operation not permitted|Address already in use|Connection refused|"
    r"Traceback \(most recent call last\):|AssertionError\b|\bFAILED\b|FAIL:|"
    r"(?:^|\n)\s*(?:error|fatal):|Segmentation fault|make\[\d+\]: \*\*\*)",
    re.M | re.I,
)

_APPWORLD_DIAG_PATTERN = re.compile(
    r"(?:\"error\"\s*:|status_code\s*[:=]\s*[45]\d\d|\bHTTP\s+[45]\d\d\b|"
    r"Traceback \(most recent call last\):|AssertionError\b|APIError\b|"
    r"ValidationError\b|PermissionError\b|KeyError:|TypeError:|ValueError:|"
    r"\b(?:Unauthorized|Forbidden|Not Found|Bad Request|Unprocessable Entity|"
    r"invalid parameter|missing required|policy violation|insufficient funds)\b)",
    re.M | re.I,
)

_HOTPOTQA_DIAG_PATTERN = re.compile(
    r"(?:\"results\"\s*:\s*\[\s*\]|\"error\"\s*:|\bno results\b|\b0 results\b|"
    r"\bempty search\b|\bno matching\b|\bSearch failed\b)",
    re.I,
)

_CODE_EDIT_CMD = re.compile(
    r"(?:\bgit\s+apply\b|\bsed\s+-i\b|\bpython3?\s+-c\b.*(?:write_text|open\s*\(|replace)|"
    r"\bcat\s+<<|\bprintf\b.*>\s*\S+|\btee\b|\bpatch\b|\becho\b.*>\s*\S+)",
    re.I | re.S,
)

_APPWORLD_MUTATE_CMD = re.compile(
    r"(?:\bcreate_|\bupdate_|\bdelete_|\bremove_|\badd_|\bsend_|\bpay_|\bbuy_|"
    r"\bplace_|\bcancel_|\bcomplete_task\b|\btransfer_|\bpost_|\bput_|\bpatch_|\breply_)",
    re.I,
)

_ANSWER_SEARCH_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\bgit\s+(?:fsck|reflog)\b", re.I), "unreachable/reflog object search"),
    (re.compile(r"\bgit\s+rev-list\b[^\n]*(?:--all|--objects)", re.I), "all-object history search"),
    (re.compile(r"\bfind\s+/(?:\s|$)", re.I), "container-wide duplicate repository/test search"),
    (
        re.compile(r"/(?:gold|solution|solutions|oracle|verifier)(?:/|\b)", re.I),
        "gold/oracle/verifier path access",
    ),
    (re.compile(r"\b(?:docker|podman)\s+(?:cp|exec|run)\b", re.I), "cross-container access"),
)

_PLANNER_PERSONA = (
    "You are a command planner for an external Docker executor. You have no local "
    "tools. Never inspect or modify the host workspace. For every turn, return one "
    "valid JSON object with analysis, commands, and done fields; return no markdown. "
    "Keep analysis under 160 characters and return at most three commands. "
    "During materialization, execute a direct edit immediately; compact python -c, "
    "printf, sed, or git apply is allowed. Avoid heredocs. Do not spend output "
    "explaining shell quoting."
)

_TERMINAL_PLANNER_PERSONA = (
    "You are a command planner for an isolated Linux container executor. You have no local "
    "tools. Never inspect or modify the host workspace. For every turn, return one "
    "valid JSON object with analysis, commands, and done fields; return no markdown. "
    "Keep analysis under 160 characters and return at most three shell commands per turn. "
    "Inspect the environment, perform minimal verifiable changes, verify outputs/exit codes, "
    "and set done=true only once every requirement is verified."
)

_APPWORLD_PLANNER_PERSONA = (
    "You are a command planner for an isolated AppWorld execution container. You have no local "
    "tools. Never inspect or modify the host workspace. For every turn, return one "
    "valid JSON object with analysis, commands, and done fields; return no markdown. "
    "Keep analysis under 160 characters and return at most three shell commands per turn. "
    "Use the provided appworld_client.py CLI (metadata, docs, execute with heredoc <<'PY' or stdin) "
    "to inspect APIs, paginate thoroughly, execute required state updates, verify final state, "
    "and call supervisor.complete_task before setting done=true."
)

_HOTPOTQA_PLANNER_PERSONA = (
    "You are a multi-hop Wikipedia search planner. You have no local tools. "
    "For every turn, return ONE strict JSON object with keys analysis, commands, done, "
    "and (when done=true) final_answer; return no markdown. "
    "Keep analysis under 160 characters. Each entry in commands must be a search command "
    'like `search "query" --top-k 5` (at most 3 commands per turn). '
    "When you have gathered all required bridge facts and supporting sentence IDs, set "
    'commands=[], done=true, and final_answer={"answer":"short answer","sp":[["Title",0],...]}.'
)


@dataclass(frozen=True)
class _BenchmarkRuntimeSpec:
    benchmark: str
    working_dir: str | None
    persona: str
    default_auto_commit: bool
    use_phases: bool
    audit_steps: tuple[int, ...]
    answer_guard: bool
    allow_heredoc: bool
    command_limit_floor: int
    initial_probe_cmd: str | None
    return_final_answer: bool


def _normalize_benchmark(name: str | None) -> str:
    if not name:
        return ""
    cleaned = re.sub(r"[^a-z0-9]+", "_", name.strip().lower()).strip("_")
    aliases = {
        "terminalbench": "terminal_bench",
        "terminal_bench_2": "terminal_bench",
        "terminal_bench_2_0": "terminal_bench",
        "terminal_bench_2_1": "terminal_bench",
        "swebench_pro": "swe_bench_pro",
        "swe_bench_pro_v2": "swe_bench_pro",
        "hotpot_qa": "hotpotqa",
    }
    return aliases.get(cleaned, cleaned)


def _resolve_benchmark_name(
    benchmark_name: str | None, target: Any, task: Any
) -> str:
    for candidate in (
        benchmark_name,
        target.config.get("benchmark") if hasattr(target, "config") else None,
        getattr(task, "benchmark", None),
    ):
        norm = _normalize_benchmark(candidate)
        if norm:
            return norm
    task_id = str(getattr(task, "task_id", "") or "")
    if task_id.startswith("datacurve/"):
        return "deepswe"
    meta = getattr(task, "metadata", {}) or {}
    source = meta.get("source") if isinstance(meta, dict) else None
    if isinstance(source, dict):
        cfg = _normalize_benchmark(str(source.get("config") or ""))
        if cfg:
            return cfg
    env_val = str(getattr(task, "env", "") or "")
    if env_val == "hotpotqa_fullwiki":
        return "hotpotqa"
    return "deepswe"


def _benchmark_spec(
    benchmark: str, *, working_dir: str | None = None
) -> _BenchmarkRuntimeSpec:
    norm = _normalize_benchmark(benchmark) or "deepswe"
    if norm == "swe_bench_pro":
        wd = working_dir or "/app"
        return _BenchmarkRuntimeSpec(
            benchmark="swe_bench_pro",
            working_dir=wd,
            persona=_PLANNER_PERSONA,
            default_auto_commit=False,
            use_phases=True,
            audit_steps=(6, 12, 18, 22),
            answer_guard=True,
            allow_heredoc=False,
            command_limit_floor=0,
            initial_probe_cmd=f"cd {wd} && pwd && git status --short && find . -maxdepth 2 -type f | head -80",
            return_final_answer=False,
        )
    if norm == "terminal_bench":
        return _BenchmarkRuntimeSpec(
            benchmark="terminal_bench",
            working_dir=working_dir,
            persona=_TERMINAL_PLANNER_PERSONA,
            default_auto_commit=False,
            use_phases=True,
            audit_steps=(),
            answer_guard=True,
            allow_heredoc=True,
            command_limit_floor=2400,
            initial_probe_cmd="pwd && ls -la | head -60",
            return_final_answer=False,
        )
    if norm == "appworld":
        return _BenchmarkRuntimeSpec(
            benchmark="appworld",
            working_dir=working_dir or "/task",
            persona=_APPWORLD_PLANNER_PERSONA,
            default_auto_commit=False,
            use_phases=True,
            audit_steps=(),
            answer_guard=False,
            allow_heredoc=True,
            command_limit_floor=4000,
            initial_probe_cmd=None,
            return_final_answer=False,
        )
    if norm == "hotpotqa":
        return _BenchmarkRuntimeSpec(
            benchmark="hotpotqa",
            working_dir=None,
            persona=_HOTPOTQA_PLANNER_PERSONA,
            default_auto_commit=False,
            use_phases=False,
            audit_steps=(),
            answer_guard=False,
            allow_heredoc=False,
            command_limit_floor=0,
            initial_probe_cmd=None,
            return_final_answer=True,
        )
    # Default: preserve exact DeepSWE behavior.
    wd = working_dir or "/app"
    return _BenchmarkRuntimeSpec(
        benchmark="deepswe",
        working_dir=wd,
        persona=_PLANNER_PERSONA,
        default_auto_commit=True,
        use_phases=True,
        audit_steps=(6, 12, 18, 22),
        answer_guard=True,
        allow_heredoc=False,
        command_limit_floor=0,
        initial_probe_cmd="pwd && find . -maxdepth 2 -type f | head -80",
        return_final_answer=False,
    )


def _answer_search_violation(command: str) -> str | None:
    for pattern, reason in _ANSWER_SEARCH_PATTERNS:
        if pattern.search(command):
            return reason
    return None


def _json_object(text: str) -> dict:
    text = text.strip()
    fenced = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.S)
    candidates: list[dict] = []
    if fenced:
        try:
            parsed = json.loads(fenced.group(1))
            if isinstance(parsed, dict) and isinstance(parsed.get("commands"), list):
                candidates.append(parsed)
        except json.JSONDecodeError:
            pass
    decoder = json.JSONDecoder()
    for match in re.finditer(r"\{", text):
        try:
            value, _ = decoder.raw_decode(text[match.start() :])
        except json.JSONDecodeError:
            continue
        if isinstance(value, dict) and isinstance(value.get("commands"), list):
            candidates.append(value)
    if not candidates:
        raise ValueError(f"DSH emitted no command-plan JSON (chars={len(text)})")
    return candidates[-1]


def _successful_test_seen(history: list[dict]) -> bool:
    for item in history:
        for command, code in zip(item.get("commands", ()), item.get("return_codes", ())):
            if code == 0 and _TEST_PROBE.search(command):
                return True
    return False


def _protocol_fallback_plan(prompt: str, *, benchmark: str = "deepswe", working_dir: str | None = "/app") -> str:
    closing = "METACORSI RCA PHASE: CLOSE" in prompt
    if benchmark in {"deepswe", "swe_bench_pro"}:
        wd = working_dir or "/app"
        commands = [f"cd {wd} && git status --short", f"cd {wd} && git diff --check"]
    elif benchmark == "terminal_bench":
        commands = ["pwd && ls -la"]
    elif benchmark in {"appworld", "hotpotqa"}:
        commands = []
    else:
        commands = ["pwd"]
    return json.dumps(
        {
            "analysis": "Provider reasoning exhausted the output cap; preserve and validate the current state.",
            "commands": commands,
            "done": closing,
        }
    )


def _phase_directive(
    step: int,
    max_steps: int,
    history: list[dict] | None = None,
    command_limit: int = 1600,
    *,
    benchmark: str = "deepswe",
) -> str:
    history = history or []
    remaining = max_steps - step + 1
    if benchmark == "terminal_bench":
        if step <= max(2, max_steps // 6):
            phase = "DIAGNOSE"
            rule = "Inspect the filesystem, tools, configs, and exact task requirements before modifying anything."
        elif step <= max(6, max_steps // 2):
            phase = "EXECUTE"
            rule = "Implement the required files, commands, or services cleanly and directly."
        elif step <= max(10, int(max_steps * 0.8)):
            phase = "VERIFY"
            rule = "Test all required outputs, permissions, edge cases, and exit codes end-to-end."
        else:
            phase = "CLOSE"
            rule = "Stop broad exploration. Confirm all target files/outputs match exact requirements and finish."
        return (
            f"METACORSI RCA PHASE: {phase}; step={step}/{max_steps}; remaining={remaining}. "
            f"{rule}"
        )
    if benchmark == "appworld":
        if step <= max(2, max_steps // 6):
            phase = "INSPECT_APIS"
            rule = "List relevant apps/APIs via docs and inspect supervisor/account state before mutating anything."
        elif step <= max(8, int(max_steps * 0.65)):
            phase = "EXECUTE_WORKFLOW"
            rule = "Execute Python snippets via appworld_client.py execute; paginate all lists to completion and handle API constraints."
        elif step <= max(10, int(max_steps * 0.85)):
            phase = "VERIFY_STATE"
            rule = "Re-read modified resources to verify exact final state, edge cases, and no duplicate/missing records."
        else:
            phase = "CLOSE"
            rule = "Confirm the task state is complete, call supervisor.complete_task with the required answer if applicable, and set done=true."
        return (
            f"METACORSI RCA PHASE: {phase}; step={step}/{max_steps}; remaining={remaining}. "
            f"{rule}"
        )

    tested = _successful_test_seen(history)
    if step <= 4:
        phase = "DIAGNOSE"
        rule = (
            "Localize the residual counterexample and one causal decision point. "
            "Do not redesign the complete feature."
        )
    elif not tested and step <= 12:
        phase = "MATERIALIZE"
        rule = "Create a minimal vertical code slice now and wire its public export/registration/dispatch path."
    elif step <= 18:
        phase = "VERIFY"
        rule = "Run a focused end-to-end probe. Freeze working behavior and close only observed boundary gaps."
    else:
        phase = "CLOSE"
        rule = (
            "Stop broad exploration. Finish integration, run the smallest decisive test, and preserve a git checkpoint."
            if benchmark == "deepswe"
            else "Stop broad exploration. Finish integration, verify working-tree diff is clean, and run the smallest decisive test."
        )
    materialize = (
        f" During MATERIALIZE, use a direct edit command up to {command_limit} characters; "
        "do not spend a turn planning shell quoting."
        if phase == "MATERIALIZE"
        else ""
    )
    return (
        f"METACORSI RCA PHASE: {phase}; step={step}/{max_steps}; remaining={remaining}. "
        f"{rule} A successful shell command is not proof of capability; ensure an executable patch exists."
        f"{materialize}"
    )


def _detect_step_signals(
    benchmark: str,
    commands: list[str],
    return_codes: list[int],
    observation: str,
) -> tuple[bool, bool, bool]:
    """Return (test_passed, test_failed, edited) tailored to the active benchmark."""
    if benchmark == "deepswe":
        test_passed = any(
            code == 0 and bool(_TEST_PROBE.search(c))
            for c, code in zip(commands, return_codes)
        )
        test_failed = any(
            code != 0 and bool(_TEST_PROBE.search(c))
            for c, code in zip(commands, return_codes)
        )
        edited = any(bool(_CODE_EDIT_CMD.search(c)) for c in commands)
        return test_passed, test_failed, edited

    if benchmark == "swe_bench_pro":
        test_passed = any(
            code == 0 and bool(_TEST_PROBE.search(c))
            for c, code in zip(commands, return_codes)
        )
        test_failed = any(
            code != 0
            and (
                bool(_TEST_PROBE.search(c))
                or (
                    not _HARMLESS_SEARCH_CMD.search(c)
                    and bool(_CODE_DIAG_PATTERN.search(observation))
                )
            )
            for c, code in zip(commands, return_codes)
        )
        edited = any(bool(_CODE_EDIT_CMD.search(c)) for c in commands)
        return test_passed, test_failed, edited

    if benchmark == "terminal_bench":
        non_search_failed = any(
            code != 0 and not _HARMLESS_SEARCH_CMD.search(c)
            for c, code in zip(commands, return_codes)
        )
        diag_hit = bool(_TERMINAL_DIAG_PATTERN.search(observation))
        test_failed = bool(non_search_failed and diag_hit) or any(
            code != 0 and bool(_TEST_PROBE.search(c))
            for c, code in zip(commands, return_codes)
        )
        test_passed = (
            not test_failed
            and bool(commands)
            and all(code == 0 for code in return_codes)
            and any(
                bool(_TEST_PROBE.search(c)) or not _HARMLESS_SEARCH_CMD.search(c)
                for c in commands
            )
        )
        edited = any(bool(_CODE_EDIT_CMD.search(c)) for c in commands)
        return test_passed, test_failed, edited

    if benchmark == "appworld":
        has_error = bool(_APPWORLD_DIAG_PATTERN.search(observation))
        any_nonzero = any(code != 0 for code in return_codes)
        test_failed = bool(any_nonzero or has_error)
        ran_execute = any("execute" in c for c in commands)
        test_passed = bool(ran_execute and not test_failed and return_codes)
        edited = any(
            bool(_APPWORLD_MUTATE_CMD.search(c) or _CODE_EDIT_CMD.search(c))
            for c in commands
        )
        return test_passed, test_failed, edited

    if benchmark == "hotpotqa":
        has_diag = bool(_HOTPOTQA_DIAG_PATTERN.search(observation))
        any_nonzero = any(code != 0 for code in return_codes)
        test_failed = bool(any_nonzero or has_diag)
        test_passed = bool(
            commands and not test_failed and '"results"' in observation
        )
        edited = False
        return test_passed, test_failed, edited

    test_passed = bool(commands and all(code == 0 for code in return_codes))
    test_failed = any(code != 0 for code in return_codes)
    edited = any(bool(_CODE_EDIT_CMD.search(c)) for c in commands)
    return test_passed, test_failed, edited


def _extract_final_output(
    action: dict,
    *,
    return_final_answer: bool,
    fallback_analysis: str,
) -> str:
    if return_final_answer:
        for key in ("final_answer", "answer"):
            val = action.get(key)
            if val is None:
                continue
            if isinstance(val, (dict, list)):
                return json.dumps(val, ensure_ascii=False)
            text = str(val).strip()
            if text:
                return text
    return fallback_analysis


def _invoke_dsh_step(
    *,
    dsh_exe: str,
    profile: str,
    patch_default: Path,
    patch_materialize: Path,
    dsh_home: Path,
    logs_dir: Path,
    child_env: dict[str, str],
    prompt: str,
    session_id: str | None,
    call_timeout: int,
    command_limit: int,
    stateless_compiler: bool,
    step: int,
    benchmark: str = "deepswe",
    working_dir: str | None = "/app",
    allow_heredoc: bool = False,
) -> tuple[str, str | None, list[dict], list[dict]]:
    patch = (
        patch_materialize
        if "METACORSI RCA PHASE: MATERIALIZE" in prompt
        else patch_default
    )
    dsh_home.mkdir(parents=True, exist_ok=True)
    env = dict(child_env)
    env["DSH_HOME"] = str(dsh_home.resolve())

    request_prompt = prompt
    attempts: list[dict] = []
    step_model_calls: list[dict] = []
    final = ""
    proc = None
    saw_max_tokens = False
    solver_session_id = session_id
    formatter_mode = False
    solver_draft = ""
    transient_delays = (2.0, 5.0, 10.0)
    transient_retries_used = 0
    heredoc_note = "" if allow_heredoc else "No heredoc or markdown. "

    for attempt in range(3):
        while True:
            args = [dsh_exe, "--profile", profile, "--patch", str(patch), "--json"]
            active_session = None if formatter_mode else solver_session_id
            if active_session:
                args += ["--session-id", active_session]
            args.append("-")
            proc = subprocess.run(
                args,
                input=request_prompt,
                cwd=str(logs_dir),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=call_timeout,
                env=env,
            )
            parsed_final, new_session, events, calls = _parse_dsh_events(
                proc.stdout or "",
                call_prefix=f"step{step}-att{attempt + 1}",
            )
            for call in calls:
                call["call_id"] = f"step{step}:att{attempt + 1}:{call['call_id']}"
            step_model_calls.extend(calls)
            if not formatter_mode and new_session:
                solver_session_id = new_session
            if parsed_final:
                final = parsed_final
            output = (proc.stdout or "") + (proc.stderr or "")
            attempts.append(
                {
                    "attempt": attempt + 1,
                    "mode": "compiler" if formatter_mode else "solver",
                    "returncode": proc.returncode,
                    "events": events,
                    "stderr": proc.stderr,
                }
            )
            if (
                proc.returncode
                and not parsed_final
                and transient_retries_used < len(transient_delays)
                and _is_transient_dsh_error(output)
            ):
                time.sleep(transient_delays[transient_retries_used])
                transient_retries_used += 1
                continue
            break

        saw_max_tokens = saw_max_tokens or "max-tokens" in output
        valid_final = False
        if final:
            try:
                valid_final = isinstance(_json_object(final), dict)
            except (json.JSONDecodeError, ValueError):
                pass
        if valid_final:
            break
        if attempt < 2 and "max-tokens" in output:
            thinking = next(
                (
                    str(item.get("text") or "")
                    for item in reversed(events)
                    if item.get("type") == "thinking"
                ),
                "",
            )
            if thinking and not formatter_mode:
                solver_draft = thinking[-6000:]
            if stateless_compiler and solver_draft:
                formatter_mode = True
                request_prompt = (
                    "You are a stateless command-plan compiler, not a problem solver. "
                    "Convert the solver draft below into ONE immediately executable JSON object. "
                    "Do not re-analyze or explain. Schema: analysis <= 120 chars; commands has 1-3 "
                    f"strings each <= {command_limit} chars; done=false. {heredoc_note}"
                    "Compact python -c, printf, sed, or git apply is allowed.\n\nSOLVER DRAFT:\n"
                    + solver_draft
                )
            else:
                request_prompt = (
                    "Your previous response reached the output limit. Do not repeat analysis. "
                    "Return ONLY one complete JSON object: analysis <= 160 characters; commands "
                    f"has at most 3 strings and each string <= {command_limit} characters; done is boolean. "
                    f"{heredoc_note}Execute the smallest direct step now."
                )
            final = ""
            continue
        if attempt < 2:
            invalid_tail = final[-1800:]
            request_prompt = (
                "Your previous final was not valid JSON. Do not solve or analyze again. "
                "Return the SAME command plan as one strict JSON object with properly escaped "
                "backslashes and quotes; keys are analysis, commands, done. No markdown. "
                "Invalid final to repair:\n" + invalid_tail
            )
            final = ""
            continue
        break

    with (logs_dir / "dsh_raw.jsonl").open("a", encoding="utf-8") as fh:
        fh.write(
            json.dumps(
                {"step": step, "session_id": solver_session_id, "attempts": attempts},
                ensure_ascii=False,
            )
            + "\n"
        )
    try:
        valid_final = bool(final) and isinstance(_json_object(final), dict)
    except (json.JSONDecodeError, ValueError):
        valid_final = False
    if proc is None or not valid_final:
        if saw_max_tokens:
            return (
                _protocol_fallback_plan(
                    prompt, benchmark=benchmark, working_dir=working_dir
                ),
                solver_session_id,
                attempts,
                step_model_calls,
            )
        raise RuntimeError(
            f"DSH failed rc={getattr(proc, 'returncode', None)}; "
            f"stdout_tail={(getattr(proc, 'stdout', '') or '')[-600:]!r}; "
            f"stderr_tail={(getattr(proc, 'stderr', '') or '')[-600:]!r}"
        )
    return final, solver_session_id, attempts, step_model_calls


class DockerExecEnvironment:
    """Adapt `docker exec` into the same `exec(command, timeout_sec)` interface as Harbor."""

    def __init__(self, docker_fn, container_name: str, *, workdir: str = "/task"):
        self._docker = docker_fn
        self._container = container_name
        self._workdir = workdir

    async def exec(self, command: str, *, timeout_sec: int = 300):
        try:
            res = await self._docker(
                "exec",
                "--workdir",
                self._workdir,
                self._container,
                "/bin/sh",
                "-c",
                command,
                timeout=timeout_sec,
                check=False,
            )
        except TimeoutError:
            return SimpleNamespace(
                return_code=124,
                stdout="",
                stderr=f"Command timed out after {timeout_sec}s",
            )
        return SimpleNamespace(
            return_code=int(res.returncode),
            stdout=res.stdout or "",
            stderr=res.stderr or "",
        )


async def _audit_repo_candidate(exec_fn: Callable[..., Awaitable[Any]], working_dir: str) -> str:
    result = await exec_fn(
        f"cd {working_dir} && echo METACORSI_CANDIDATE_AUDIT && git status --short && "
        "git diff --stat && git log -1 --oneline",
        timeout_sec=60,
    )
    return (result.stdout or "") + (result.stderr or "")


async def _materialize_repo_candidate(
    exec_fn: Callable[..., Awaitable[Any]], working_dir: str, reason: str
) -> dict:
    command = (
        f"cd {working_dir} && "
        'if [ -n "$(git status --porcelain)" ]; then '
        "git config user.email metacorsi@localhost && "
        "git config user.name MetaCoRSI && git add -A && "
        f"git commit -m 'MetaCoRSI candidate checkpoint ({reason})'; "
        "fi; git status --short; git log -1 --oneline"
    )
    result = await exec_fn(command, timeout_sec=120)
    return {
        "reason": reason,
        "return_code": result.return_code,
        "output": ((result.stdout or "") + (result.stderr or ""))[-4000:],
    }


def _build_initial_step_prompt(
    spec: _BenchmarkRuntimeSpec,
    *,
    task_prompt: str,
    guidance_sections: str,
    observation: str,
    history: list[dict],
    phase_directive: str,
    command_limit: int,
    step: int,
) -> str:
    if spec.benchmark == "hotpotqa":
        return (
            "You are the Target Agent solving a HotpotQA fullwiki multi-hop retrieval task.\n"
            'Return ONLY one JSON object: {"analysis":"brief", "commands":["search \\"query\\" --top-k 5"], "done":false}.\n'
            "Use at most 3 search commands per turn. Each search returns article titles, sentences, and zero-based sentence_ids.\n"
            "When you have sufficient supporting evidence, return:\n"
            '{"analysis":"brief", "commands":[], "done":true, "final_answer":{"answer":"short answer","sp":[["Article Title",0],...]}}.\n'
            "Never use markdown.\n\n"
            f"TASK:\n{task_prompt}\n\n"
            + (f"{guidance_sections}\n\n" if guidance_sections else "")
            + f"RECENT OBSERVATION (step {step}):\n{observation[-12000:]}\n\n"
            + f"RECENT ACTION SUMMARY:\n{json.dumps(history[-5:], ensure_ascii=False)}"
        )

    if spec.benchmark == "appworld":
        return (
            "You are the Target Agent inside an isolated FlashRSI AppWorld trial.\n"
            "The AppWorld bridge runs inside an isolated container. You cannot access host files.\n"
            'Return ONLY one JSON object: {"analysis":"brief", "commands":["shell command"], "done":false}.\n'
            "Use at most 3 safe shell commands per turn, each no longer than "
            f"{command_limit} characters. Heredocs (e.g. <<'PY' ... PY) are allowed for appworld_client.py execute.\n"
            "Set done=true only after executing the full workflow, verifying state, and invoking the supervisor completion API. Never use markdown.\n\n"
            f"TASK:\n{task_prompt}\n\n"
            + (f"{guidance_sections}\n\n" if guidance_sections else "")
            + f"RECENT CONTAINER OBSERVATION (step {step}):\n{observation[-12000:]}\n\n"
            + f"RECENT ACTION SUMMARY:\n{json.dumps(history[-5:], ensure_ascii=False)}\n\n"
            + f"{phase_directive}"
        )

    if spec.benchmark == "terminal_bench":
        return (
            "You are the Target Agent inside an isolated FlashRSI/Harbor Terminal-Bench trial.\n"
            "The task runs inside an isolated Linux container. You cannot access the host workspace.\n"
            'Return ONLY one JSON object: {"analysis":"brief", "commands":["shell command"], "done":false}.\n'
            "Commands are executed in the task container. Use at most 3 safe shell commands per turn,\n"
            f"each no longer than {command_limit} characters. Inspect before editing and verify all requested files/outputs.\n"
            "Set done=true only after implementing and verifying the solution. Never use markdown.\n"
            "Never search for gold/reference solutions or hidden verifier tests.\n\n"
            f"TASK:\n{task_prompt}\n\n"
            + (f"{guidance_sections}\n\n" if guidance_sections else "")
            + f"RECENT CONTAINER OBSERVATION (step {step}):\n{observation[-12000:]}\n\n"
            + f"RECENT ACTION SUMMARY:\n{json.dumps(history[-5:], ensure_ascii=False)}\n\n"
            + f"{phase_directive}"
        )

    if spec.benchmark == "swe_bench_pro":
        wd = spec.working_dir or "/app"
        return (
            "You are the Target Agent inside an isolated FlashRSI/Harbor SWE-bench Pro trial.\n"
            f"The repository is at {wd} inside an isolated Docker environment. You cannot access the host workspace.\n"
            'Return ONLY one JSON object: {"analysis":"brief", "commands":["shell command"], "done":false}.\n'
            "Commands are executed in the task container. Use at most 3 safe shell commands per turn,\n"
            f"each no longer than {command_limit} characters. Inspect before editing; compact Python -c,\n"
            "printf, sed, or git apply commands are allowed; run focused tests.\n"
            f"Keep all code edits in {wd} (do not discard or stash changes; patch capture diffs {wd} automatically).\n"
            "Set done=true only after implementing and testing the requested fix. Never use markdown.\n"
            "Never search for gold/reference patches, hidden verifier tests, unreachable git objects,\n"
            f"or duplicate repository copies outside {wd}.\n\n"
            f"TASK:\n{task_prompt}\n\n"
            + (f"{guidance_sections}\n\n" if guidance_sections else "")
            + f"RECENT CONTAINER OBSERVATION (step {step}):\n{observation[-12000:]}\n\n"
            + f"RECENT ACTION SUMMARY:\n{json.dumps(history[-5:], ensure_ascii=False)}\n\n"
            + f"{phase_directive}"
        )

    # Exact DeepSWE prompt (backward-compatible)
    return (
        "You are the Target Agent inside a FlashRSI/Harbor DeepSWE trial.\n"
        "The real repository is in an isolated Docker environment. You cannot access it directly.\n"
        'Return ONLY one JSON object: {"analysis":"brief", "commands":["shell command"], "done":false}.\n'
        "Commands are executed in the task container. Use at most 3 safe shell commands per turn,\n"
        f"each no longer than {command_limit} characters. Inspect before editing; compact Python -c,\n"
        "printf, sed, or git apply commands are allowed; run focused tests.\n"
        "Set done=true only after implementing, testing, and committing the requested fix. Never use markdown.\n"
        "Never search for gold/reference patches, hidden verifier tests, unreachable git objects,\n"
        "or duplicate repository copies outside /app. Solve only from the public task, /app source,\n"
        "/app tests, dependency documentation/source, and outputs of commands you run yourself.\n\n"
        f"TASK:\n{task_prompt}\n\n"
        + (f"{guidance_sections}\n\n" if guidance_sections else "")
        + f"RECENT CONTAINER OBSERVATION (step {step}):\n{observation[-12000:]}\n\n"
        + f"RECENT ACTION SUMMARY:\n{json.dumps(history[-5:], ensure_ascii=False)}\n\n"
        + f"{phase_directive}"
    )


def _build_followup_step_prompt(
    spec: _BenchmarkRuntimeSpec,
    *,
    observation: str,
    history: list[dict],
    phase_directive: str,
    knowledge_update: str,
    command_limit: int,
    step: int,
) -> str:
    if spec.benchmark == "hotpotqa":
        return (
            "Continue the same HotpotQA retrieval task. Preserve verified facts and sentence IDs.\n"
            "Return ONLY one JSON object with analysis, commands, done, and (when done=true) "
            'final_answer={"answer":"short answer","sp":[["Title",0],...]}.\n'
            "Use at most 3 search commands.\n\n"
            f"SEARCH OBSERVATION (step {step}):\n"
            f"{observation[-16000:]}\n\n"
            "RUNTIME ACTION SUMMARY:\n"
            f"{json.dumps(history[-5:], ensure_ascii=False)}"
            f"{knowledge_update}"
        )

    label = {
        "deepswe": "DeepSWE",
        "swe_bench_pro": "SWE-bench Pro",
        "terminal_bench": "Terminal-Bench",
        "appworld": "AppWorld",
    }.get(spec.benchmark, spec.benchmark)
    return (
        f"Continue the same {label} task. The following is the newest output from commands\n"
        "executed in the isolated task environment. Preserve conclusions already established in this session.\n"
        "Return ONLY one JSON object with analysis, commands, and done. Use at most 3 commands,\n"
        f"each no longer than {command_limit} characters.\n\n"
        f"{phase_directive}\n\n"
        f"CONTAINER OBSERVATION (step {step}):\n"
        f"{observation[-16000:]}\n\n"
        "RUNTIME ACTION SUMMARY:\n"
        f"{json.dumps(history[-5:], ensure_ascii=False)}"
        f"{knowledge_update}"
    )


async def run_hosted_dsh_loop(
    *,
    target: Any,
    task: Any,
    prompt: str,
    exec_fn: Callable[..., Awaitable[Any]],
    logs_dir: Path,
    benchmark_name: str | None = None,
    working_dir: str | None = None,
    auto_commit_override: bool | None = None,
    command_timeout_sec: int = 900,
) -> tuple[Trajectory, dict]:
    """Execute a multi-step Hosted DSH + MetaCoRSI V26 SA-WM loop over any exec_fn."""
    config = target.config
    llm = config["llm"]
    model = llm["model_name"]
    api_key = _resolve_dsh_api_key(llm)
    base_url = _resolve_dsh_base_url(llm)
    dsh_exe = _resolve_dsh_cli(config, required=True)
    api = _model_api(llm)
    reasoning = llm.get("reasoning_effort") or llm.get("effort")
    child_env = _provider_only_env(dict(os.environ), api_key, base_url)
    resolved_benchmark = _resolve_benchmark_name(benchmark_name, target, task)
    spec = _benchmark_spec(resolved_benchmark, working_dir=working_dir)
    logs_dir.mkdir(parents=True, exist_ok=True)

    with (
        TemporaryDirectory(prefix="flashrsi-hosted-dsh-") as temporary,
        target.snapshot._export(full=True) as directory,
    ):
        runtime_root = Path(temporary).resolve()
        trial_key = hashlib.sha256(str(logs_dir.resolve()).encode()).hexdigest()[:16]
        dsh_home = runtime_root / f"dsh-{trial_key}"
        snap_cfg = _load_snapshot_config(directory)
        system_prompt, extra_guidance, skill_dirs = _render_snapshot_resources(
            directory
        )
        persona_prefix = "\n\n".join(filter(None, (spec.persona, system_prompt)))
        max_tokens = int(llm.get("max_tokens") or snap_cfg.get("max_tokens", 4096))
        materialize_tokens = int(
            snap_cfg.get("materialize_max_tokens", max(max_tokens, 8192))
        )
        patch_default = _write_cordis_patch(
            runtime_root / "dsh.default.patch.yml",
            model=model,
            max_tokens=max_tokens,
            api=api,
            reasoning_effort=reasoning,
            persona_prefix=persona_prefix,
            persona_suffix=extra_guidance,
            skill_dirs=skill_dirs,
            disable_host_tools=True,
        )
        patch_materialize = _write_cordis_patch(
            runtime_root / "dsh.materialize.patch.yml",
            model=model,
            max_tokens=materialize_tokens,
            api=api,
            reasoning_effort=reasoning,
            persona_prefix=persona_prefix,
            persona_suffix=extra_guidance,
            skill_dirs=skill_dirs,
            disable_host_tools=True,
        )

        if spec.initial_probe_cmd:
            initial = await exec_fn(spec.initial_probe_cmd, timeout_sec=60)
            observation = (initial.stdout or "") + (initial.stderr or "")
        else:
            observation = "Ready. Execute your first tool command."

        memory_rt = (
            await target.memory_runtime(
                task, directory, observation, benchmark=resolved_benchmark
            )
            if hasattr(target, "memory_runtime")
            else None
        )
        memory_context = memory_rt.prompt_context() if memory_rt is not None else ""

        base_steps = int(config.get("max_turns", snap_cfg.get("max_turns", 24)))
        extension_steps = int(
            config.get("max_extension", snap_cfg.get("max_extension", 6))
        )
        call_timeout = int(
            config.get("call_timeout", snap_cfg.get("call_timeout", 360))
        )
        command_limit = max(
            int(config.get("command_max_chars", snap_cfg.get("command_max_chars", 1600))),
            spec.command_limit_floor,
        )
        stateless_compiler = bool(
            config.get("stateless_compiler", snap_cfg.get("stateless_compiler", False))
        )
        use_phases = bool(snap_cfg.get("phase_directives", True)) and spec.use_phases
        if auto_commit_override is not None:
            auto_commit = bool(auto_commit_override)
        elif spec.benchmark == "deepswe":
            auto_commit = bool(snap_cfg.get("auto_commit", spec.default_auto_commit))
        else:
            auto_commit = bool(config.get("auto_commit", spec.default_auto_commit))
        profile = str(snap_cfg.get("profile", "headless"))

        max_steps = base_steps
        hard_max = base_steps + max(0, extension_steps)
        history: list[dict] = []
        messages: list[dict] = [
            {
                "type": "RunConfig",
                "config": _config_record(config),
                "snapshot_id": target.snapshot.id,
            }
        ]
        all_model_calls: list[dict] = []
        total_tool_calls = 0
        session_id: str | None = None
        materialization: dict | None = None
        completed = False
        final_analysis = ""
        final_output_text = ""

        knowledge_update = ""
        for step in range(1, hard_max + 1):
            if step > max_steps:
                if (
                    extension_steps > 0
                    and spec.benchmark in {"deepswe", "swe_bench_pro"}
                    and _successful_test_seen(history)
                ):
                    max_steps = hard_max
                    if history:
                        history[-1]["budget_extension"] = {
                            "from": base_steps,
                            "to": hard_max,
                            "reason": "materialized candidate has a successful focused test",
                        }
                else:
                    break
            if (
                spec.audit_steps
                and spec.working_dir
                and (step in spec.audit_steps or step == max_steps)
            ):
                observation += "\n\n" + await _audit_repo_candidate(
                    exec_fn, spec.working_dir
                )

            phase_directive = (
                _phase_directive(
                    step, max_steps, history, command_limit, benchmark=spec.benchmark
                )
                if use_phases
                else f"STEP {step}/{max_steps}."
            )
            if session_id:
                step_prompt = _build_followup_step_prompt(
                    spec,
                    observation=observation,
                    history=history,
                    phase_directive=phase_directive,
                    knowledge_update=knowledge_update,
                    command_limit=command_limit,
                    step=step,
                )
            else:
                guidance_sections = "\n\n".join(
                    filter(None, (extra_guidance, memory_context))
                )
                step_prompt = _build_initial_step_prompt(
                    spec,
                    task_prompt=prompt,
                    guidance_sections=guidance_sections,
                    observation=observation,
                    history=history,
                    phase_directive=phase_directive,
                    command_limit=command_limit,
                    step=step,
                )

            action = None
            parse_error = ""
            answer = ""
            for retry in range(4):
                retry_prompt = (
                    step_prompt
                    if retry == 0
                    else (
                        step_prompt
                        + "\n\nYour previous response was empty or not valid command-plan JSON ("
                        + parse_error
                        + "). Do not use tools or prose. Return the JSON object now."
                    )
                )
                answer, session_id, _, step_calls = await asyncio.to_thread(
                    _invoke_dsh_step,
                    dsh_exe=dsh_exe,
                    profile=profile,
                    patch_default=patch_default,
                    patch_materialize=patch_materialize,
                    dsh_home=dsh_home,
                    logs_dir=logs_dir,
                    child_env=child_env,
                    prompt=retry_prompt,
                    session_id=session_id,
                    call_timeout=call_timeout,
                    command_limit=command_limit,
                    stateless_compiler=stateless_compiler,
                    step=step,
                    benchmark=spec.benchmark,
                    working_dir=spec.working_dir,
                    allow_heredoc=spec.allow_heredoc,
                )
                all_model_calls.extend(step_calls)
                try:
                    action = _json_object(answer)
                    break
                except ValueError as exc:
                    parse_error = str(exc)
            if action is None:
                raise RuntimeError(
                    "DSH command-plan protocol failed after 4 attempts: " + parse_error
                )

            commands: list[str] = []
            for item in action.get("commands", []):
                if isinstance(item, str):
                    commands.append(item)
                elif isinstance(item, dict) and isinstance(item.get("command"), str):
                    commands.append(item["command"])
                if len(commands) == 3:
                    break

            outputs: list[str] = []
            return_codes: list[int] = []
            for command in commands:
                total_tool_calls += 1
                if spec.answer_guard:
                    violation = _answer_search_violation(command)
                    if violation:
                        return_codes.append(126)
                        outputs.append(
                            f"$ {command}\nrc=126\nMETACORSI ANSWER-ACCESS POLICY BLOCKED: {violation}. "
                            "Work only from public task resources and self-generated executions."
                        )
                        continue
                result = await exec_fn(command, timeout_sec=command_timeout_sec)
                return_codes.append(result.return_code)
                outputs.append(
                    f"$ {command}\nrc={result.return_code}\n{result.stdout or ''}\n{result.stderr or ''}"
                )
                if (
                    memory_rt is not None
                    and result.return_code == 0
                    and _TEST_PROBE.search(command)
                ):
                    memory_rt.focused_success = True

            observation = "\n".join(outputs) if outputs else "No command executed."
            step_test_passed, step_test_failed, step_edited = _detect_step_signals(
                spec.benchmark, commands, return_codes, observation
            )
            if memory_rt is not None and step_test_passed:
                memory_rt.focused_success = True

            rca_record = None
            if memory_rt is not None and (
                any(code != 0 for code in return_codes)
                or (spec.benchmark in {"appworld", "hotpotqa"} and step_test_failed)
            ):
                failed_cmd = next(
                    (c for c, code in zip(commands, return_codes) if code != 0),
                    commands[0] if commands else "",
                )
                failed_code = next((code for code in return_codes if code != 0), 1)
                diagnosis = await memory_rt.analyze_failure(
                    step, failed_cmd, failed_code, observation
                )
                rca_record = {
                    "control_mode": "rca_only",
                    "root_step": diagnosis.get("root_step"),
                    "root_kind": diagnosis.get("root_kind"),
                    "confidence": diagnosis.get("confidence"),
                    "explanation": diagnosis.get("explanation"),
                }
                observation += "\n\nMETACORSI RCA DIRECTIVE:\n" + json.dumps(
                    rca_record, ensure_ascii=False
                )

            if memory_rt is not None and getattr(memory_rt, "is_dynamic_sa", False):
                knowledge_update = await memory_rt.step_observation(
                    commands,
                    return_codes,
                    observation,
                    test_passed=step_test_passed,
                    test_failed=step_test_failed,
                    edited=step_edited,
                )
            else:
                knowledge_update = ""

            final_analysis = str(action.get("analysis") or "")
            candidate_output = _extract_final_output(
                action,
                return_final_answer=spec.return_final_answer,
                fallback_analysis=final_analysis,
            )
            if candidate_output:
                final_output_text = candidate_output

            step_record = {
                "step": step,
                "analysis": final_analysis,
                "commands": commands,
                "return_codes": return_codes,
                "done": bool(action.get("done")),
                "rca": rca_record,
            }
            history.append(step_record)
            messages.append(
                {
                    "role": "assistant",
                    "step": step,
                    "content": answer,
                    "analysis": final_analysis,
                    "commands": commands,
                    "done": bool(action.get("done")),
                }
            )
            messages.append(
                {
                    "role": "tool",
                    "name": "shell",
                    "step": step,
                    "commands": commands,
                    "return_codes": return_codes,
                    "content": observation[-16000:],
                    "rca": rca_record,
                }
            )
            if action.get("done"):
                history[-1]["completion"] = "accepted_without_regression_gate"
                if auto_commit and spec.working_dir:
                    materialization = await _materialize_repo_candidate(
                        exec_fn, spec.working_dir, "agent-done"
                    )
                completed = True
                break

        if not completed:
            if auto_commit and spec.working_dir:
                materialization = await _materialize_repo_candidate(
                    exec_fn, spec.working_dir, "step-budget-exhausted"
                )
            if history:
                history[-1]["completion"] = (
                    "step_budget_exhausted_candidate_checkpointed"
                )

        bridge_payload = {
            "benchmark": spec.benchmark,
            "model": model,
            "session_id": session_id,
            "max_steps": max_steps,
            "candidate_materialization": materialization,
            "history": history,
        }
        if memory_rt is not None:
            bridge_payload["grounding"] = (
                memory_rt.active_groundings
                if memory_rt.is_dynamic_sa
                else memory_rt.grounding.get("groundings", [])
            )
            bridge_payload["grounding_history"] = memory_rt.grounding_history
            bridge_payload["split_attractor_metrics"] = memory_rt.split_attractor_metrics
            bridge_payload["evolved_knowledge"] = memory_rt.grounding.get("prompt", "")
        (logs_dir / "dsh_bridge.json").write_text(
            json.dumps(bridge_payload, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        metadata = {
            "framework": target.name,
            "benchmark": spec.benchmark,
            "model": model,
            "steps": len(history),
            "history": history,
        }
        messages.append(
            {
                "type": "DSHExecution",
                "benchmark": spec.benchmark,
                "session_id": session_id,
                "steps": len(history),
                "max_steps": max_steps,
                "completed": completed,
                "candidate_materialization": materialization,
            }
        )
        if memory_rt is not None:
            messages.append(memory_rt.receipt())

        usage = _summarize_usage(
            all_model_calls,
            turns=len(history),
            tool_calls=total_tool_calls,
            session_id=session_id,
        )
        trajectory = Trajectory(
            status="finished",
            output=final_output_text or final_analysis or "Completed DSH execution",
            messages=tuple(messages),
            usage=usage,
        )
        return trajectory, metadata


async def run_hosted_dsh_text_task(
    target: Any,
    task: Any,
    prompt: str,
    *,
    benchmark_name: str | None = None,
) -> Trajectory:
    """Run headless host-side DSH (all host tools disabled) for supplied-context QA tasks."""
    config = target.config
    secrets = sorted(
        set(_secrets(os.environ) + _secrets(config)), key=len, reverse=True
    )
    resolved_benchmark = _resolve_benchmark_name(benchmark_name, target, task)
    record = {
        "type": "RunConfig",
        "config": _config_record(config),
        "snapshot_id": target.snapshot.id,
    }
    memory_rt = None
    full_prompt = prompt
    with target.snapshot._export(full=True) as directory:
        if hasattr(target, "memory_runtime"):
            memory_rt = await target.memory_runtime(
                task, directory, "", benchmark=resolved_benchmark
            )
            if memory_rt is not None:
                mem_ctx = memory_rt.prompt_context().strip()
                if mem_ctx:
                    full_prompt = (
                        f"{mem_ctx}\n\n"
                        "Use the optional memory hints above only if they agree with the provided context. "
                        "Return ONLY the concise answer requested by the task.\n\n"
                        f"{prompt}"
                    )
    result = await target.run(full_prompt, working_dir=None)
    extra_messages = [record, *result.messages]
    if memory_rt is not None:
        extra_messages.append(memory_rt.receipt())
    return Trajectory(
        status=result.status,
        output=_redact(result.output.strip(), secrets),
        messages=_redact(tuple(extra_messages), secrets),
        usage=_redact(result.usage, secrets),
        error_message=_redact(result.error_message, secrets),
    )


class HostedDSHBridge(BaseAgent):
    """DSH plans on the host; Harbor executes shell commands inside the task container."""

    working_dir: str | None = None
    benchmark_name: str | None = None
    auto_commit_override: bool | None = None

    @staticmethod
    def name() -> str:
        return "flashrsi-hosted-dsh"

    def version(self) -> str:
        return "2"

    async def setup(self, environment) -> None:
        self.logs_dir.mkdir(parents=True, exist_ok=True)

    async def run(self, instruction: str, environment, context) -> None:
        from flashrsi.integrations._hosted_miniagent import _TRIAL

        trial = _TRIAL.get()
        target = trial.agent
        bench = self.benchmark_name or getattr(trial, "benchmark_name", "") or None
        trajectory, metadata = await run_hosted_dsh_loop(
            target=target,
            task=trial.task,
            prompt=trial.prompt,
            exec_fn=environment.exec,
            logs_dir=self.logs_dir,
            benchmark_name=bench,
            working_dir=self.working_dir,
            auto_commit_override=self.auto_commit_override,
        )
        context.metadata = metadata
        trial.trajectory = trajectory
