from __future__ import annotations

import json

import pytest
from conftest import make_config

from agent import evals
from agent import families as F
from agent.kernel.tasks import load_task
from agent.models.mock import MockBackend


def _raw(tmp_path):
    raw = make_config(tmp_path / "base").model_dump(mode="json")
    for b in raw["backends"].values():
        b.update(trust_tier="local", input_cost_per_mtok=0.0, output_cost_per_mtok=0.0, cache_read_per_mtok=0.0,
                 cache_write_per_mtok=0.0)
    return raw


def _answering(answer_for):
    def factory(cfg):
        def responder(prefix, tail):
            return answer_for(cfg, tail)
        return {n: MockBackend(n, b, responder=responder) for n, b in cfg.backends.items()}
    return factory


def _final(obj):
    return "<final>" + json.dumps(obj) + "</final>"


def test_overrides_reach_the_backend_mechanisms_limits_and_settings():
    raw = {"backends": {"cloud": {"kind": "mock", "model": "m"}}, "mechanisms": {}, "limits": {}}
    got = evals.apply_overrides(raw, {"backend.tool_profile": "small", "mechanisms.stuck_detection": False,
                                      "limits.context_fill_ratio": 0.5, "long_files": "whole"})
    assert got["backends"]["cloud"]["tool_profile"] == "small" and got["mechanisms"]["stuck_detection"] is False
    assert got["limits"]["context_fill_ratio"] == 0.5 and got["long_files"] == "whole" and "tool_profile" not in raw["backends"]["cloud"]
    with pytest.raises(ValueError):
        evals.apply_overrides(raw, {"nonsense.key": 1})


def test_an_instance_runs_in_its_own_root_and_is_graded(tmp_path):
    spec = F.generate("needle", 3)
    want = spec["output_schema"]["x-expected"]
    right = evals.run_instance(_raw(tmp_path), spec, tmp_path / "a",
                               backends_factory=_answering(lambda c, t: _final(want)))
    wrong = evals.run_instance(_raw(tmp_path), spec, tmp_path / "b",
                               backends_factory=_answering(lambda c, t: _final({"shelf_mark": "nope"})))
    assert right["passed"] and not wrong["passed"] and right["key"] == spec["key"] and right["family"] == "needle"
    assert (tmp_path / "a" / "work" / "catalogue.md").read_text(encoding="utf-8") == spec["fixtures"]["work/catalogue.md"]


def test_a_program_family_is_graded_by_its_own_grader(tmp_path):
    spec = F.generate("write_function", 4)
    (path, source), = spec["reference"].items()
    act = '<action tool="write_file">' + json.dumps({"path": path, "content": source}) + "</action>"
    run = '<action tool="run_code">' + json.dumps({"code": f"import runpy; runpy.run_path({path!r})"}) + "</action>"
    steps = iter([act, run, _final({"path": path})])
    raw = _raw(tmp_path)
    raw["autonomy"]["approve_scoped_writes"] = True
    got = evals.run_instance(raw, spec, tmp_path / "w", backends_factory=_answering(lambda c, t: next(steps)))
    assert got["passed"], got


def test_the_measurement_settings_are_forced():
    raw = evals.measurement_raw({"backends": {"cloud": {"kind": "mock", "model": "m"}}}, model="x:1b")
    assert raw["grader_held_out"] is True and raw["isolate_retrieval"] is True
    assert raw["backends"]["cloud"]["model"] == "x:1b" and raw["autonomy"]["auto_review"] is False


def test_paired_summary_counts_and_tests():
    rows = {"base": [{"key": f"k{i}", "family": "f", "passed": i < 2} for i in range(6)],
            "arm": [{"key": f"k{i}", "family": "f", "passed": i < 5} for i in range(6)]}
    s = evals.summarise(rows, "base")
    assert s["arms"]["arm"]["passes"] == 5 and s["arms"]["base"]["passes"] == 2 and s["n"] == 6
    v = s["vs_base"]["arm"]
    assert (v["only_base"], v["only_arm"], v["both"], v["neither"]) == (0, 3, 2, 1)
    assert v["mcnemar_exact_p"] == pytest.approx(0.25) and s["families"]["f"]["arm"] == 5


