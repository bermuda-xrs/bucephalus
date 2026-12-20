from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path


def out(obj) -> None:
    sys.stdout.write((obj if isinstance(obj, str) else json.dumps(obj)) + "\n")
    sys.stdout.flush()


def main() -> int:
    d = Path(os.environ["FAKE_GROK_DIR"])
    n = len(list(d.glob("call-*.json"))) + 1
    cwd = Path.cwd()
    files = {p.name: p.read_text(encoding="utf-8") for p in cwd.iterdir() if p.is_file()}
    (d / f"call-{n}.json").write_text(json.dumps({"argv": sys.argv[1:], "env": dict(os.environ), "cwd": str(cwd),
                                                  "files": files}), encoding="utf-8")
    for line in (d / "script.jsonl").read_text(encoding="utf-8").splitlines():
        step = json.loads(line)
        fake = step.get("fake") if isinstance(step, dict) else None
        if fake == "sleep":
            time.sleep(step["s"])
        elif fake == "raw":
            out(step["text"])
        elif fake == "stderr":
            sys.stderr.write(step["text"] + "\n")
        elif fake == "exit":
            return step["code"]
        else:
            out(step)
    return 0


if __name__ == "__main__":
    sys.exit(main())
