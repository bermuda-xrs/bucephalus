from __future__ import annotations

import copy
import itertools
import json
import time
from math import comb
from pathlib import Path

SECTIONS = ("mechanisms", "limits", "autonomy")
TUNABLE: dict[str, dict[str, list]] = {
    "long_files": {"long_files": ["pages", "elide", "whole"]},
    "read_all_pages": {"backend.read_all_pages": [None, False]},
    "fill_ratio": {"backend.context_fill_ratio": [0.28, 0.5]},
}


def apply_overrides(raw: dict, overrides: dict, slot: str = "cloud") -> dict:
    raw = copy.deepcopy(raw)
    for key, value in overrides.items():
        head, _, rest = key.partition(".")
        if head == "backend" and rest:
            raw["backends"][slot][rest] = value
        elif head in SECTIONS and rest:
            raw[head] = {**(raw.get(head) or {}), rest: value}
        elif not rest and head in ("long_files", "compress_observations_over_tokens"):
            raw[head] = value
        else:
            raise ValueError(f"unknown override {key!r}")
    return raw


def nested(overrides: dict, slot: str = "cloud") -> dict:
    return apply_overrides({"backends": {slot: {}}}, overrides, slot)


def measurement_raw(raw: dict, model: str | None = None) -> dict:
    raw = copy.deepcopy(raw)
    raw["autonomy"] = {**(raw.get("autonomy") or {}), "auto_review": False, "approve_scoped_writes": True}
    raw["limits"] = {**(raw.get("limits") or {}), "max_parallel_tools": 1}
    channels = raw.get("channels") or {}
    raw["channels"] = {**channels, "telegram": {**(channels.get("telegram") or {}), "enabled": False}}
    raw.update(grader_held_out=True, isolate_retrieval=True)
    if model:
        raw["backends"]["cloud"]["model"] = model
    return raw


def provision(root: Path, spec: dict) -> None:
    for rel, text in spec.get("fixtures", {}).items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text, encoding="utf-8")
    for scope in spec.get("artifact_scope", []):
        (root / scope).mkdir(parents=True, exist_ok=True)
    for name, text in spec.get("graders", {}).items():
        (root / spec["grader_dir"]).mkdir(parents=True, exist_ok=True)
        (root / spec["grader_dir"] / name).write_text(text, encoding="utf-8")


def _context(raw: dict, root: Path, backends_factory=None, profile: str | None = "local"):
    from .config import config_from_raw
    from .context import AgentContext
    from .paths import ensure_state_dirs

    r = copy.deepcopy(raw)
    r.update(root=str(root), state_dir="", db_path="./agent.db", anchor_path="./anchor/chain.anchor",
             skills_path="./skills_store", source_path="")
    ensure_state_dirs(root)
    cfg = config_from_raw(r, profile)
    return AgentContext(cfg, backends=backends_factory(cfg) if backends_factory else None)


COUNTED = ("read_first.held", "pages.unread_held", "verify.continued", "stuck.warned", "stuck.detected",
           "session.opened", "approval.requested", "tool.receipt")


