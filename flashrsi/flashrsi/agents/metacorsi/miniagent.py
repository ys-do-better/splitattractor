"""Structured MetaCoRSI memory for the common hosted MiniAgent runtime."""

import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

from flashrsi._records import _credential_key
from flashrsi.agents.metacorsi import _NATIVE, MetaCoRSITarget, copy_active_memory
from flashrsi.agents.miniagent import MiniAgent
from flashrsi.agents.miniagent.runtime.workspace import Middleware

_FOCUSED = re.compile(
    r"\b(pytest|go test|cargo test|npm test|pnpm test|yarn test|"
    r"tox|unittest|make\s+(?:\w*test\w*))\b"
)

_EDIT_CMD = re.compile(
    r"(?:\bgit\s+apply\b|\bsed\s+-i\b|\bpython3?\s+-c\b.*(?:write_text|open\s*\(|replace)|"
    r"\bcat\s+<<|\bprintf\b.*>\s*\S+|\bpatch\b)",
    re.I | re.S,
)

_DYNAMIC_SA_POLICIES = {
    "split_attractor_v24",
    "naive_latch_v24",
    "split_attractor_v25_lenient",
    "local_only_v25",
    "v25_ablate_no_diag_gate",
    "v25_ablate_no_prefilter",
    "v25_ablate_no_downweight",
    "v27_bcp_plasticity",
    "v27_bcp_full",
    "bcp_ablate_plain_score",
}

_GENERIC_DIAGNOSTIC_SIGNAL = re.compile(
    r"(?:Traceback \(most recent call last\):|AssertionError\b|APIError\b|ValidationError\b|"
    r"PermissionError\b|status_code\s*[:=]\s*[45]\d\d|\bHTTP\s+[45]\d\d\b|"
    r"\"error\"\s*:|Permission denied|command not found|No such file or directory|"
    r"\"results\"\s*:\s*\[\s*\]|no results found|0 results|conflicting evidence|ambiguous entity|needs disambiguation|"
    r"Nothing happens|Invalid action|is closed|is locked|FAILED\b|FAIL:|panic:)",
    re.I,
)


def _normalize_bench(name: str | None) -> str:
    value = str(name or "").strip().lower()
    if value.startswith("terminal_bench") or value.startswith("terminal-bench"):
        return "terminal_bench"
    if value.startswith("swe_bench_pro") or value.startswith("swe-bench-pro"):
        return "swe_bench_pro"
    if value.startswith("swe_bench") or value.startswith("swe-bench"):
        return "swe_bench"
    if value.startswith("appworld"):
        return "appworld"
    if value.startswith("bfcl"):
        return "bfcl"
    if value.startswith("hotpotqa"):
        return "hotpotqa"
    if value.startswith("deepswe"):
        return "deepswe"
    return value


def _resolve_project_dir(config) -> Path:
    explicit = config.get("project_dir") or os.environ.get("METACORSI_PROJECT_DIR")
    candidates = []
    if explicit:
        base = Path(explicit).expanduser().resolve()
        candidates.extend([base, base / "metacorsi"])
    else:
        here = Path(__file__).resolve()
        for parent in here.parents:
            candidates.extend([parent / "metacorsi", parent / "metacorsi/metacorsi"])
    for candidate in candidates:
        if (candidate / "metacorsi/knowledge/evolution.py").is_file():
            return candidate.resolve()
    if explicit:
        raise ValueError("agent.project_dir does not contain MetaCoRSI evolution")
    raise ValueError("Set agent.project_dir to the MetaCoRSI source")


