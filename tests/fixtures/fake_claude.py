from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

GRANDCHILD = "import os, sys, time; open(sys.argv[1], 'w').write(str(os.getpid())); time.sleep(120)"


def out(obj) -> None:
    sys.stdout.write((obj if isinstance(obj, str) else json.dumps(obj)) + "\n")
    sys.stdout.flush()


def main() -> int:
    d = Path(os.environ["FAKE_CLAUDE_DIR"])
    if sys.argv[1:3] == ["auth", "status"]:
        out((d / "auth.json").read_text(encoding="utf-8") if (d / "auth.json").exists() else {"loggedIn": False})
        return 0
    if (d / "deaf").exists():
        time.sleep(15)
        return 0
    n = len(list(d.glob("call-*.json"))) + 1
    cwd = Path.cwd()
    files = {p.name: p.read_text(encoding="utf-8") for p in cwd.iterdir() if p.is_file()}
    (d / f"call-{n}.json").write_text(json.dumps({"argv": sys.argv[1:], "env": dict(os.environ), "cwd": str(cwd),
                                                  "files": files, "stdin": sys.stdin.read()}), encoding="utf-8")
    script = d / f"script-{n}.jsonl"
    script = script if script.exists() else d / "script.jsonl"
    for line in script.read_text(encoding="utf-8").splitlines():
        step = json.loads(line)
        fake = step.get("fake") if isinstance(step, dict) else None
        if fake == "sleep":
            time.sleep(step["s"])
        elif fake == "raw":
            out(step["text"])
        elif fake == "exit":
            return step["code"]
        elif fake == "trickle":
            for _ in range(step["n"]):
                out({"type": "stream_event", "event": {"type": "content_block_delta", "index": 0,
                                                       "delta": {"type": "text_delta", "text": "x"}}})
        elif fake == "grandchild":
            pid = d / "grandchild.pid"
            subprocess.Popen([sys.executable, "-c", GRANDCHILD, str(pid)])  # noqa: S603
            while not pid.exists() or not pid.read_text():
                time.sleep(0.05)
        else:
            out(step)
    return 0


if __name__ == "__main__":
    sys.exit(main())