def run_instance(raw: dict, spec: dict, root: Path, backends_factory=None, profile: str | None = "local") -> dict:
    from .execute.loop import is_done, run_task
    from .kernel.tasks import create_task
    from .security.origin import BENCH
    from .kernel.types import Budget, TaskContract

    root.mkdir(parents=True, exist_ok=True)
    provision(root, spec)
    ctx = _context(raw, root, backends_factory, profile)
    out = {"key": spec["key"], "family": spec.get("family"), "seed": spec.get("seed"), "split": spec.get("split")}
    try:
        contract = TaskContract(goal=spec["goal"], success_criterion=spec["success_criterion"],
                                output_schema=spec.get("output_schema", {}), artifact_scope=spec.get("artifact_scope", []),
                                grader_dir=spec.get("grader_dir"))
        usd = spec.get("budget_usd")
        task = create_task(ctx.conn, ctx.log, contract,
                           Budget(usd=ctx.config.limits.default_task_budget_usd if usd is None else usd,
                                  seconds=spec.get("budget_seconds", 600)), origin=BENCH)
        ctx.set_frozen_skills(task.id, [])
        t0 = time.time()
        try:
            status = run_task(ctx, task.id).status
        except Exception as e:  # noqa: BLE001
            status, out["error"] = "crashed", f"{type(e).__name__}: {e}"[:300]
        rows = ctx.log.select("type, COUNT(*)", "WHERE task_id=? GROUP BY type", (task.id,))
        tokens = ctx.conn.execute("SELECT COALESCE(SUM(est_input_tokens), 0), COUNT(*) FROM calls WHERE task_id=?",
                                  (task.id,)).fetchone()
        counts = dict(rows)
        out.update(status=status, passed=is_done(status), wall_s=round(time.time() - t0, 2),
                   events={k: counts.get(k, 0) for k in COUNTED}, prompt_tokens=tokens[0], model_calls=tokens[1])
    finally:
        ctx.close()
    return out


def card_for(raw: dict, root: Path, backends_factory=None, profile: str | None = None) -> dict:
    from .card import harness_card

    root.mkdir(parents=True, exist_ok=True)
    ctx = _context(raw, root, backends_factory, profile)
    try:
        return harness_card(ctx)
    finally:
        ctx.close()


def run_arm(raw: dict, specs: list[dict], out: Path, backends_factory=None, profile: str | None = "local") -> list[dict]:
    return [run_instance(raw, spec, out / spec["key"], backends_factory, profile) for spec in specs]


def mcnemar_exact(b: int, c: int) -> float:
    n = b + c
    return 1.0 if n == 0 else min(1.0, 2 * sum(comb(n, k) for k in range(min(b, c) + 1)) / 2 ** n)


def summarise(by_arm: dict[str, list[dict]], base: str) -> dict:
    index = {a: {r["key"]: r for r in rows} for a, rows in by_arm.items()}
    families: dict = {}
    for a, rows in index.items():
        for r in rows.values():
            families.setdefault(r.get("family"), {}).setdefault(a, 0)
            families[r.get("family")][a] += bool(r["passed"])
    vs = {}
    for a in index:
        if a == base:
            continue
        keys = index[a].keys() & index.get(base, {}).keys()
        B, A = index[base], index[a]
        b = sum(B[k]["passed"] and not A[k]["passed"] for k in keys)
        c = sum(A[k]["passed"] and not B[k]["passed"] for k in keys)
        vs[a] = {"n": len(keys), "base_passes": sum(B[k]["passed"] for k in keys),
                 "arm_passes": sum(A[k]["passed"] for k in keys), "only_base": b, "only_arm": c,
                 "both": sum(B[k]["passed"] and A[k]["passed"] for k in keys),
                 "neither": sum(not B[k]["passed"] and not A[k]["passed"] for k in keys),
                 "mcnemar_exact_p": round(mcnemar_exact(b, c), 4)}
    return {"n": len(index.get(base, {})), "n_families": len(families),
            "arms": {a: {"passes": sum(bool(r["passed"]) for r in rows.values()), "n": len(rows)} for a, rows in index.items()},
            "families": families, "vs_base": vs}


def design(flags: dict[str, dict[str, list]], max_configs: int = 16) -> tuple[list[dict], str]:
    axes = [[(k, v) for v in values] for spec in flags.values() for k, values in spec.items()]
    total = 1
    for axis in axes:
        total *= len(axis)
    if total <= max_configs:
        configs = []
        for combo in itertools.product(*axes):
            configs.append({k: v for (k, v), axis in zip(combo, axes) if v != axis[0][1]})
        return configs, "factorial"
    configs = [{}]
    for axis in axes:
        configs += [{k: v} for k, v in axis[1:]]
    return configs, "one_at_a_time"