def test_tune_picks_the_flag_that_helps_on_dev_and_confirms_it_on_heldout(tmp_path):
    def answer(cfg, tail):
        if cfg.backends["cloud"].read_all_pages:
            spec = next(s for s in F.instances(["needle"]) if s["goal"].split("[")[0].strip() in tail)
            return _final(spec["output_schema"]["x-expected"])
        return _final({"shelf_mark": "nope"})

    out = evals.tune(_raw(tmp_path), {"read_all_pages": {"backend.read_all_pages": [False, True]}},
                     F.instances(["needle"], "dev", 2), F.instances(["needle"], "heldout", 2), tmp_path / "t",
                     backends_factory=_answering(answer))
    assert out["winner"] == {"backend.read_all_pages": True} and out["design"] == "factorial"
    assert out["heldout"]["arms"]["winner"]["passes"] == 2 and out["heldout"]["arms"]["base"]["passes"] == 0
    assert "card" in out and out["profile"]["backends"]["cloud"]["read_all_pages"] is True


def test_too_many_combinations_fall_back_to_one_factor_at_a_time():
    flags = {f"f{i}": {f"backend.x{i}": [False, True]} for i in range(6)}
    configs, design = evals.design(flags, max_configs=16)
    assert design == "one_at_a_time" and len(configs) == 7 and configs[0] == {}
    configs, design = evals.design({k: flags[k] for k in ("f0", "f1")}, max_configs=16)
    assert design == "factorial" and len(configs) == 4


def test_an_arm_on_a_subset_of_families_is_paired_on_its_own_instances():
    base = [{"key": f"a{i}", "family": "a", "passed": False} for i in range(4)] + \
           [{"key": f"b{i}", "family": "b", "passed": True} for i in range(4)]
    arm = [{"key": f"a{i}", "family": "a", "passed": i < 3} for i in range(4)]
    s = evals.summarise({"base": base, "arm": arm}, "base")
    assert s["n"] == 8 and s["arms"]["arm"]["n"] == 4 and s["vs_base"]["arm"]["n"] == 4
    assert s["vs_base"]["arm"]["only_arm"] == 3 and s["vs_base"]["arm"]["base_passes"] == 0


def test_every_bench_arm_is_base_plus_one_declared_item():
    import sys
    from pathlib import Path

    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "bench"))
    import families_run as fr

    from agent.config import BackendConfig

    base = fr.ARMS["base"]["overrides"]
    for name, arm in fr.ARMS.items():
        extra = {k: v for k, v in arm["overrides"].items() if base.get(k) != v}
        assert name == "base" or len(extra) == 1, (name, extra)
        for k in extra:
            assert k.split(".", 1)[1] in BackendConfig.model_fields, k
        assert arm["families"] is None or set(arm["families"]) <= set(F.FAMILIES)


def test_the_bench_base_arm_declares_every_mechanism_off_whatever_the_profile_defaults():
    import sys
    from pathlib import Path

    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "bench"))
    import families_run as fr

    from agent.config import BackendConfig

    over = {k.split(".", 1)[1]: v for k, v in fr.ARMS["base"]["overrides"].items()}
    r = BackendConfig(kind="mock", model="m", **over).resolved()
    assert not any(v for k, v in r.items() if k not in ("edit_format", "context_fill_ratio")), r
    assert r["edit_format"] == "default" and r["context_fill_ratio"] == 0.28


def test_the_kept_arm_is_exactly_what_the_small_profile_ships_on_every_family():
    import sys
    from pathlib import Path

    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "bench"))
    import families_run as fr

    from agent.config import BackendConfig

    kept = fr.COMBINED["kept"]
    mine = BackendConfig(kind="mock", model="m", **{k.split(".", 1)[1]: v for k, v in kept["overrides"].items()})
    shipped = BackendConfig(kind="mock", model="m", tool_profile="small")
    assert mine.resolved() == shipped.resolved()
    assert (mine.tool_call_mode, mine.tool_names) == (shipped.tool_call_mode, shipped.tool_names)
    assert all(fr.runs_on("kept", F.generate(fam, 13)) for fam in F.FAMILIES)


def test_the_fill_ratio_knob_moves_the_ceiling_on_the_small_profile_too(tmp_path):
    from agent.config import config_from_raw, fill_ratio

    raw = _raw(tmp_path)
    raw["backends"]["cloud"]["tool_profile"] = "small"
    ((key, values),) = evals.TUNABLE["fill_ratio"].items()
    assert [fill_ratio(config_from_raw(evals.apply_overrides(raw, {key: v}))) for v in values] == values


