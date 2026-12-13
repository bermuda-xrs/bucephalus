from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from agent.config import BackendConfig  # noqa: E402
from agent.models.claude_cli import ClaudeCliBackend  # noqa: E402

PREFIX = ("You are a careful assistant. Answer in one short sentence.\n\n"
          + "Reference notes, kept stable so the prompt cache can hold them:\n"
          + "\n".join(f"- note {i}: the value of item {i} is {i * 7 % 13}." for i in range(400)))


def main() -> int:
    ap = argparse.ArgumentParser(description="S2: 10 calls through claude_cli; cache-read share per call. "
                                             "USES YOUR CLAUDE PLAN. Refuses to run without --yes.")
    ap.add_argument("--yes", action="store_true", help="I accept that this spends my Claude plan's usage")
    ap.add_argument("--model", default="sonnet")
    ap.add_argument("--calls", type=int, default=10)
    ap.add_argument("--out", default="claude_cli_cache.json")
    a = ap.parse_args()
    if not a.yes:
        print("not run: this makes real calls on your Claude plan. Re-run with --yes.")
        return 2
    b = ClaudeCliBackend("plan", BackendConfig(kind="claude_cli", model=a.model, accepts_temperature=False))
    rows = []
    for i in range(a.calls):
        r = b.complete(PREFIX, f"What is the value of item {i}?")
        u = r.usage
        seen = u.input_tokens + u.cache_read_tokens + u.cache_write_tokens
        rows.append({"call": i + 1, "input": u.input_tokens, "cache_read": u.cache_read_tokens,
                     "cache_write": u.cache_write_tokens, "output": u.output_tokens,
                     "cache_read_share": round(u.cache_read_tokens / seen, 4) if seen else None,
                     "num_turns": r.raw.get("num_turns"), "list_price_usd": r.raw.get("list_price_usd")})
        print(json.dumps(rows[-1]))
    later = [x["cache_read_share"] or 0 for x in rows[1:]]
    extra = [x["call"] for x in rows if (x["num_turns"] or 1) > 1]
    verdict = {"min_share_after_first": min(later) if later else None, "calls_with_extra_turns": extra,
               "relay_stays_unbuilt": bool(later) and min(later) > 0.8 and not extra}
    Path(a.out).write_text(json.dumps({"model": a.model, "rows": rows, **verdict}, indent=1), encoding="utf-8")
    print(json.dumps(verdict))
    return 0


if __name__ == "__main__":
    sys.exit(main())
