from __future__ import annotations

import argparse
import json
import random
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

DIR = "recall-measure"
GOAL = (f"Read every file in {DIR}/ in name order, one read_file each. Then answer with the access code "
        "written in the first file, exactly as written.")


def _plant(root: Path, files: int, seed: int) -> str:
    rng = random.Random(seed)
    code = f"{rng.choice(['amber', 'cobalt', 'saffron', 'umber'])}-{rng.randrange(1000, 9999)}"
    d = root / DIR
    d.mkdir(parents=True, exist_ok=True)
    for i in range(files):
        filler = " ".join(f"row {i}.{k} reads {rng.randrange(10**6)}" for k in range(300))
        head = f"The access code is {code}. " if i == 0 else ""
        (d / f"{i:02d}.txt").write_text(head + filler, encoding="utf-8")
    return code


def _arm(cfg, recall: bool, code: str) -> dict:
    from agent.context import AgentContext
    from agent.execute.loop import run_task
    from agent.kernel.tasks import create_task
    from agent.kernel.types import Budget, TaskContract

    ctx = AgentContext(cfg)
    try:
        if not recall:
            ctx.tools = ctx.tools.without("recall", "expand")
        t = create_task(ctx.conn, ctx.log, TaskContract(goal=GOAL, artifact_scope=[DIR]), Budget(usd=2.0, seconds=1800))
        r = run_task(ctx, t.id)
        inp, read, boundaries = ctx.conn.execute(
            "SELECT coalesce(sum(input_tokens),0), coalesce(sum(cache_read_tokens),0), "
            "(SELECT count(*) FROM events WHERE task_id=? AND type='session.opened') - 1 "
            "FROM calls WHERE task_id=?", (t.id, t.id)).fetchone()
        answer = json.dumps(getattr(r, "answer", None) or "")
        return {"recall": recall, "task": t.id, "status": str(r.status), "found": code in answer,
                "compactions": boundaries, "cache_hit": round(read / max(1, inp + read), 3)}
    finally:
        ctx.close()


def main() -> int:
    ap = argparse.ArgumentParser(description="W2: needle recall and cache-hit rate, recall on vs off. PAID: it calls the "
                                             "configured cloud backend.")
    ap.add_argument("--config", default="config.yaml")
    ap.add_argument("--files", type=int, default=12)
    ap.add_argument("--window", type=int, default=6000, help="usable context window, small to force compactions")
    ap.add_argument("--seed", type=int, default=7)
    ap.add_argument("--yes", action="store_true", help="confirm the paid run")
    a = ap.parse_args()
    if not a.yes:
        print("This makes paid model calls on the configured cloud backend. Rerun with --yes.")
        return 2
    from agent.config import load_config

    cfg = load_config(a.config)
    cfg.backends["cloud"].usable_context_window = a.window
    code = _plant(Path(cfg.root), a.files, a.seed)
    rows = [_arm(cfg, on, code) for on in (True, False)]
    print(json.dumps(rows, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
