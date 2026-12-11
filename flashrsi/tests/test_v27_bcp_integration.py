"""FlashRSI integration tests for MetaCoRSI V27BCP (BCMP)."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import yaml

from flashrsi.agents.deepseek_harness import _DYNAMIC_SA_POLICIES as DSH_DYNAMIC_POLICIES
from flashrsi.agents.metacorsi import copy_active_memory
from flashrsi.agents.metacorsi._native import main as native_main
from flashrsi.agents.metacorsi.miniagent import _DYNAMIC_SA_POLICIES as MINI_DYNAMIC_POLICIES
from flashrsi.algorithms.metacorsi import MetaCoRSI


def test_v27_bcp_policies_registered_in_flashrsi_and_quickstart():
    """All V27BCP policies are registered in algorithm and both dynamic SA harnesses."""
    for policy in ("bcp_plasticity", "bcp_full", "bcp_ablate_plain_score"):
        assert policy in MetaCoRSI._policies
    for ltm_policy in ("v27_bcp_plasticity", "v27_bcp_full", "bcp_ablate_plain_score"):
        assert ltm_policy in DSH_DYNAMIC_POLICIES
        assert ltm_policy in MINI_DYNAMIC_POLICIES

    yaml_path = (
        Path(__file__).resolve().parents[1]
        / "examples"
        / "quickstarts"
        / "v27_bcp_deepswe.yaml"
    )
    cfg = yaml.safe_load(yaml_path.read_text(encoding="utf-8"))
    assert cfg["agent"]["ltm_policy"] == "v27_bcp_full"
    assert cfg["agent"]["memory_strategy"] == "bcp_full"
    assert cfg["algorithm"]["evolution_policy"] == "bcp_full"
    assert "api_key" not in cfg["agent"]["llm"]


def test_native_bcp_evolve_preserves_backbone_and_snapshot_copy(tmp_path: Path):
    """Native seed -> bcp_full evolve -> copy_active_memory -> inspect preserves
    immutable backbone atoms and carries hash-verified bcp_state.json."""
    memory = tmp_path / "memory"
    memory.mkdir()
    seeded = native_main("seed", {"memory": str(memory)})
    assert seeded["status"] == "seeded"

    episode = {
        "task": "alpha-config-parse",
        "benchmark": "deepswe",
        "reward": 1.0,
        "f2p_passed": 3,
        "f2p_total": 3,
        "p2p_passed": 5,
        "p2p_total": 5,
        "patch": "diff --git a/parser/norm.py b/parser/norm.py\n+++ b/parser/norm.py\n+def normalize(): return 1\n",
        "patch_sha256": None,
        "source": "test:flashrsi:1",
        "observed_at": 1700000000.0,
        "steps": 4,
        "groundings": [],
        "grounding_history": [],
        "execution_trace": "Inspected parser/norm.py and fixed canonical token normalization.",
        "final_analysis": "Fixed parser normalization.",
    }
    evolved = native_main(
        "evolve",
        {"memory": str(memory), "episodes": [episode], "policy": "bcp_full"},
    )
    assert evolved["status"] == "promoted"
    assert evolved["policy"] == "bcp_full"
    assert "bcp" in evolved
    assert evolved["bcp"]["policy"] == "v27_bcp_full"

    # Verify FlashRSI snapshot copy preserves bcp_state.json and passes strict inspect
    copied = tmp_path / "copied_memory"
    copy_active_memory(memory, copied)
    inspected = native_main("inspect", {"memory": str(copied)})
    assert inspected["version"] == evolved["version"]
    assert inspected["slow"] == 5
    assert inspected["fast"] > 0
    assert "bcp" in inspected
    assert inspected["bcp"]["policy"] == "v27_bcp_full"

    # Confirm bcp_state.json exists inside the copied manifest generation
    pointer = json.loads((copied / "ltm" / "CURRENT.json").read_text(encoding="utf-8"))
    gen_dir = copied / "ltm" / pointer["path"]
    assert (gen_dir / "bcp_state.json").is_file()


def test_native_bcp_step_wm_runs_with_v27_bcp_full(tmp_path: Path):
    """Native step_wm accepts v27_bcp_full and returns structured step payload."""
    memory = tmp_path / "memory"
    memory.mkdir()
    native_main("seed", {"memory": str(memory)})
    native_main(
        "evolve",
        {
            "memory": str(memory),
            "episodes": [
                {
                    "task": "alpha-config-parse",
                    "benchmark": "deepswe",
                    "reward": 1.0,
                    "f2p_passed": 3,
                    "f2p_total": 3,
                    "p2p_passed": 5,
                    "p2p_total": 5,
                    "patch": "+++ b/parser/norm.py\n+def normalize(): return 1\n",
                    "patch_sha256": None,
                    "source": "test:flashrsi:2",
                    "observed_at": 1700000001.0,
                    "steps": 3,
                    "groundings": [],
                    "grounding_history": [],
                    "execution_trace": "Fixed canonical parser normalization.",
                    "final_analysis": "Fixed parser normalization.",
                }
            ],
            "policy": "bcp_full",
        },
    )
    step_out = native_main(
        "step_wm",
        {
            "memory": str(memory),
            "task_id": "beta-new-config-task",
            "question": "Fix canonical config parser normalization mismatch.",
            "evidence": "METACORSI_CONFIRMED_FAILURE_EVIDENCE\nAssertionError: canonical config parser normalize mismatch in parser/norm.py",
            "has_live_evidence": True,
            "ltm_policy": "v27_bcp_full",
            "memory_strategy": "bcp_full",
            "benchmark": "deepswe",
        },
    )
    assert step_out["ltm_policy"] == "v27_bcp_full"
    assert step_out["step_result"]["step"] == 1
    assert step_out["step_result"]["pfg"].get("bcp_enabled") is True