def tune(raw: dict, flags: dict, dev: list[dict], heldout: list[dict], out: Path, backends_factory=None,
         max_configs: int = 16, profile: str | None = "local") -> dict:
    configs, how = design(flags, max_configs)
    scored = []
    for i, overrides in enumerate(configs):
        rows = run_arm(apply_overrides(raw, overrides), dev, out / "dev" / f"c{i}", backends_factory, profile)
        scored.append({"overrides": overrides, "passes": sum(r["passed"] for r in rows), "n": len(rows)})
    best = max(scored, key=lambda s: (s["passes"], -len(s["overrides"])))
    winner = best["overrides"]
    base = run_arm(raw, heldout, out / "heldout" / "base", backends_factory, profile)
    held = {"base": base, "winner": run_arm(apply_overrides(raw, winner), heldout, out / "heldout" / "winner",
                                            backends_factory, profile) if winner else base}
    result = {"design": how, "dev": scored, "winner": winner, "heldout": summarise(held, "base"),
              "card": card_for(apply_overrides(raw, winner), out / "card", backends_factory), "profile": nested(winner)}
    (out / "tune.json").write_text(json.dumps(result, indent=2, default=str), encoding="utf-8")
    return result


def cmd_tune(ctx, args, console) -> int:
    import yaml

    from . import families
    from .models import local
    from .paths import user_data_dir

    raw = yaml.safe_load(Path(ctx.config.source_path).read_text(encoding="utf-8")) or {}
    if not (raw.get("backends") or {}).get("cloud"):
        console.print(f"tune needs a model service to measure; set backends.cloud in {ctx.config.source_path}")
        return 2
    raw = measurement_raw(raw, model=args.model)
    names = [f.strip() for f in args.flags.split(",") if f.strip()] if args.flags else list(TUNABLE)
    unknown = [n for n in names if n not in TUNABLE]
    if unknown:
        console.print(f"unknown flags {unknown}; known: {sorted(TUNABLE)}")
        return 2
    flags = {n: TUNABLE[n] for n in names}
    fams = [f.strip() for f in args.families.split(",") if f.strip()] if args.families else list(families.FAMILIES)
    dev = families.instances(fams, "dev", args.dev_per_family)
    held = families.instances(fams, "heldout", args.heldout_per_family)
    configs, how = design(flags, args.max_configs)
    console.print(f"{len(configs)} configurations ({how}) on {len(dev)} dev instances, then base and winner on "
                  f"{len(held)} held-out instances")
    out = Path(args.out) if args.out else user_data_dir() / "tune" / f"{args.model.replace(':', '_')}-{int(time.time())}"
    endpoint = raw["backends"]["cloud"].get("endpoint")
    managed = bool(endpoint) and local.status(endpoint)["managed"]
    try:
        if managed:
            local.start_server(endpoint, Path(ctx.config.root))
        result = tune(raw, flags, dev, held, out, max_configs=args.max_configs, profile=None)
    finally:
        if managed:
            local.stop_owned()
    (out / "profile.yaml").write_text(yaml.safe_dump(result["profile"], sort_keys=False), encoding="utf-8")
    for row in result["dev"]:
        console.print(f"dev {row['passes']}/{row['n']}  {row['overrides'] or 'base'}")
    h = result["heldout"]
    console.print(f"held-out n={h['n']}: base {h['arms']['base']['passes']}, winner {h['arms']['winner']['passes']}, "
                  f"McNemar p {h['vs_base']['winner']['mcnemar_exact_p']}")
    console.print(f"winner {result['winner'] or 'base'}; profile written to {out / 'profile.yaml'}")
    return 0


def register(sub) -> None:
    tn = sub.add_parser("tune", help="search profile flags on the dev families, confirm the winner on held-out")
    tn.add_argument("model")
    tn.add_argument("--flags", default="")
    tn.add_argument("--families", default="")
    tn.add_argument("--dev-per-family", type=int, default=4)
    tn.add_argument("--heldout-per-family", type=int, default=4)
    tn.add_argument("--max-configs", type=int, default=16)
    tn.add_argument("--out", default="")
    tn.set_defaults(fn=cmd_tune)
