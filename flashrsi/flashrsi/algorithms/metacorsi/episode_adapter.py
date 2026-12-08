"""Translate trusted FlashRSI verifier events into native MetaCoRSI episode inputs."""

from __future__ import annotations

import hashlib
import json
import re
import time
from collections.abc import Mapping
from pathlib import Path


def _plain(value):
    if isinstance(value, Mapping):
        return {str(k): _plain(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_plain(item) for item in value]
    return value


def _compact(text: str, limit: int = 320) -> str:
    return re.sub(r"\s+", " ", str(text or "")).strip()[:limit]


def _extract_trace_and_failures(trajectory) -> tuple[str, list[str]]:
    steps: list[str] = []
    seen: set[str] = set()
    failures: list[str] = []
    for item in trajectory.messages:
        if not isinstance(item, Mapping):
            continue
        if item.get("role") == "assistant" and item.get("analysis"):
            analysis = _compact(item["analysis"], 260)
            if analysis and analysis.lower() not in seen:
                seen.add(analysis.lower())
                steps.append(analysis)
        elif item.get("role") == "tool":
            codes = item.get("return_codes") or ()
            content = str(item.get("content") or "")
            if any(code != 0 for code in codes) or '"error"' in content or "APIError" in content:
                snippet = _compact(content[-400:], 360)
                if snippet and len(failures) < 6:
                    failures.append(snippet)
    return _compact(" -> ".join(steps[-6:]), 1500), failures


def _deepswe_episode(trajectory, snapshot_id: str) -> dict | None:
    task = trajectory.task
    verifier = trajectory.messages[-1]
    if (
        verifier.get("type") != "HarborVerifier"
        or verifier.get("verifier_environment_mode") != "separate"
        or verifier.get("trial_id") is None
        or verifier.get("error")
        or verifier.get("exception_type")
        or verifier.get("task_id") != task.task_id
        or not task.metadata.get("task_checksum")
        or verifier.get("task_checksum") != task.metadata["task_checksum"]
        or verifier.get("snapshot_id") != snapshot_id
    ):
        return None
    rewards = verifier.get("rewards") or {}
    reward = rewards.get("reward")
    if type(reward) not in (int, float) or not 0 <= reward <= 1:
        return None
    counts = {
        key: rewards.get(key)
        for key in ("f2p_passed", "f2p_total", "p2p_passed", "p2p_total")
    }
    # Native distillation requires counts. A missing group is not evidence of zero.
    if any(type(value) is not int for value in counts.values()) or any(
        not 0 <= counts[f"{kind}_passed"] <= counts[f"{kind}_total"]
        for kind in ("f2p", "p2p")
    ):
        return None
    archive = (verifier.get("artifacts") or {}).get("directory")
    if not archive:
        return None
    root = Path(archive).resolve()
    result = root / "result.json"
    if not result.is_file() or result.is_symlink():
        return None
    native = json.loads(result.read_bytes())
    if (
        native.get("task_name") != task.task_id
        or native.get("task_checksum") != task.metadata["task_checksum"]
        or native.get("exception_info")
        or native.get("id") != verifier["trial_id"]
        or (native.get("verifier_result") or {}).get("rewards") != rewards
    ):
        return None
    runtime = next(
        (item for item in trajectory.messages if item.get("type") == "MetaCoRSIMemory"),
        {},
    )
    patch = root / "artifacts/logs/artifacts/model.patch"
    data = patch.read_bytes() if patch.is_file() and not patch.is_symlink() else b""
    trace, _ = _extract_trace_and_failures(trajectory)
    return {
        "task": task.task_id.removeprefix("datacurve/"),
        "benchmark": "deepswe",
        "reward": reward,
        **counts,
        "patch": data.decode("utf-8", errors="replace"),
        "patch_sha256": hashlib.sha256(data).hexdigest() if data else None,
        "source": str(root),
        "observed_at": result.stat().st_mtime,
        "steps": trajectory.usage.get("turns", 0),
        "groundings": _plain(runtime.get("groundings", [])),
        "grounding_history": _plain(runtime.get("grounding_history", [])),
        "execution_trace": trace,
        "final_analysis": trajectory.output,
    }


def verified_episode(
    trajectory,
    snapshot_id: str,
    *,
    benchmark_name: str = "deepswe",
    primary_metric: str = "reward",
) -> dict | None:
    """Convert a graded, independently verified Trajectory into a MetaCoRSI episode."""
    task = trajectory.task
    if task is None or not trajectory.messages:
        return None

    bench = (benchmark_name or "deepswe").strip().lower()
    if bench == "deepswe":
        if trajectory.status != "finished":
            return None
        return _deepswe_episode(trajectory, snapshot_id)

    runtime = next(
        (
            item
            for item in trajectory.messages
            if isinstance(item, Mapping) and item.get("type") == "MetaCoRSIMemory"
        ),
        {},
    )
    trace, tool_failures = _extract_trace_and_failures(trajectory)
    verifier = (
        trajectory.messages[-1] if isinstance(trajectory.messages[-1], Mapping) else {}
    )

    if bench == "terminal_bench":
        if trajectory.status != "finished":
            return None
        if (
            verifier.get("type") != "HarborVerifier"
            or verifier.get("error")
            or verifier.get("exception_type")
            or verifier.get("task_id") != task.task_id
            or verifier.get("snapshot_id") != snapshot_id
        ):
            return None
        expected_chk = task.metadata.get("task_checksum")
        if expected_chk and verifier.get("task_checksum") != expected_chk:
            return None
        rewards = verifier.get("rewards") or {}
        reward = rewards.get("reward")
        if type(reward) not in (int, float) or not 0 <= reward <= 1:
            return None
        failures = list(tool_failures)
        if reward < 1:
            tail = _compact(
                str(verifier.get("stderr") or verifier.get("stdout") or "")[-500:], 420
            )
            if tail:
                failures.insert(0, tail)
        source = (verifier.get("artifacts") or {}).get("directory") or f"terminal_bench:{task.task_id}"
        return {
            "task": task.task_id,
            "benchmark": "terminal_bench",
            "reward": float(reward),
            "f2p_passed": int(reward >= 1),
            "f2p_total": 1,
            "p2p_passed": 1,
            "p2p_total": 1,
            "patch": "",
            "patch_sha256": None,
            "source": str(source),
            "failed_tests": failures[:8],
            "observed_at": time.time(),
            "steps": trajectory.usage.get("turns", 0),
            "groundings": _plain(runtime.get("groundings", [])),
            "grounding_history": _plain(runtime.get("grounding_history", [])),
            "execution_trace": trace,
            "final_analysis": trajectory.output,
        }

    if bench == "swe_bench_pro":
        if (
            verifier.get("type") != "SWEBenchProVerifier"
            or verifier.get("official_evaluation_performed") is not True
            or verifier.get("task_id") != task.task_id
            or type(verifier.get("resolved")) is not bool
        ):
            return None
        expected_chk = task.metadata.get("task_checksum")
        if expected_chk and verifier.get("task_checksum") != expected_chk:
            return None
        resolved = bool(verifier["resolved"])
        patch_text = str(verifier.get("model_patch") or "")
        patch_sha = verifier.get("patch_sha256")
        if patch_text and not patch_sha:
            patch_sha = hashlib.sha256(patch_text.encode("utf-8")).hexdigest()
        source = (
            (verifier.get("regrade_artifacts") or {}).get("directory")
            or (verifier.get("solve_artifacts") or {}).get("directory")
            or f"swe_bench_pro:{task.task_id}"
        )
        return {
            "task": task.task_id,
            "benchmark": "swe_bench_pro",
            "reward": float(resolved),
            "f2p_passed": int(resolved),
            "f2p_total": 1,
            "p2p_passed": 1,
            "p2p_total": 1,
            "patch": patch_text,
            "patch_sha256": patch_sha if patch_text else None,
            "source": str(source),
            "failed_tests": tool_failures[:8],
            "observed_at": time.time(),
            "steps": trajectory.usage.get("turns", 0),
            "groundings": _plain(runtime.get("groundings", [])),
            "grounding_history": _plain(runtime.get("grounding_history", [])),
            "execution_trace": trace,
            "final_analysis": trajectory.output,
        }

    if bench == "appworld":
        if trajectory.status != "finished":
            return None
        if (
            verifier.get("type") != "AppWorldVerifier"
            or verifier.get("official_evaluation_performed") is not True
            or verifier.get("task_id") != task.task_id
            or verifier.get("snapshot_id") != snapshot_id
            or type(verifier.get("success")) is not bool
        ):
            return None
        expected_chk = task.metadata.get("task_checksum")
        if expected_chk and verifier.get("task_checksum") != expected_chk:
            return None
        success = bool(verifier["success"])
        return {
            "task": task.task_id,
            "benchmark": "appworld",
            "reward": float(success),
            "f2p_passed": int(success),
            "f2p_total": 1,
            "p2p_passed": 1,
            "p2p_total": 1,
            "patch": "",
            "patch_sha256": None,
            "source": f"appworld:{task.task_id}",
            "failed_tests": tool_failures[:8],
            "observed_at": time.time(),
            "steps": trajectory.usage.get("turns", 0),
            "groundings": _plain(runtime.get("groundings", [])),
            "grounding_history": _plain(runtime.get("grounding_history", [])),
            "execution_trace": trace,
            "final_analysis": trajectory.output,
        }

    if bench == "swe_bench":
        if trajectory.status != "finished":
            return None
        if (
            verifier.get("type") != "SWEBenchVerifier"
            or verifier.get("task_id") != task.task_id
            or type(verifier.get("resolved")) is not bool
        ):
            return None
        expected_chk = task.metadata.get("task_checksum")
        if expected_chk and verifier.get("task_checksum") != expected_chk:
            return None
        resolved = bool(verifier["resolved"])
        patch_event = next(
            (
                item
                for item in trajectory.messages
                if isinstance(item, Mapping) and item.get("type") == "SWEBenchPatch"
            ),
            {},
        )
        patch_text = str(
            patch_event.get("model_patch") or patch_event.get("patch") or ""
        )
        patch_sha = (
            hashlib.sha256(patch_text.encode("utf-8")).hexdigest()
            if patch_text
            else None
        )
        return {
            "task": task.task_id,
            "benchmark": "swe_bench",
            "reward": float(resolved),
            "f2p_passed": int(resolved),
            "f2p_total": 1,
            "p2p_passed": 1,
            "p2p_total": 1,
            "patch": patch_text,
            "patch_sha256": patch_sha,
            "source": f"swe_bench:{task.task_id}",
            "failed_tests": tool_failures[:8],
            "observed_at": time.time(),
            "steps": trajectory.usage.get("turns", 0),
            "groundings": _plain(runtime.get("groundings", [])),
            "grounding_history": _plain(runtime.get("grounding_history", [])),
            "execution_trace": trace,
            "final_analysis": trajectory.output,
        }

    if bench == "bfcl":
        if trajectory.status != "finished":
            return None
        if (
            verifier.get("type") != "BFCLVerifier"
            or verifier.get("task_id") != task.task_id
            or verifier.get("snapshot_id") != snapshot_id
            or type(verifier.get("valid")) is not bool
        ):
            return None
        expected_chk = task.metadata.get("task_checksum")
        if expected_chk and verifier.get("task_checksum") != expected_chk:
            return None
        valid = bool(verifier["valid"])
        return {
            "task": task.task_id,
            "benchmark": "bfcl",
            "reward": float(valid),
            "f2p_passed": int(valid),
            "f2p_total": 1,
            "p2p_passed": 1,
            "p2p_total": 1,
            "patch": "",
            "patch_sha256": None,
            "source": f"bfcl:{task.task_id}",
            "failed_tests": tool_failures[:8],
            "observed_at": time.time(),
            "steps": trajectory.usage.get("turns", 0),
            "groundings": _plain(runtime.get("groundings", [])),
            "grounding_history": _plain(runtime.get("grounding_history", [])),
            "execution_trace": trace,
            "final_analysis": trajectory.output,
        }

    # Generic metric-graded benchmark (HotpotQA context/fullwiki, etc.)
    if trajectory.status != "finished":
        return None
    score = (trajectory.metrics or {}).get(primary_metric)
    if type(score) not in (int, float) or not 0 <= float(score) <= 1:
        return None
    reward = float(score)
    failures = list(tool_failures)
    if reward < 1.0 and not failures:
        failures.append(
            f"{bench} {primary_metric}={reward:.3f} output={_compact(trajectory.output, 160)}"
        )
    return {
        "task": task.task_id,
        "benchmark": bench,
        "reward": reward,
        "f2p_passed": int(reward >= 1.0),
        "f2p_total": 1,
        "p2p_passed": 1,
        "p2p_total": 1,
        "patch": "",
        "patch_sha256": None,
        "source": f"{bench}:{task.task_id}",
        "failed_tests": failures[:8],
        "observed_at": time.time(),
        "steps": trajectory.usage.get("turns", 0),
        "groundings": _plain(runtime.get("groundings", [])),
        "grounding_history": _plain(runtime.get("grounding_history", [])),
        "execution_trace": trace or _compact(trajectory.output, 320),
        "final_analysis": trajectory.output,
    }
