import json
import os
import subprocess
import sys
import time
from urllib.parse import quote

WAITS = (5, 15, 30)
LONGEST_RUN = 60
POLL = 60
NO_RUNNER = "was not acquired by Runner"
GATE = "test (windows-latest)"


def github(path: str, method: str = "GET"):
    url = path if path.startswith("/") else f"/repos/{os.environ['GITHUB_REPOSITORY']}/{path}"
    for left in (2, 1, 0):
        r = subprocess.run(["gh", "api", "-X", method, url], capture_output=True, text=True, encoding="utf-8")
        if r.returncode == 0:
            return json.loads(r.stdout) if r.stdout.strip() else None
        if "HTTP 404" in r.stderr:
            return None
        if method != "GET" or not left:
            raise SystemExit(f"{method} {url}: {r.stderr.strip()}")
        time.sleep(20)


def unassigned(api, job: dict) -> bool:
    return (job["conclusion"] == "cancelled" and not job["steps"]
            and any(NO_RUNNER in a["message"] for a in api(f"check-runs/{job['id']}/annotations") or []))


def finished(api, run_id: int, attempt: int, sleep) -> dict | None:
    for _ in range(LONGEST_RUN):
        run = api(f"actions/runs/{run_id}")
        if run["run_attempt"] >= attempt and run["status"] == "completed":
            return run
        sleep(POLL)
    return None


def is_tip(api, run: dict) -> bool:
    repo = (run["head_repository"] or {}).get("full_name")
    branch = api(f"/repos/{repo}/branches/{quote(run['head_branch'], safe='')}") if repo else None
    return bool(branch) and branch["commit"]["sha"] == run["head_sha"]


def watch(api, run_id: int, sleep) -> str:
    run = api(f"actions/runs/{run_id}")
    while run and run["status"] == "completed" and run["conclusion"] == "failure":
        attempt = run["run_attempt"]
        bad = [j for j in api(f"actions/runs/{run_id}/jobs?per_page=100")["jobs"]
               if j["conclusion"] not in ("success", "skipped")
               and (j["name"], j["conclusion"]) != (GATE, "failure")]
        if not bad or not all(unassigned(api, j) for j in bad):
            return "a job really failed or was cancelled; not rerunning"
        names = ", ".join(j["name"] for j in bad)
        if attempt > len(WAITS):
            return f"gave up: {names} got no machine in {attempt} attempts"
        print(f"{names} got no machine (attempt {attempt}); rerunning in {WAITS[attempt - 1]} minutes", flush=True)
        sleep(WAITS[attempt - 1] * 60)
        now = api(f"actions/runs/{run_id}")
        if now["run_attempt"] != attempt or now["status"] != "completed":
            return "someone else reran it"
        if not is_tip(api, now):
            return "the branch moved on or is gone; not rerunning"
        api(f"actions/runs/{run_id}/rerun-failed-jobs", "POST")
        run = finished(api, run_id, attempt + 1, sleep)
    return "nothing left to rerun"


if __name__ == "__main__":
    print(watch(github, int(sys.argv[1]), time.sleep))
