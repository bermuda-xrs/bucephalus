from __future__ import annotations

import re
from pathlib import Path

from agent.config import Config, ignored_keys
from agent.execute.tools import default_registry
from agent.execute.tools.files import EDIT_LINES
from agent.execute.tools.run import CALC
from agent.plan.planner import PLANNER_PREFIX
from agent.security.exposure import CHILD_DENIED
from agent.security.origin import CHANNEL_DENIED, SCHEDULE_DENIED

ROOT = Path(__file__).resolve().parents[1]
TOOLS = set(default_registry()._tools) | {EDIT_LINES.name, CALC.name}


def test_every_denied_name_is_a_real_tool():
    for denied in (CHILD_DENIED, CHANNEL_DENIED, SCHEDULE_DENIED):
        assert set(denied) <= TOOLS, set(denied) - TOOLS


def test_the_planner_offers_no_mode_that_does_nothing():
    assert '"delegate"' not in PLANNER_PREFIX


def test_policy_names_only_real_tools_and_lets_the_edit_tools_through():
    text = (ROOT / "policy.md").read_text(encoding="utf-8")
    named = set(re.findall(r"`([a-z_]+)`", text)) - {"artifact_scope", "trusted", "user", "untrusted"}
    assert named <= TOOLS, named - TOOLS
    approve = text.split("## Approve when all of these hold", 1)[1].split("##", 1)[0]
    for tool in ("write_file", "edit_file", "apply_patch", "edit_lines"):
        assert f"`{tool}`" in approve
    assert "`run_command`" not in approve


def test_retired_config_keys_are_reported_not_kept():
    c = Config.model_validate({
        "autonomy": {"mode": "interactive"},
        "limits": {"max_refinement_iterations": 3},
        "ui": {"background_opacity": 0.2, "spinner": "dots"},
        "backends": {"b": {"kind": "mock", "model": "m", "can_parallel": True, "speculative_decoding": True}},
    })
    assert set(ignored_keys(c)) >= {"autonomy.mode", "limits.max_refinement_iterations", "ui.background_opacity",
                                    "ui.spinner", "backends.b.can_parallel", "backends.b.speculative_decoding"}


def test_the_shipped_configs_set_no_retired_key():
    for p in ROOT.glob("config*.yaml"):
        text = p.read_text(encoding="utf-8")
        for key in ("max_refinement_iterations", "background_opacity", "spinner:", "can_parallel",
                    "speculative_decoding", "  mode: \"plan_then_run\""):
            assert key not in text, (p.name, key)


def test_find_says_it_finds_actions_too():
    assert "actions" in default_registry()._tools["find"].description