def test_when_the_base_wins_on_dev_the_held_out_base_is_not_run_twice(tmp_path):
    calls = []
    real = evals.run_arm

    def counting(raw, specs, out, *a, **k):
        calls.append(out)
        return real(raw, specs, out, *a, **k)

    evals.run_arm, saved = counting, real
    try:
        out = evals.tune(_raw(tmp_path), {"read_all_pages": {"backend.read_all_pages": [False, True]}},
                         F.instances(["needle"], "dev", 1), F.instances(["needle"], "heldout", 1), tmp_path / "t",
                         backends_factory=_answering(lambda cfg, tail: _final({"shelf_mark": "nope"})))
    finally:
        evals.run_arm = saved
    assert out["winner"] == {}
    assert [p.name for p in calls if p.parent.name == "heldout"] == ["base"]
    assert out["heldout"]["arms"]["winner"] == out["heldout"]["arms"]["base"]


def test_each_leave_one_out_arm_is_the_kept_arm_without_exactly_its_item():
    import sys
    from pathlib import Path

    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "bench"))
    import families_run as fr

    kept = fr.COMBINED["kept"]["overrides"]
    for item in fr.KEPT:
        loo = fr.COMBINED[f"kept-{item}"]
        gone = {k for k, v in kept.items() if loo["overrides"].get(k) != v}
        (key,) = [k for k, v in fr.ARMS[item]["overrides"].items() if fr.BASE.get(k) != v]
        assert gone == {key} and loo["overrides"][key] == fr.BASE[key] and loo["families"] is None, item


def _budget(tmp_path, monkeypatch, **extra):
    from agent.execute import loop

    seen = []
    monkeypatch.setattr(loop, "run_task", lambda ctx, tid: seen.append(load_task(ctx.conn, tid).budget.usd) or
                        loop.TaskResult(tid, "done"))
    spec = {"key": "k", "goal": "g", "success_criterion": "always_pass", **extra}
    evals.run_instance(_raw(tmp_path), spec, tmp_path / "r")
    return seen[0]


@pytest.mark.parametrize("extra, usd", [({}, 1.0), ({"budget_usd": None}, 1.0), ({"budget_usd": 0.0}, 0.0), ({"budget_usd": 0.2}, 0.2)])
def test_a_benchmark_task_without_a_budget_gets_the_default_and_0_stays_0(tmp_path, monkeypatch, extra, usd):
    assert _budget(tmp_path, monkeypatch, **extra) == usd


def test_a_benchmark_task_without_a_budget_reaches_a_paid_model(tmp_path):
    raw = _raw(tmp_path)
    raw["backends"]["cloud"].update(trust_tier="cloud", input_cost_per_mtok=5.0, output_cost_per_mtok=25.0)
    spec = F.generate("needle", 3)
    got = evals.run_instance(raw, spec, tmp_path / "a", profile="mixed",
                             backends_factory=_answering(lambda c, t: _final(spec["output_schema"]["x-expected"])))
    assert got["model_calls"] and got["passed"], got


@pytest.mark.parametrize("text", ["", "limits:\nautonomy:\nchannels:\n", "backends:\n", "backends:\n  cloud:\n"])
def test_tune_on_a_config_without_a_model_says_what_is_missing(ctx, tmp_path, text):
    from types import SimpleNamespace

    said, cfg = [], tmp_path / "config.yaml"
    cfg.write_text(text, encoding="utf-8")
    ctx.config.source_path = str(cfg)
    args = SimpleNamespace(model="m:1b", flags="", families="", dev_per_family=1, heldout_per_family=1, max_configs=1, out="")
    assert evals.cmd_tune(ctx, args, SimpleNamespace(print=lambda *a, **k: said.append(str(a[0])))) == 2
    assert "backends.cloud" in said[-1]


def test_an_empty_section_in_the_config_can_be_measured_and_overridden():
    raw = {"backends": {"cloud": {"kind": "mock", "model": "m"}}, "limits": None, "autonomy": None, "channels": None}
    assert evals.measurement_raw(raw)["limits"] == {"max_parallel_tools": 1}
    assert evals.apply_overrides(raw, {"limits.max_steps": 3})["limits"] == {"max_steps": 3}


def test_tune_on_a_damaged_config_shows_no_value_from_it(ctx, tmp_path):
    from types import SimpleNamespace

    cfg = tmp_path / "config.yaml"
    cfg.write_text('ui:\n  theme: "https://me:hunter2@host/v1\n', encoding="utf-8")
    ctx.config.source_path = str(cfg)
    with pytest.raises(ValueError) as e:
        evals.cmd_tune(ctx, SimpleNamespace(model="m:1b"), SimpleNamespace(print=print))
    assert "line" in str(e.value) and "hunter2" not in str(e.value)
