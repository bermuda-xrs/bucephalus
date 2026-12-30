# Deferred: open issues only

An entry is removed in the change that closes it; its history is in git and CHANGELOG.

| entry | state |
|---|---|
| D2 | open: diagnosis, no measurement at risk |
| D16 | open: checked at run start and in the console for Ollama-served backends; not for other servers |
| D26 | open: needs a bot token and an API key (the user's); D31 closes with it, and M1's first live tier resolution |
| D31 | open: the Anthropic adapter's stall detection has seen no live call; closes with D26 |
| D27 | open: the bot's queue, with D26 |
| D32 | known and accepted |
| D33 | open: a HARNESS_VERSION change; its criterion is measured at zero |
| D78 | known: a read-only MCP tool's arguments are checked by heuristics; `path_args` or `strict_paths` closes it per server |
| D80 | known: what a hook collects from the workspace (a `conftest.py`) runs outside the sandbox |
| D81 | decided: dashboard features not built, each needs its own plan and the user's go |
| D83 | decided: webhooks answer on loopback only; reaching them from another machine needs its own plan |
| D93 | open: Sign in with ChatGPT and `api_mode: responses` have made no live call; no `codex exec` fallback |
| D87 | open: `claude_cli` has made no live call; `scripts/measure_claude_cli_cache.py --yes` (the user's Pro plan) decides the relay |
| D89 | open: W2 recall is built; its needle and cache-hit measurement waits for the user |
| D86 | open: rulesets are not read before a push; the merge commit's names wait on D96 |
| D85 | known: a plan-limit switch lasts for the process; a subscription run has no token cap yet |
| D84 | known: the run board's limits (one session per item; parallel workers are threads in one process) |
| D91 | open: G-B and G-N built against fakes; no live GitHub call yet, and the tunnel is the user's |
| D92 | known: the arsenal's limits (items cannot import items; fixed decay floor) |
| D94 | known: editors get no diffs over ACP; review in the editor's source control |
| D95 | known: the test sandbox's limits (children that do not import `agent`; programs not on the denylist) |
| D96 | open: the merge setting has merged nothing live; unattended merges use the App token once the user sets it up |
| D98 | open: the GitHub App has minted no live token |
| D100 | known: whether a model accepts disabled thinking comes from a per-id table, not the Models API |
| D97 | open: the Copilot backend (S4) is built against a fake SDK client; no live call yet |
| D99 | open: the Grok backend (S6) is built against a fake `grok`; no live call; limit message and some flags unverified |
| D101 | open: G-D repair runs PR checks through G-X, which refuses until D102's base image exists; built against fakes |
| D102 | open: G-X isolation is built against a fake `wsl`; the base image and the live run wait for the user |
| D103 | open: G-E self-hosted Actions runner is planned, not built |
| D104 | open: G-F read-only GitHub MCP server is planned, not built |
| D90 | open: search is BM25 only, and `run` has no writer yet |
| D105 | open: a GitHub program that stops between a finished task and its push leaves the push undone |
| D106 | known: what the sandbox still allows, and what was not tried on a real Mac or in the packaged app |
| D107 | known: small limits left after the third review |

---

## D107 - what the third review left (2026-12-27)

- With a skill in use, the search for matching skills at the start of a task still reads the whole history.
- `verify_program` sees only the first folder of a task's scope.
- A repair round that changes no file can still make an empty commit.
- An exported conversation gives only the short reason of a failure ("crashed"); the console and the command line give the
  whole one.
- `runs/promotions.jsonl` and `runs/outbox.log` are appended without a lock. Two programs that write at the same moment
  could mix two lines. No check reads them as proof.
- What GitHub sends for a review comment that polling finds was built from its documentation. The first live poll (D91)
  shows whether it is right.
- A wait that Telegram asks for is kept up to a minute; a longer one is tried again after a minute.
- Whether a ChatGPT plan takes plain function tools, or wants them in a namespace, needs a live call (D93).
- Whether WSL still sets `WSL_INTEROP` when interop is off needs a live run (D102). If it does, isolation refuses to start.
- Plain webhook tasks keep a fifth of the usual budget; only GitHub and Telegram tasks have their own setting.
- Closing the console while it makes or checks a backup, or rewinds a task, waits until that is done.

## D106 - limits of the sandbox after the second review (2026-12-25)

- The pytest check may read a `.env` or `config.yaml` deeper in the task's folder, because a project's own tests often do.
  `run_code` and `run_command` may not. `run_sandboxed(..., protected_names=True)` would close it for the check too.
- The guard lives in the same process as the program (D32). A program that searches Python's internals can reach it. The same
  holds for the sign by which the pytest check knows that pytest reached its end.
- On macOS a program that sets its own alarm cancels the one that ends it after its time. Children of a program that may
  start programs can outlive a Bucephalus that was killed, on Linux and macOS.
- Keeping a file's access list on macOS is tested in CI only. The packaged app's UTF-8 option (`packaging/build.py`) has
  not been built yet.
- Copilot (D97) gives no sign that an answer was cut at the output limit, so a cut tool call is not noticed there.

## D105 - a finished GitHub task whose push was lost (2026-12-25)

A GitHub task that was running when its program stopped is taken up again, and so is a lost merge step. One gap is left:
when the program stops after the task is done and before its push, or before the question about the push, nobody takes up
the push. A repair round that is stopped at that point stays open. The work is in the task's worktree, and
`bucephalus pr <task>` pushes it by hand.
**What closes it:** the poller takes up done tasks without a push, with care for tasks from before that change.

## D104 - G-F read-only GitHub MCP server: planned, not built (2026-12-21, Wave D)

The plan is X2 section "G-F": a built-in `github` MCP server from the pinned official release, read-only by flag,
by a frozen tool allowlist and by a read-only G-C token; output is untrusted; local and IDE origins only.
User steps once built: download v2.4.1's Windows zip, check its SHA-256, unzip, run `bucephalus github mcp setup`.
Needs the G-C App installed. The build carries its own HARNESS_VERSION bump (new tool text).
**What closes it:** the PR merged with the plan's tests green, and a live attended task reads an issue and a PR through
`mcp__github__*` with no write tool registered.

## D103 - G-E self-hosted Actions runner: planned, not built (2026-12-21, Wave D)

The plan is X2 section "G-E": one JIT runner per vetted `bucephalus/` job in a fresh G-X distro, behind a
name-filtering proxy, with tokens from a second, runner-only GitHub App. Off by default, opt-in per repo.
User steps once built: create the second App, download Ubuntu Base 24.04 and the runner tarball (checked by SHA-256),
run `isolation setup --runner`, require fork approval, add a `runs-on: [self-hosted, bucephalus]` job, turn it on.
Needs D102's G-X image first.
**What closes it:** a live `bucephalus/` push job runs green in a fresh distro and leaves no distro or runner, and a
fork PR's job mints nothing.

## D102 - G-X isolation has not run live (2026-12-21, G-X)

`execute/isolate.run_isolated(worktree, argv, *, timeout_s)` is tested only with a fake `wsl` (`tests/test_isolate.py`);
`wsl` is on the test sandbox's denylist.

**Why WSL2.** This machine is Windows 11 Home, so Windows Sandbox is not available. Docker and Podman are not
installed. WSL2 is installed (2.7.11, kernel 6.18). Each run imports a fresh distro from a clean Alpine image into a
temp folder and unregisters it in a `finally`. A run left behind by a killed process is swept by the next run once
the pid in its name is dead. Only names matching `bucephalus-iso-<pid>-<8 hex>` are ever unregistered. The user's
Debian is never started, exported or unregistered.

**What a run guarantees** (checked by the run script as root before the command starts; if a check fails, the run
refuses with `IsolationUnavailable`):
- The worktree is copied in as a tar on stdin, not mounted. `.git`, `.ssh`, `.claude`, `.codex`, `.aws`, `.config/gh`
  and similar folders are left out, and so are `.env*` (but not `.env.example`), `.netrc`, `.git-credentials`,
  `.pypirc`, `.npmrc`, `keys.json`, `credentials.json`, `id_*`, `*.pem`, `*.key`, `*.p12` and `*.pfx`. Symlinks
  are copied as links and never followed. No set-id bits.
- No Windows drive or host share. drvfs, 9p and virtiofs mounts and `/mnt/wsl` are unmounted, and the run refuses if
  any remain. The image's `wsl.conf` turns off automount, interop, the Windows `PATH` and GPU. The run refuses if an
  interop socket or `WSL_INTEROP` is present.
- No secrets. `wsl.exe` gets `SystemRoot`, `WSL_UTF8=1` and an empty `WSLENV`, so no Windows variable crosses.
  The command runs under `env -i` with only `HOME`, `PATH` and `LANG`. The keystore, `~/.claude`, `~/.codex`, `gh`
  config and SSH keys are never read.
- The command runs as a fresh uid (60000-64999) through `setpriv`, with no groups, no capabilities (bounding set
  emptied) and `no_new_privs`. Set-id bits are stripped from the image first, so there is no way back to root
  short of a kernel exploit.
- Network: the command runs in its own network namespace with a private loopback. Its one link is a veth pair to the
  WSL VM. On that link, `FORWARD` accepts only TCP 443 to the IPv4 addresses that GitHub (`github.com`,
  `api.github.com`, `codeload.github.com`, `raw.githubusercontent.com`, `objects.githubusercontent.com`) and the
  hosts in `<data dir>\isolation\allow.txt` resolve to on the host at run start. Everything else is rejected.
  `INPUT` rejects everything from the link, so the VM's own services and the other distros' localhost are out of
  reach. The run refuses unless `iptables -C` finds both rules. `/etc/resolv.conf` is emptied and `/etc/hosts`
  holds the allowed names, so there is no DNS. IPv6 is turned off on both ends of the link and on every interface
  inside the run's namespace, and the run refuses unless it reads back as off. The rules are keyed to this run's
  link and are removed after the run.
- Non-IP channels: a network namespace does not cover AF_VSOCK, which reaches the Windows host directly. Before
  dropping root, the child installs a seccomp filter (`/iso/wall.py`, x86_64 only). `socket()` gets
  `EAFNOSUPPORT` for every family except AF_UNIX, AF_INET and AF_INET6. `io_uring_setup` and x32 syscall numbers get
  `EPERM`. Any non-x86_64 syscall ABI kills the process. The child checks that an AF_VSOCK socket fails under the
  filter. The run refuses unless the child reports success.
- `wsl.exe` is always `<system directory>\wsl.exe`, from `GetSystemDirectoryW`, never from `PATH` or the working
  directory.
- Limits: at most 2,048 processes for the uid and 4 GB per file. Output is capped at the last 16,000 characters.

**What it does not guarantee:**
- The allowlist is by IP, not by name. A host on a shared CDN address lets the run reach other sites on that
  address. GitHub itself is reachable, so the run can send the copied tree there (it holds no secrets).
- The run's link, chain and NAT rule live in the WSL VM's network namespace, which every distro shares. They name
  only this run's interface and are removed afterwards. If `ip_forward` was off, it is turned on for the run and
  turned off after it (two runs at once can race on that).
- Memory and disk are bounded only by the WSL VM (`.wslconfig`) and the host disk the VHD grows on. Unprivileged
  user namespaces stay available, because turning them off is VM-wide.
- It does not protect against a kernel exploit, or against WSL itself.
- Packages are only what the image holds (python3, pip, git): PyPI is not on the allowlist.
- Hyper-V firewall rules are not used. They apply to the whole WSL VM, so they would cut the user's Debian too, and
  they need admin rights. The in-VM rules need neither.

**[user] steps** (no admin rights needed):
1. Download `alpine-minirootfs-3.25.1-x86_64.tar.gz` (3,722,961 bytes) from
   `https://dl-cdn.alpinelinux.org/alpine/v3.25/releases/x86_64/alpine-minirootfs-3.25.1-x86_64.tar.gz`, then check
   it against the `.sha256` file published beside it:
   ```powershell
   $u = "https://dl-cdn.alpinelinux.org/alpine/v3.25/releases/x86_64/alpine-minirootfs-3.25.1-x86_64.tar.gz"
   $f = "$env:USERPROFILE\Downloads\alpine-minirootfs-3.25.1-x86_64.tar.gz"
   Invoke-WebRequest $u -OutFile $f
   (Invoke-WebRequest "$u.sha256").Content
   (Get-FileHash $f -Algorithm SHA256).Hash
   ```
2. Build the base image once. This runs `apk add python3 py3-pip git iproute2 iptables util-linux setpriv` in a
   throwaway distro, writes `wsl.conf`, exports `<data dir>\isolation\base.tar` and unregisters the distro:
   `.\bucephalus.ps1 isolation setup "$env:USERPROFILE\Downloads\alpine-minirootfs-3.25.1-x86_64.tar.gz"`
3. Optional: put the model endpoint's host name in `<data dir>\isolation\allow.txt`, one host per line (on this
   machine, `C:\Users\char1\AppData\Local\bucephalus\bucephalus\isolation\allow.txt`).
4. Run the live tests: `python -m pytest -n 0 -q tests/test_isolate.py --live -k live`.

**What closes it:** both live tests pass on this machine. The first checks the uid, GitHub reachable, `1.1.1.1:443`
and `8.8.8.8:53` blocked, no `/mnt/c`, and a bare env. The second checks that a timeout leaves no distro behind.
Then G-D can run untrusted checks through this seam.

## D101 - review and CI repair: what is not wired yet (2026-12-21, G-D)

G-D is built and tested against fakes; nothing has called GitHub or a model. Open:
- The isolator is wired: `repair.isolator(ctx)` returns G-X's `execute.isolate.run_isolated`. Until the user
  builds the base image (D102), it raises `IsolationUnavailable`, so a round runs none of the PR's tests: the judge
  is told "not run: isolation is unavailable", and the task record (`github.repaired`) and the PR body's "Repair
  rounds" section say so. GitHub's CI runs the checks after the push, and a failure re-enters within the cap.
- The checks a round runs are `github.repair_checks` (default `python -m pytest -q`), one command for every repo.
- A comment or failed check that arrives while a round runs, while the task waits on an approval or a push ask, or
  after the task failed or halted, is dropped and the owner is notified; one that arrives while the round is still
  pending joins it. A failed or halted task is not revived by GitHub; the owner restarts it.
- A `pr_push` approval made before this change carries no head and is refused; nothing re-asks until the next round.
- Failing-check text is the failed check runs' `output` (title, summary, text) from the API, up to 20,000 characters.
  Full Actions job logs are not fetched.
- Polling sees no check-suite or workflow-run events (D91), so without the webhook only review comments re-enter.
- After any repair round the merge gate always asks a human (`when-green` never merges a repaired PR by itself).
- Each round gets a fresh clamped channel budget, so a PR can spend at most `repair_rounds + 1` clamps.
- `tasks.followup_root` is no longer written or read; the column stays until a schema cleanup.
**What closes it:** D102 closed, and one live repair round on a real PR.

## D100 - one capability is not in the Models API (2026-12-21, M1)

The Models API (`anthropic` 0.122, `ModelCapabilities`) reports `thinking.types.adaptive`, `thinking.types.enabled`
and `effort.<level>`, which the adapter uses. It has no field for whether `thinking: {type: "disabled"}` is accepted
(Opus 5.5 and Sonnet 5.5 refuse it at every effort; Opus 5 and Haiku 5.5 only up to `high`), for forced
`tool_choice`, or for the default effort.
- `tiers.DISABLE_THINKING_UP_TO` lists the ids that accept disabled thinking and the highest effort they accept it
  at; any other id, a new one included, gets no `thinking` field when config asks for `disabled` (adaptive runs).
- The adapter never sends `tool_choice`, so forced tool use needs no capability; effort is always sent explicitly.
- A pinned id skips the Models API, so it has no capability record. `tiers` holds what the older ids take (the 4.5
  models no adaptive thinking, Haiku 4.5 and Sonnet 4.5 no effort, Opus 4.5 up to `high`, the 4.6 models no `xhigh`);
  for any other pinned id, adaptive thinking and every effort level are assumed. No live call has confirmed the list.
- Mythos ids are not a tier and are priced only when listed in `cost.PRICES`.
**What closes it:** a Models API capability for disabled thinking; then the table goes.

## D99 - Grok (S6) has made no live call (2026-12-20)

`kind: grok_cli` is tested only with `tests/fixtures/fake_grok.py`. Read 2026-12-20 from xai-org/grok-build
(Apache-2.0), `crates/codegen/xai-grok-pager/docs/user-guide/` 02, 05, 07, 12, 14, 26, and docs.grok.com. Open:
- the exact usage-limit text: no exit code or event is documented for it. A non-zero exit with
  `{"type":"error"}` whose message matches usage limit, rate limit, quota, too many requests or 429 is `PlanLimit`
  (logged); auth, login, unauthorized, 401 or expired text is `NotLoggedIn`. Fix the patterns at the first live run;
- flags documented but not run: `--tools ""` (whether an empty allowlist means no built-in tools; `--deny` on every
  tool family backs it up), `--verbatim`, `--no-plan`, `--no-subagents`, `--disable-web-search`, `--max-turns 1`,
  `--effort` (passed only when `effort:` is set, since Auto may not accept every level);
- env values not run: `GROK_MEMORY=0`, `GROK_SUBAGENTS=0`, `GROK_WEB_FETCH=0`, `GROK_FEEDBACK_ENABLED=0`,
  `GROK_TELEMETRY_ENABLED=0`, `GROK_TELEMETRY_TRACE_UPLOAD=0`, `GROK_{CLAUDE,CURSOR}_{AGENTS,HOOKS,MCPS,RULES,SKILLS}_ENABLED=0`
  (the docs say "enable/disable" without naming the false value);
- the harness prefix goes into the prompt file with the tail, under grok's own system prompt.
  `--system-prompt-override` is documented without its argument form; switch to it once checked;
- grok's tools are off, so harness tools are described in the prompt and the model's JSON action is parsed as text;
  no MCP bridge (grok exposes MCP tools through `search_tool`/`use_tool`, which a single headless turn cannot be
  relied on to use);
- no sign-in status: the CLI documents no status command and `~/.grok/auth.json` must not be read, so `bucephalus
  status` prints no Grok line;
- billing: the CLI draws from the subscription's weekly pool (docs.grok.com models-and-pricing, grok.com usage
  limits); no page names headless use explicitly; `total_cost_usd` is often absent on plan traffic;