class MemoryRuntime:
    def __init__(self, target, task, memory, grounding, evidence, *, benchmark_name: str = ""):
        self.target = target
        self.ltm_policy = grounding.get(
            "ltm_policy", target.config.get("ltm_policy", "modular_reverse_v23")
        )
        self.memory_strategy = grounding.get(
            "memory_strategy", target.config.get("memory_strategy", "cls_dual_store")
        )
        self.benchmark = _normalize_bench(
            benchmark_name
            or target.config.get("benchmark")
            or getattr(task, "benchmark", "")
        )
        self.allow_cross_benchmark = bool(
            target.config.get("allow_cross_benchmark", False)
        )
        self.is_dynamic_sa = self.ltm_policy in _DYNAMIC_SA_POLICIES
        self.base = {
            "memory": str(memory),
            "question": task.question,
            "task_id": task.task_id,
            "ltm_policy": self.ltm_policy,
            "memory_strategy": self.memory_strategy,
            "benchmark": self.benchmark,
            "allow_cross_benchmark": self.allow_cross_benchmark,
            "max_steps": target.config.get("max_turns", 30),
        }
        self.grounding = grounding
        self.evidence = evidence
        self.rca = []
        self.focused_success = False
        self.system = None
        self.injection_bytes = 0

        # Dynamic Split-Attractor Mutable Working-Memory Slot state
        self.wm_state = grounding.get("wm_state")
        self.base_bundle_prompt = grounding.get(
            "base_bundle_prompt", grounding.get("prompt", "")
        )
        self.active_slot = grounding.get("slot_text", "")
        self.pending_retraction_notice = grounding.get("retraction_notice", "")
        self.grounding_history = (
            [grounding["step_result"]] if grounding.get("step_result") else []
        )
        self.split_attractor_metrics = grounding.get("split_attractor_metrics")
        self.active_groundings = list(grounding.get("groundings") or ())
        self._recent_observations = []
        self._active_failure_anchor = ""
        self._anchor_age = 0
        self._anchor_ttl = 2
        self._edited_since_latch = False
        self._stagnation_steps = 0

        self.middleware = Middleware(
            name=(
                "metacorsi_v25_dynamic"
                if self.is_dynamic_sa
                else "metacorsi_v23"
            ),
            before_llm=self.before_llm,
            after_tool=self.after_tool,
        )

    def _render_diagnostic_window(self) -> str:
        parts = []
        joined_recent = "\n".join(self._recent_observations)
        if self._active_failure_anchor and self._active_failure_anchor not in joined_recent:
            parts.append("METACORSI_UNRESOLVED_FAILURE_ANCHOR\n" + self._active_failure_anchor)
        parts.extend(self._recent_observations)
        return "\n".join(parts)[-16000:]

    async def before_llm(self, messages, ctx):
        if self.system is None:
            self.system = messages[0]["content"]
        budget = self.target.config.get("max_turns", 30)
        bench = self.benchmark or "deepswe"
        if bench == "deepswe":
            base = min(budget, 24)
            ctx.max_turns = budget if self.focused_success else base
            if ctx.turn <= 4:
                stage = "DIAGNOSE. Locate the first causal decision point."
            elif ctx.turn <= 12 and not self.focused_success:
                stage = "MATERIALIZE. Implement and wire a minimal vertical slice."
            elif ctx.turn <= 18:
                stage = "VERIFY. Run a focused test and fix observed boundaries."
            else:
                stage = "CLOSE. Finish integration, run decisive tests and commit according to the task."
        elif bench in {"swe_bench", "swe_bench_pro"}:
            ctx.max_turns = budget
            if ctx.turn <= 4:
                stage = "DIAGNOSE. Reproduce the issue and locate the minimal root cause."
            elif ctx.turn <= max(8, budget // 2):
                stage = "PATCH. Apply a minimal fix and verify with focused repository tests."
            else:
                stage = "VERIFY. Run regression checks and ensure working tree changes are clean."
        elif bench == "terminal_bench":
            ctx.max_turns = budget
            if ctx.turn <= 4:
                stage = "INSPECT. Check environment state, inputs, and exact task requirements."
            elif ctx.turn <= max(8, budget // 2):
                stage = "EXECUTE. Build or modify the required artifacts step by step."
            else:
                stage = "VERIFY. Validate outputs, exit codes, and edge cases directly."
        elif bench in {"appworld", "bfcl"}:
            ctx.max_turns = budget
            if ctx.turn <= 3:
                stage = "DISCOVER. Inspect available APIs, schemas, and current state before mutating."
            else:
                stage = "EXECUTE_AND_VERIFY. Handle pagination, errors, and state checks carefully before finishing."
        else:
            ctx.max_turns = budget
            stage = ""

        if self.is_dynamic_sa:
            # Mutable Working-Memory Slot: overwrite/clear in-place on every turn so
            # retracted hypotheses are physically removed from the system message.
            slot_sections = [self.active_slot] if self.active_slot else []
            if self.pending_retraction_notice:
                slot_sections.append(self.pending_retraction_notice)
                self.pending_retraction_notice = ""
            memory = "\n\n".join(
                filter(
                    None,
                    (
                        self.grounding.get("k7_context"),
                        self.base_bundle_prompt.strip(),
                        *slot_sections,
                        "\n".join(self.grounding.get("processor_policy", ())),
                    ),
                )
            )
        else:
            memory = "\n\n".join(
                filter(
                    None,
                    (
                        self.grounding.get("k7_context"),
                        self.grounding["prompt"].strip(),
                        "\n".join(self.grounding.get("processor_policy", ())),
                    ),
                )
            )
        self.injection_bytes = len(memory.encode("utf-8"))
        sections = [self.system]
        if memory.strip():
            sections.append(memory)
        if stage:
            sections.append(
                f"MetaCoRSI phase: {stage}\nTurn {ctx.turn} of {ctx.max_turns}."
            )
        messages[0] = {
            "role": "system",
            "content": "\n\n".join(sections),
        }
        return messages

    async def after_tool(self, name, args, result, ctx):
        text_result = result if isinstance(result, str) else json.dumps(result, ensure_ascii=False)
        observation = None
        if name == "shell":
            try:
                observation = json.loads(text_result)
            except (ValueError, TypeError):
                observation = None

        code = observation.get("exit_code") if isinstance(observation, dict) else None
        command = (args or {}).get("command", "") if isinstance(args, dict) else ""
        is_test_cmd = bool(command and _FOCUSED.search(command))
        test_passed = bool(code == 0 and is_test_cmd)
        test_failed = bool(isinstance(code, int) and code != 0 and is_test_cmd)
        edited = bool(
            (command and _EDIT_CMD.search(command))
            or name in {"edit", "write", "write_file", "edit_file", "apply_patch"}
        )

        if test_passed:
            self.focused_success = True
            ctx.max_turns = self.target.config.get("max_turns", 30)

        hook_return = None
        rca_text = ""
        if name == "shell" and isinstance(observation, dict):
            if type(code) is not int or code == 0:
                hook_return = {
                    "metadata": {
                        "exit_code": code,
                        "timed_out": observation.get("timed_out"),
                    }
                }
            else:
                diagnosis = await self.target.native(
                    "analyze",
                    {
                        **self.base,
                        "command": command,
                        "observation": text_result,
                    },
                )
                self.rca.append({"turn": ctx.turn, "exit_code": code, "diagnosis": diagnosis})
                rca_text = "\nMETACORSI RCA: " + str(diagnosis.get("explanation") or "")
                hook_return = {
                    "metadata": {"exit_code": code, "root_step": diagnosis["root_step"]},
                    "result": text_result + "\nMetaCoRSI RCA: " + diagnosis["explanation"],
                }

        if self.is_dynamic_sa:
            gate_active = bool(self.wm_state and int(self.wm_state.get("gate", 0)) == 1)
            if edited and gate_active:
                self._edited_since_latch = True
            body = (
                str(observation.get("output") or text_result)
                if isinstance(observation, dict)
                else text_result
            )
            has_generic_diag = bool(_GENERIC_DIAGNOSTIC_SIGNAL.search(body))
            is_diag_failure = bool(
                test_failed or (isinstance(code, int) and code != 0) or has_generic_diag
            )
            explicit_counter = bool(
                gate_active
                and (self._edited_since_latch or edited)
                and (test_failed or (name != "shell" and has_generic_diag))
            )
            ordinary_failure = bool(
                isinstance(code, int) and code != 0 and not test_failed
            )
            if test_passed:
                self._stagnation_steps = 0
                self._active_failure_anchor = ""
                self._anchor_age = 0
            elif explicit_counter or (is_diag_failure and gate_active):
                self._stagnation_steps += 1

            obs_entry = f"[tool={name}] {command}\n{body}{rca_text}".strip()
            if test_failed:
                obs_entry = "METACORSI_CONFIRMED_FAILURE_EVIDENCE\n" + obs_entry
            clipped = obs_entry[-10000:]
            self._recent_observations.append(clipped)
            if len(self._recent_observations) > 2:
                self._recent_observations = self._recent_observations[-2:]
            if test_failed or has_generic_diag:
                self._active_failure_anchor = clipped[-6000:]
                self._anchor_age = 0
            elif self._active_failure_anchor:
                self._anchor_age += 1
                if self._anchor_age > self._anchor_ttl:
                    self._active_failure_anchor = ""
                    self._anchor_age = 0

            live_window = self._render_diagnostic_window()
            step_payload = await self.target.native(
                "step_wm",
                {
                    **self.base,
                    "evidence": live_window,
                    "has_live_evidence": bool(live_window.strip()),
                    "wm_state": self.wm_state,
                    "explicit_counterevidence": explicit_counter,
                    "stagnation_steps": self._stagnation_steps,
                    "ordinary_command_failure": ordinary_failure,
                },
            )
            self.wm_state = step_payload.get("wm_state")
            self.active_slot = step_payload.get("slot_text", "")
            if step_payload.get("retraction_notice"):
                self.pending_retraction_notice = step_payload["retraction_notice"]
            step_res = step_payload.get("step_result") or {}
            self.grounding_history.append(step_res)
            self.split_attractor_metrics = step_payload.get("split_attractor_metrics")
            transition = step_res.get("transition")
            if transition == "disinhibitory_write":
                self._edited_since_latch = False
                self._stagnation_steps = 0
            elif transition == "reinhibitory_erase":
                self._edited_since_latch = False
                self._stagnation_steps = 0
                self._active_failure_anchor = ""
                self._anchor_age = 0
                self._recent_observations.clear()
            if step_payload.get("groundings"):
                self.active_groundings = list(step_payload["groundings"])
            elif transition == "reinhibitory_erase":
                self.active_groundings = []

        return hook_return

    def receipt(self):
        return {
            "type": "MetaCoRSIMemory",
            "strategy": self.memory_strategy,
            "policy": self.ltm_policy,
            "benchmark": self.benchmark,
            "version": self.grounding["version"],
            "groundings": (
                self.active_groundings
                if self.is_dynamic_sa
                else self.grounding["groundings"]
            ),
            "grounding_history": self.grounding_history,
            "split_attractor_metrics": self.split_attractor_metrics,
            "initial_evidence": self.evidence,
            "initial_retrieval": self.grounding["prompt"],
            "working_memory": self.grounding.get("working_memory"),
            "repository_probe_count": 1,
            "injection_bytes_per_call": self.injection_bytes,
            "rca": self.rca,
            "focused_test_seen": self.focused_success,
        }


class MetaCoRSIMiniAgent(MiniAgent):
    name = "metacorsi_miniagent"
    description = "MiniAgent with host-side MetaCoRSI CLS memory and RCA."
    native = MetaCoRSITarget.native

    def __init__(self, config):
        if config.get("source_dir"):
            raise ValueError("MetaCoRSI MiniAgent uses bundled MiniAgent resources")
        self.project = _resolve_project_dir(config)
        self.python = (
            Path(config.get("python") or sys.executable).expanduser().absolute()
        )
        budget = config.get("max_turns", 30)
        if type(budget) is not int or not 1 <= budget <= 100:
            raise ValueError(
                "MetaCoRSI MiniAgent max_turns must be an integer from 1 to 100"
            )
        scope = config.get("evaluation_scope", "heldout")
        if scope not in {"heldout", "historical"}:
            raise ValueError("agent.evaluation_scope must be heldout or historical")
        harbor = {**config.get("harbor", {}), "hosted_miniagent": True}
        llm = dict(config.get("llm") or {})
        if not llm.get("api_key"):
            fallback_key = (
                os.environ.get("FLASHRSI_AGENT_API_KEY")
                or os.environ.get("METACORSI_DSH_API_KEY")
            )
            if fallback_key:
                llm["api_key"] = fallback_key
        cfg = {**config, "max_turns": budget, "harbor": harbor}
        if llm:
            cfg["llm"] = llm
        stock = MiniAgent({}).snapshot
        with stock._export(full=True) as directory, TemporaryDirectory() as temporary:
            path = Path(temporary)
            shutil.copytree(directory, path, dirs_exist_ok=True)
            components = Path(sys.modules[MiniAgent.__module__].__file__).with_name(
                "components.yaml"
            )
            (path / "components.yaml").write_text(
                components.read_text() + "\nmemory:\n  - memory/**\n"
            )
            seed = config.get("knowledge_dir")
            if seed:
                copy_active_memory(seed, path / "memory")
            env = {
                key: value
                for key, value in os.environ.items()
                if not _credential_key(key) and not key.startswith("METACORSI_")
            }
            env.update(
                PYTHONPATH=os.pathsep.join(
                    str(p) for p in (self.project, self.project / "vendor/rca-repair")
                ),
                PYTHONDONTWRITEBYTECODE="1",
                PYTHONUTF8="1",
            )
            operation = "normalize_seed" if seed else "seed"
            result = subprocess.run(
                [str(self.python), str(_NATIVE), operation],
                input=json.dumps({"memory": str(path / "memory")}),
                text=True,
                capture_output=True,
                env=env,
                timeout=30,
                check=False,
            )
            if result.returncode:
                detail = result.stderr.strip().splitlines()
                raise ValueError(
                    "Cannot initialize MiniAgent memory"
                    + (f": {detail[-1]}" if detail else "")
                )
            super().__init__({**cfg, "source_dir": str(path)})
        del self.config["source_dir"]

    async def _run(self, prompt, working_dir=None):
        raise ValueError(
            "Use MetaCoRSI MiniAgent through a hosted FlashRSI benchmark integration"
        )

    async def check_native(self, *, snapshot=None, forbidden_tasks=()):
        with (snapshot or self.snapshot)._export(full=True) as directory:
            inspected = await self.native(
                "inspect", {"memory": str(directory / "memory")}
            )
        if self.config.get("evaluation_scope", "heldout") == "heldout":
            forbidden_ids = set()
            for task in forbidden_tasks:
                forbidden_ids.add(task.task_id)
                forbidden_ids.add(task.task_id.removeprefix("datacurve/"))
            overlap = set(inspected["tasks"]).intersection(forbidden_ids)
            if overlap:
                raise ValueError(
                    f"Held-out tasks appear in memory: {', '.join(sorted(overlap))}"
                )
        return inspected

    async def memory_runtime(self, task, directory, shell=None, *, benchmark_name=""):
        memory = directory / "memory"
        resolved_bench = _normalize_bench(
            benchmark_name
            or self.config.get("benchmark")
            or getattr(task, "benchmark", "")
        )
        evidence = ""
        if shell is not None and resolved_bench not in {"appworld", "bfcl", "hotpotqa"}:
            output = await shell(
                {"command": "pwd && find . -maxdepth 2 -type f | head -80"}, None
            )
            evidence = json.loads(output)["output"]
        ltm_policy = self.config.get("ltm_policy", "modular_reverse_v23")
        payload = {
            "memory": str(memory),
            "task_id": task.task_id,
            "question": task.question,
            "ltm_policy": ltm_policy,
            "memory_strategy": self.config.get("memory_strategy", "cls_dual_store"),
            "benchmark": resolved_bench,
            "allow_cross_benchmark": bool(
                self.config.get("allow_cross_benchmark", False)
            ),
            "max_steps": self.config.get("max_turns", 30),
        }
        if ltm_policy in _DYNAMIC_SA_POLICIES:
            grounding = await self.native(
                "step_wm",
                {
                    **payload,
                    "evidence": "",
                    "has_live_evidence": False,
                    "include_context": True,
                },
            )
        else:
            grounding = await self.native(
                "ground",
                {
                    **payload,
                    "evidence": evidence,
                },
            )
        return MemoryRuntime(
            self,
            task,
            memory,
            grounding,
            evidence,
            benchmark_name=resolved_bench,
        )