- terms residual risk: the AUP bans "unauthorized automated or non-human means". The adapter uses only xAI's own
  documented headless interface, never the private API, never the stored token, and never works around a limit;
  xAI could still read a harness driving the CLI as unauthorized automation. Recorded, not blocking.
Closing D99 needs someone with SuperGrok or X Premium+ to install `grok`, run `grok login`, and run one task on a
`kind: grok_cli` backend, fixing any flag or pattern above that differs.

## D97 - Copilot (S4) has made no live call (2026-12-20)

`kind: copilot` is tested only with a fake SDK client. It targets `microsoft-copilot-sdk` 2.x (MIT, "Copyright
GitHub, Inc."; PyPI 2.0.16, 2026-12-18), the successor GitHub's deprecated `github-copilot-sdk` 1.0.35 points to.
Read 2026-12-20 from pypi.org/project/microsoft-copilot-sdk, github.com/microsoft/copilot-sdk (python/README.md,
python/copilot/*.py), docs.github.com/en/copilot/how-tos/copilot-sdk/auth/authenticate, .../features/streaming-events
and .../features/usage-and-billing. What the sources leave open, and the code guesses:
- the Python attribute names of `session.error` and `assistant.usage` data (`error_type`, `status_code`,
  `input_tokens`, `cache_read_tokens`, `cost`): the generated file maps camelCase to snake_case, but the classes were
  not read; the code tries both spellings;
- which `errorType` or status means which sign-in state: the docs give only the examples `authentication`, `quota`
  and `rate_limit`; 401 or authentication text is "not signed in" ("expired" in the text says so), 403 "no Copilot
  access", 402, 429, quota, credits or premium-request text `PlanLimit`. `send_and_wait` raises a bare `Exception`,
  so the backend reads the `session.error` event itself;
- `session_limits_exhausted.requested` (AI credits) waits for an answer; the backend stops the turn instead;
- whether an empty `available_tools` means "no tool" or "every tool" is not documented. The runtime is held down
  anyway: `mode="empty"` (no built-in tools), a permission handler that rejects every request (harness tools skip
  permission and only record the call), config discovery off, no MCP, a fresh temp working directory removed after
  the call, and an env without `GH_`, `GITHUB_`, `COPILOT_`, provider, `_TOKEN`, `_API_KEY` or secret-like names;
  `copilot.session.PermissionDecisionReject` is read from the docs, not run;
- `RuntimeConnection.for_spawned_stdio(env=...)`, `copilot.tools.Tool(..., is_terminal=True, skip_permission=True)`
  and `copilot.rpc.AccountGetQuotaRequest` (for `bucephalus status`) are read from source but never run; if the
  import path is wrong, status reports "not signed in";
- the runtime may still fall back to the `gh` CLI's stored sign-in (last in the SDK's documented order); Bucephalus
  itself reads no other program's login, and keeps `GH_TOKEN`, `GITHUB_TOKEN`, `GITHUB_COPILOT_API_TOKEN` and
  `COPILOT_API_URL` out of the runtime's env;
- billing: each prompt counts as premium requests at the model's multiplier (`assistant.usage.cost`, summed into
  the call's `premium_requests`); which models are 0x is not documented; rate limits are unpublished. No dollar
  price is recorded for Copilot calls.
Closing D97 needs someone with a Copilot plan to `pip install 'bucephalus[copilot]'`, run `copilot login`, and run
one task on a `kind: copilot` backend, fixing any name above that differs.

## D96 - the merge setting: what waits for G-C or a live run (2026-12-19, G-M)

`github.merge` (`never`, `ask`, `when-green`; default `when-green`) is built and tested against a fake `Gh` only.
- No live merge has run. The `gh pr checks --required`, `gh pr view --json` and `gh pr merge --match-head-commit`
  shapes follow gh's documented JSON fields; the first real PR checks them.
- Unattended merges (when-green after the watcher, and approved `pr_merge` in `run_pending`) use the App token once
  the user sets the App up (G-C, D98); until then, the user's `gh` login.
- The merge step runs after the checks watcher, a daemon thread of the process that pushed (D91): if that process
  exits first, nothing is merged or asked. An `ask` waits in the approvals list; `bucephalus github run` or `poll`
  merges it once approved.
- GitHub tasks run with `always_pass`, so `when-green` merges only where the judge (W5) actually ran and passed;
  otherwise it asks.
- `when-green` marks the draft ready before the final branch-protection read. If protection then blocks it (for
  example, a required review), the PR stays ready-for-review and the merge is asked for.
- The merge commit carries no Requested-by or Approved-by trailers yet (D86); the `pr.merged` event records who.

## D95 - the test sandbox's limits (2026-12-19, R7)

`tests/sandbox.py` fences the test process and every child that imports `agent`. Known gaps:
- A child that does not import `agent` (a fake script, an MCP server, a hook) has only the scratch environment and the
  logging stubs on `PATH`: it could still open a socket or start a program not named on the denylist. MCP and hook
  children also drop `BUCEPHALUS_*`, so a nested `python -m agent` under them is unguarded.
- The denylist is names (`claude`, `codex`, `gh`, `ollama`, `docker`, `npm`, `npx`) and their real paths; a program
  started through an interpreter (`node .../cli.js`) is not recognised.
- A refusal after a test's teardown (a daemon thread such as `checks.start_watcher`) fails the next test in that worker,
  not the one that started it.
- The end-of-run check compares the checkout's `agent.db*` and the real Bucephalus data and config folders; a real
  Bucephalus running at the same time changes them too and fails the run.
**What closes it:** a per-test OS sandbox (job object or namespace) with no network, which the suite does not have.

## D94 - editors get no diffs over ACP (2026-12-15, I2)

`bucephalus acp` reports tool calls by name and preview, with no diff content, and edits files through its own tools
and gate, not the editor's file system. So no editor (Zed, JetBrains, VS Code) shows a diff in its agent panel; the
change is reviewed in source control. X2 asked for diffs in VS Code's diff view. Closing it: put a `diff` content
block on the `tool_call_update` of a file-writing tool (old and new text, from the receipt). A protocol-only change,
no prompt bytes; the ACP Client extension would have to render it.

## D2 — The cause of the pathological model call is unknown

**Severity:** blocking for the cost axis, mitigated but not diagnosed.

Three occurrences: 2465 s (v3 ladder probe), 2539 s for 512 tokens in L6
(~0.2 tok/s against a normal 2–3), and 1499.8 s historically. That is 29×,
17× and 18× their run medians.

The freeze exception added **detection and recovery** — abort below 25% of the
running median, re-run once, exclude on a second stall — so it can no longer
be scored as a task failure. **It does not explain the stall.** Candidates not
yet separated: llama.cpp KV-cache behaviour, OS paging of worker pages,
thermal throttling, OneDrive I/O contention.

**Why deferred:** the measurement is protected. The diagnosis is a research
task in its own right.

---

## D16 — Per-backend context windows are unreachable over the OpenAI protocol

**Severity:** would silently corrupt a measurement if the server is started
without `OLLAMA_CONTEXT_LENGTH`. Mitigated by both launchers setting it.

The OpenAI chat-completions API has no `num_ctx`, so every `openai`-kind
backend gets whatever window the server allocates. One server-wide value
cannot satisfy two backends declaring different `usable_context_window`s —
`config.openai.yaml` has a 3B asking 16384 and an 8B asking 8192 against the
same URL.

Budgeting BELOW the server's window merely wastes it. Budgeting ABOVE it is
the corrupting direction: M3.4's ceiling is computed from a number the server
will not honour, and Ollama truncates without an error.

**Detected, in the console, for the executor on an Ollama server** declared
`model_server: ollama` (2026-10-10): Ollama's `/api/ps` reports the loaded
model's `context_length`; the model picker shows a warning when it is under
the backend's configured window, and Run model returns it. Checked against a
real Ollama 0.40.2. **Since 2026-10-12** `run_task` checks at start and records
`model.window_short` (the CLI prints it, the console and `exec` receive it as
`alert.window`). **Still open:** servers other than Ollama have no such route; two
backends asking different windows of one server still cannot both be satisfied.

SPEC-DELTA C29.

---

## D26 — the Telegram transport has never made a live call

**Found:** 2026-09-08, by instruction. Phase 8 carries a STOP before a real
bot token.

`HttpTransport` is written and unexercised. Everything above it — the
allowlist, the drop path, task creation, the park, the buttons, the callback,
the re-verification, the finality guard — is driven end to end through
`FakeTransport`, so the LOGIC is tested and the four HTTP calls are not.

**Consequence:** the shape of Telegram's `getUpdates` response, the exact
`inline_keyboard` payload, and the callback_data round trip are asserted
against my reading of the API rather than against the API. Same standing as
the Anthropic adapter (D31), marked the same way in the module docstring.

**Why deferred:** running it needs a real bot token, which is the user's
decision, not mine.

**What closes it:** one session with a token and a private chat. Check first
that `getUpdates` returns `{"ok": true, "result": [...]}` with `update_id`
where this expects it, and that a pressed button delivers `callback_query.data`
unchanged. Those two are the only places a wrong guess is silent rather than
loud.

---

## D27 - one task at a time, and the bot has no queue (the receipt half CLOSED 2026-09-30; the bot's loop stays open)

**Found:** 2026-09-08, building A4.1.

`serve_forever` runs a task inline before polling again, so a second message
arriving during a run waits for the poll rather than being queued, with no
acknowledgement that it is waiting.

**The constraint under it is gone (2026-09-30).** The chain lock was held
across every side effect, so concurrent runs could not exist. `execute_once`
now claims its receipt row before the effect and fills it in after (the
protocol `kernel/db.py` had described as the honest fix): the lock is held for
row writes only; a run that died inside an effect leaves a claim that a replay
reports as `outcome_unknown` rather than repeating (a crash between a send and
its receipt used to send twice); two threads with one key run it once. Tests,
red first: `tests/test_m1_kernel.py` (`test_a_run_that_died_mid_effect_does_not_repeat_it`,
`test_a_slow_effect_does_not_hold_the_chain`, `test_a_failed_effect_can_be_retried`).

**Still open, and why it is not built:** the Telegram loop itself - an
acknowledgement ("queued, one ahead") and a real queue in front of it. It is
the D26 transport, which has never made a live call, so changing it without
one would be untested code on the one path that talks to strangers. It waits
with D26 for a token; the lock no longer stands in its way.

**D26 now holds TWO unexercised live paths, 2026-09-13**, by instruction: the
Telegram transport, and the Anthropic adapter's streaming path (built; no live
call yet). They close together whenever a token and a key appear.
The Anthropic half needs one trivial `--profile mixed` task: confirm tokens
reach a surface while the turn is running, that `cache_read_input_tokens` is
non-zero on the second call, and that a refusal is reported rather than
rerouted.

---

## D31 — the Anthropic path's stall detection is UNVERIFIED (wired 2026-12-11; UNDER D26: one decision unblocks both)

**2026-12-11: wired, by instruction.** The adapter now runs the same `StallWatch` as the other two: a stream that
falls below 25% of its running median is a `ModelStall`, an SDK timeout is one too, and `BUCEPHALUS_INJECT_STALL`
reaches it. Tested only against a fake stream (`tests/test_anthropic_streaming.py`). **Still open:** one live call
confirms the rate keys on real chunks; it closes with D26.

**Found:** 2026-09-13, writing the entry for the adapter's missing streaming (since built).

`StallWatch` protects the OpenAI-protocol adapters. The Anthropic adapter never
had it, streaming or not. Wiring it is small, but it would be the second
unverified behaviour added to a path that has made no live call; it belongs in
the same session as D26's verification.

**D30 CLOSED 2026-09-13.** Decided by instruction: 9.2 is withdrawn, not
deferred. The child session is seeded by reference. See SPEC-DELTA C49.

---

## D32 — the sandbox is a door, not a wall (KNOWN AND ACCEPTED 2026-09-16: Phase 6 withdrawn - see FINDINGS 1.29)

**Found:** 2026-09-13, Item 2's sweep (C50).

The sandbox's audit hook now refuses reads, sqlite connections, listings and
process starts against protected state. It lives in the process it polices, so
code written to defeat it - `ctypes`, a native extension - can. It stops a model
that REACHES for a protected file; it does not stop one that is TRYING.

**What closes it:** Phase 6 (A6, a container per run), parked because Docker is
not installed. Until then, isolation holds by construction for every tool route
and by a guard for code execution, and the run record should say so.

**SQLite, 2026-09-14 (C55).** The fence reads a database string as SQLite
reads it and authorizes ATTACH; the authorizer is installed by a wrapped
`sqlite3.connect`. A `Connection` built another way, or
`set_authorizer(None)`, gets past it - the same door.

---

## D33 - tier 1 sits before ~966 tokens of tool schemas on this template

**Found:** 2026-09-13, by 9.6 (SPEC-DELTA C48).

The prefix renders tier 1 inside the system text. The local template appends the
tool schemas after the system text, so any tier-1 change invalidates the whole
schema block: the boundary took 77 s with a memory change against 36 s without.
Anthropic renders tools BEFORE system, where the same change would cost only the
system block, so the layout that is cheap depends on the provider.

**Why not changed:** moving tier 1 out of the system text changes prefix
STRUCTURE, which this project measured moving pass rates (the harness tax). That
is a HARNESS_VERSION change and needs its own STOP.

**Decision, 2026-09-13: not moved.** A memory change becomes visible only at a
session boundary, so the rebuild is paid rarely. Moving tier 1 needs a
`HARNESS_VERSION` bump, and a bump makes every published number incomparable
with every later one. A rare cost does not buy a certain one.

**Revisit when memory-change frequency rises past one threshold: a boundary
rebuild more than once per task on average.** Count `session.opened` rows whose
`memory_sha256` differs from their parent session's, and divide by tasks. The
measurement record predates sessions (283 tasks, 0 `session.opened` rows), so
the rate is unobservable there; the first run that crosses a boundary
produces the first number.

**2026-09-17: the criterion has a number for the first time, and it is ZERO.**
`bench/inventory.py` counts it across every real-model record - the 283-task
`agent.local.db` and the 5-task verification run of 2026-09-16. Sessions have
been OPENED five times and **rotated none**; tier-1 memory has been written
never. So boundary rebuilds per task is 0, against a threshold of 1, and the
decision not to move stands on its own stated terms rather than on nobody
having checked.

**Reconsidered and re-refused on the same day, with a reason the entry did not
have.** The move was proposed as the bump D38 would ride. Two arguments
against, beyond the unmet criterion:
- it trades a RARE cost for a CONSTANT one. Tier 1 leaves the cached system
  block, so it is re-processed on every step, to save ~966 tokens of schema
  re-processing at a boundary that has not yet happened once;
- it changes prefix STRUCTURE, which this project measured moving pass rates
  (the harness tax, FINDINGS 1.6-1.8), and the next thing scheduled to run is
  a G1 measurement. A structural change immediately upstream of a measurement
  is the adjacency class waiting to happen.

D38 took its bump alone instead. **This entry stays OPEN**, and its criterion
is now a thing `bench/inventory.py` re-answers rather than a thing to derive.

---

## D26 addendum, 2026-09-14 - the tests are waiting

Both live paths now have a test that runs with `--live` or `BUCEPHALUS_LIVE=1` when the credential is in the environment:
`tests/test_live_credentials.py::test_telegram_transport_live`
(`BUCEPHALUS_TELEGRAM_TOKEN`) and `::test_anthropic_streaming_live`
(`ANTHROPIC_API_KEY`, one small paid call per Anthropic backend). Both skip
without it. The same bodies run every suite against local fakes. The STOP is
unchanged: supplying either credential is the user's decision.

---

## D78 - a read-only MCP tool's arguments are checked by heuristics (2026-10-12)

A writing MCP tool either declares its path arguments (`mcp_servers.<name>.path_args`), or every string without
whitespace is scope-checked and the call parks for a human (2026-10-14). **Still open:** a read-only tool keeps the
narrower check (path-like keys, absolute, traversal, `file:` URIs, existing names, separated names under an existing
directory), so a bare new name under a non-path key is not checked, and "exists" vs "does not" shows as allowed vs
refused.

**What closes it:** `path_args` or `strict_paths: true` for that server (both tested).

---

## D80 - what a hook collects is not protected (2026-10-14)

A hook runs isolated (`-I`: no script directory, no user site, no `PYTHON*` variables) with an allowlisted environment,
and the files it names are protected state. What it loads on purpose from the workspace is not: a `pytest` hook collects
a model-written `conftest.py` and runs it outside the sandbox. README says so. **What closes it:** run hooks in the
sandbox.

## D81 - dashboard features not built (2026-11-08, expanded 2026-11-09)

Decided with the plan for the pages the console lacked (the Hermes dashboard was the reference). Each would need its own
plan and the user's go. The console's rule behind all of them: it may read, supervise and make bounded, reviewed changes;
it never fetches or runs code from the network, never sends the user's data to a third party, and never gives the agent
a power the user did not sign for.

| Feature | Why not | What would unblock it |
|---|---|---|
| Session delete, prune-delete | **Built 2026-11-15** as the tombstone design: deleting a conversation erases its tasks' content and `verify` accepts the removal only when the anchor marker and a database row agree. Prune-delete (bulk by age) stays unbuilt; archive covers tidying. | - |
| Session import | An imported task has no chain, so the console would show records nothing can verify, next to records it can. | Import into a clearly separate, never-verified area, labelled so. |
| Skills hub search and install | A skill is instructions that change the agent's prompt. Installing one from the network lets a stranger write them. The existing path, Add a candidate then the paired-trial gate, is the point of the project. | A hub whose skills arrive only as candidates and still pass the gate; fetching is the part to design. |
| MCP catalog and install | Downloads and runs third-party code with the user's permissions. | Pinned, hash-checked packages run inside the sandbox. The MCP page today only tests servers you already listed. |
| Plugins UI | Plugin JavaScript on the console's origin could read the bearer token and sign plans, defeating the two-touch rule. | A separate-origin sandbox for plugin code, with no access to the token. |
| WhatsApp onboarding | Needs a third-party Node bridge that holds a logged-in session to your phone. | A bridge you audit and pin, or an official API path. |
| Debug share, shared metrics | Send your conversations or usage to a third party. | A local-only export you choose to send yourself (System backups already do that). |
| Update, restart, restore from the UI | Update installs code from the network. Restart kills the process serving the page. Restore swaps the live database under a running chain. **Built 2026-11-15 in our own form:** System checks a backup (its whole record verified in a temporary folder), `bucephalus restore <zip>` puts one back with the console stopped, refusing a backup that fails the check and keeping what it replaces, and System says when the code on disk is newer than the running console. | Installing an update and restarting stay yours. |
| MoA, cloud providers, OAuth | Data leaves the machine, and a benchmark run on a cloud provider no longer measures what the profile claims. | Only under `profile=mixed`, labelled in every result. The Keys page already refuses provider keys under `local`. |
| Their docs in an iframe | The CSP forbids frames, and it would advertise their product. | None wanted; the Docs page reads our own files. |

## D83 - webhooks are loopback only (2026-11-09)

`POST /hooks/{name}` is the one console route that takes no bearer token, so it is the one that must never face a
network. It refuses any request whose Host is not a loopback name or whose connecting address is not 127.0.0.1 or ::1,
whatever `BUCEPHALUS_ALLOW_REMOTE` says, and a browser request (it carries an Origin) is refused. A shared secret in a
header, stored hashed, identifies the caller; a delivery id makes a retry safe. The payload is saved as an untrusted
file, never put in the goal, and the task is a channel task: pending, plan unsigned, smaller budget, no approving.

Not built: a tunnel, a public URL or any setting that lets another machine reach a hook. That needs its own plan: TLS,
a signature over the body (HMAC, which needs the secret kept, not hashed), replay windows, and an abuse budget.

## D89 - W2 recall is not measured (2026-12-13)

`recall` and `expand` are built and tested offline. X2 W2 asks for two numbers: needle recall with recall on and off
after several compactions, and the cache-hit rate before and after. `scripts/measure_recall.py` makes them: it plants
an access code in the first of N padded files, shrinks the usable window so the task compacts several times, runs the
task with and without the two tools and prints found, compactions and cache-hit share per arm. It calls the configured
cloud backend, so it refuses to run without `--yes`. Closes when the user runs it and the numbers are recorded here.

## D90 - the search layer is BM25 only, and two of its kinds have no writer yet (2026-12-13)

`kernel/search.find` ranks with FTS5's BM25 and nothing else. Embeddings come in only if a measured miss rate on
real queries justifies them (the `ponytail:` note at `find`). `run` is a kind with no writer until the run board
(W1) calls `put()`; the arsenal (W4) writes `arsenal`. Closes when `run` is written, or when a miss rate is measured.

## D92 - the arsenal's limits (2026-12-14, W4)

- An item cannot import another item: only the code action's own imports are resolved.
- "A test written in a trusted context" means the taint tracker finds no untrusted text in the test, the test uses a
  name the code defines, and the save named no `source_url`. A web test retyped rather than pasted passes as trusted:
  the tracker's limit, as for `memory_write`. Clearing needs no human when the tracker does not see the code as
  untrusted (a later task that retypes it); when it does, the save parks for a human like any untrusted write.
- An imported untrusted-but-cleared item's code is marked untrusted in the importing task's tracker, so its literals
  cannot reach a tool call unflagged. The test run gets the same sandbox fences as a code action.
- `arsenal_get` output is always untrusted to the gate, even for the agent's own code; reuse goes through the import.
- Decay demotes a verified item unused for `days` (30), or used 5+ times with under half its code actions succeeding.
  The floor is fixed (the `ponytail:` note); tune it when real use counts exist.
- Skill generation is reopened as `skills --from-arsenal`: a verified, trusted item becomes a candidate skill with no
  drafting set, so the paired-trial gate (unchanged) refuses it until a human declares one. FINDINGS 1.27's three
  conditions for the old generator still stand; nothing drafts skills on its own.
- Deleting a task deletes the items it first saved, merged provenance from other tasks included.

## D91 - GitHub as a task source: what is not live yet (2026-12-14)

G-B and G-N are built and tested against a fake client; nothing has called GitHub. Open:
- No live call. `Gh.api` parses `gh api --include`; its 304 and rate-limit handling has only met fakes. The first
  `bucephalus github poll` against a real repo closes this.
- GitHub ends a delivery that is not answered within 10 seconds. The route answers after the event is handled, which can take
  longer in a large repository; press Redeliver on GitHub's page then. Polling does not have this limit.
- A pull request that GitHub's merge queue drops is not merged again; the notice says that it was queued.
- Reaching the webhook needs a tunnel the user runs (Cloudflare Tunnel or Tailscale Funnel) to the console's
  loopback port (D83 stands: nothing listens beyond loopback).
- Tasks run in the console's own checkout: an event starts a task only when its repo is that checkout's `origin`.
  Other allowlisted repos only notify.
- `repos/{repo}/events` carries no check-suite or workflow-run events, so polling never sees a failed check. Bucephalus's
  own pushes are covered by the watcher, which reports and starts no task; re-entering the task is G-D.
- The watcher is a daemon thread of the process that pushed. If that process exits first, the report is lost.
- Webhook deliveries create pending tasks; `bucephalus github run` (or `poll`, which runs them between polls) runs them.
- A failed check or a review comment on `bucephalus/<an existing GitHub task id>` re-enters that task and worktree
  (G-D, D101); it starts no new task.
- In `manual` and `plan` the push is asked for after the task is done, as a `pr_push` approval on the finished task.
- Only the stored notification carries the hourly "N more" summary; Telegram is not sent one.
- The Telegram copy of a notification leaves out the link: `HttpTransport` is pinned until its first live call (D26),
  so it cannot be told to turn link previews off. The link is in `bucephalus notifications` and the console.
- Until the user sets up the GitHub App (G-C, D98), API calls and pushes use the user's `gh` login.

## D98 - the GitHub App has minted no live token (2026-12-20, G-C)

G-C is built and tested against a fake transport and a test RSA key; nothing has called GitHub. Open:
- The user creates and installs the App and stores its key (`docs/GITHUB_APP.md`). The first `bucephalus github
  poll` after that is the first live mint.
- The `x-access-token` credential helper for `git push` was checked against real `git credential fill`, not a real
  push.
- The token cache is per process. A checks watcher thread re-mints through the same cache; a second process mints
  its own.
- A refused re-mint inside the checks watcher thread (a watch longer than the token) ends that thread without a
  `github.checks` report.
- Cache entries are dropped only by `bucephalus github app-forget`; a long-lived poller keeps one expired entry per
  finished task and repo (small, in memory, never reused).

## D86 - draft PR and attribution: what is not wired yet (2026-12-13)

`bucephalus pr <task>` (G-A) and the who record (G-H, local part) are built. Still open:
- The offer is a line after `bucephalus run`, a button in the console, and a line after the editor's answer
  (closed 2026-12-14).
- A protected branch is found with `gh api repos/{owner}/{repo}/branches/<branch>`; a 404 (a new branch) counts as
  unprotected, and rulesets are not read. GitHub still enforces them at push time.
- `github_actor` is filled for GitHub-started tasks (G-B) and is the requester there; the merge commit's names
  are still open (D96).

## D93 - ChatGPT (S3) has made no live call (2026-12-15)

`bucephalus login chatgpt` and `api_mode: responses` are tested only against fixtures. Endpoints, parameters, the
refresh and revoke bodies and the error codes follow OpenAI's Sign in with ChatGPT docs as read 2026-12-15
(developers.openai.com/siwc, token-sharing-open-source pages, and auth.openai.com's openid-configuration). What the
docs leave open, and the code guesses:
- the HTTP status and body shape of a failed refresh: any 4xx is taken as "sign in again" (tokens cleared,
  `NotLoggedIn`); a 5xx or network error keeps the tokens;
- whether an OS-chosen loopback port is accepted on the first registration (the docs say only the port may vary);
- `earliest_refresh_at` is ignored; the token is refreshed 5 minutes before `expires_in` runs out;
- the ID token is not verified (no JWKS check, no nonce check): Bucephalus reads no identity from it, so
  `login_status` reports no plan name;
- two programs do not refresh at once (a lock file beside the keystore), so the rotating refresh token is not raced;
- no separate weekly-cap code exists in the docs: `subscription_sharing_usage_limit_exceeded` (the 5-hour limit on
  Plus, or an app limit) is the `PlanLimit`.
Not built: the `codex exec --json` fallback (X2 S3 step 5). Build it, like `claude_cli`, only if SIWC fails in
practice; `~/.codex/auth.json` is never read. Closing D93 needs someone with a ChatGPT plan to run
`bucephalus login chatgpt` and one task on an `auth: siwc` backend.

## D87 - `claude_cli` has made no live call (2026-12-13)

Tested only against `tests/fixtures/fake_claude.py`. The stream-json shapes, the error field names and the
`CLAUDE_CODE_EXTRA_BODY` path follow Claude Code 2.1.337 and the DirectSDK plugin's description. Closing it needs the
user: run `scripts/measure_claude_cli_cache.py --yes` (10 calls on `sonnet`, spends the Pro plan). If the cache-read
share after call 1 is above 80% and no call shows extra turns, the admission relay stays unbuilt.

## D85 - a plan-limit switch lasts for the process; no token cap for subscription runs (2026-12-13)

- A switch made after a plan limit (asked or `auto:`) is held in `AgentContext.plan_switch`: it lasts until the
  process ends, also past the limit's reset, and a run resumed in a new process meets the limit again and asks
  again. Close it when the subscription adapters report a reset time.
- X2 left the optional per-run token cap for `plan` billing open; it is not built.

## D84 - the run board's limits (2026-12-13, W1)

- One fresh child session per item. A session that spans N items, to share the prompt cache, is not built.
- Item state is the `board.item_*` events; `features.json` and `progress.md` are views, so editing them changes nothing.
- Claims carry a worker id and a lease (`limits.board_lease_seconds`, default 900). The holder renews at each child
  step, so one step longer than the lease (a slow local model, a long command) lets another worker take the item
  over; the old child halts at its next step, so up to one step's work is done twice.
- A worker id stands for one live worker: `run_board` holds a lock file per board and id (released when the process
  dies), so a second live worker with the same id is refused (`RunLockBusy`), and resumes its own `doing` items at
  once (W7). Parallel workers are `<id>/1` .. `<id>/<board_workers>`.
- A worker with nothing to claim while others hold live items returns `running` and does not wait; an item whose
  holder dies is taken over only by the next `run_board` call after its lease runs out (the supervisor's `run_due`).
- A paused item holds no lease (`board.item_paused`); the next `run_board` puts it back to `todo` with the same child,
  so the approval still applies (W7).
- W7 parallel workers are threads in the planner's process, each with its own `AgentContext` but sharing the backend
  objects; workers in other processes are not started. A worker with nothing claimable waits while a sibling holds an
  item; it does not wait for workers in other processes.
- Coupling comes from the plan: steps whose `artifact_scope` overlap, a step with no scope of its own, or a
  `depends_on` pair. A step that writes outside its declared scope is refused by the gate, so the planner's scopes are
  the contract; a plan with no per-step scopes runs fully in turn.
- The merge into the run branch is `git merge-tree --write-tree` (git 2.38 or later) and a compare-and-swap
  `update-ref`; worker worktrees are not removed after the merge, and the run branch is not checked out anywhere.
- Seconds spent by parallel workers add up in the run's `spent_seconds`, so a run budget in seconds is work time, not
  wall time. The run's money total still comes from `calls` only.
- Board children get the delegated child's tool policy (no `memory_write`, `memory_consolidate`).
- A kill between a child's spend and its board update under-charges the parent's budget by that child's last stretch.
- `progress.md` is not yet mirrored into a draft PR (G-A).

## D92 - the judge's limits (2026-12-14, W5)

- Same model as the builder, by decision; a judge from another family is not built.
- `autonomy.judge` defaults off in code (tests and configs without it run unjudged); `config.yaml` turns it on.
- `always_pass` tasks are not judged: there is no mechanical check to sit beside.
- The diff is `git diff` of tracked files in the artifact scope; new files reach the judge only through the
  task's write receipts (the last three, 1,500 characters each). Not measured on a real model (no live calls).
- The judge's reasons go back to the builder as trusted verifier feedback, like a pytest log; they are model text
  that read untrusted artifacts.
- A board item is returned once (`MAX_RETURNS = 1`); the returned item's next child does not see the reasons in its
  goal, only through its own judge's feedback.
