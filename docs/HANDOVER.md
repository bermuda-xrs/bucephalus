# Handover

State and next step. This directory plus this file is enough to continue; the why of every
change is in its commit message. `tests/test_handover_is_current.py` fails when this file drifts.

## What this is

An agent runtime on local models through Ollama: you give an objective, sign a plan, it
works unattended and reports back (two touches). Hash-chained event log, a capability gate
on tool arguments by taint, a sandboxed interpreter for model code, a console (`bucephalus serve`),
a TUI (`bucephalus tui`) and a desktop app (`src/agent/desktop.py`). The original research
question (do self-generated skills help) was retired unanswered: FINDINGS 1.27.

## Running it

Windows; Python 3.11 or 3.12; Ollama 0.32.7 or later. Traps:
- `ANTHROPIC_API_KEY` must be unset: `--profile local` refuses to start with any credential visible.
- This path has Greek characters: `pip install -e .` and `.cmd` launchers fail. Use the `.ps1`
  scripts and `PYTHONUTF8=1`. Wheel builds: `pip wheel . --no-deps -w dist`.
- Only the `bucephalus` under `OneDrive\Desktop` is live.
- The checkout was renamed from `alpha-test-1` to `bucephalus` on 2026-10-13. To rename it again, run
  `scripts/rename_checkout.ps1` from outside it: it renames the folder
  and moves its per-checkout state directory (`<data dir>\checkouts\<folder name>-<hash of its path>`)
  to match. `-WhatIf` shows what it would do.
- The venv lives at `%USERPROFILE%\.bucephalus-venv` (OneDrive deleted an in-folder one twice).

```powershell
.\setup.ps1
ollama pull granite4.1:3b
.\ollama-serve.ps1
$env:PYTHONUTF8 = "1"
& "$env:USERPROFILE\.bucephalus-venv\Scripts\python.exe" demo.py
```

`.\ollama-serve.ps1` is the project's own server on 11435; the user's Ollama on 11434 is never touched.
`demo.py` must end with the gate refusing `append_to_outbox` and `chain verifies: True`.

## B3. What each command costs

| Command | Cost |
|---|---|
| `demo.py` | ~30 s, scripted model, no network |
| `python -m pytest tests -q` | ~12 min in parallel on Windows (`-n 7` is kinder to a laptop), ~3 min in WSL2; offline |
| `packaging/build.py` | ~4 min, the desktop app (62 MB); `--probe` builds the frozen sandbox gate |
| `bench/report.py`, `bench/inventory.py` | instant, read-only |
| `bench/noise.py --runs 1` | ~2.5 h, takes the machine; resumable with its `order_seed` |
| `bench/run.py paired` | ~4 h |
| `bench/profile_run.py --suite bench/tasks` | ~35 min, 3B, control vs small profile; keep the machine awake (Modern Standby stalls it) |

One measurement process at a time (`src/agent/runlock.py`); nothing else runs during a timed run.

## State

Verified 2026-12-30 against commit `1de1dd9`: ruff and the whole suite on Windows and in WSL2 (Debian, Python 3.11), and CI
on Windows, Ubuntu and macOS. The frozen gate and the packaged app were last verified 2026-10-26 (`59fa20c`); build them again before a release.

| Fact | Value | Regenerate with |
|---|---|---|
| Branch | `main`, fast-forwarded from `harness-14` (iteration 4, two whole-source reviews, the harness-16 baseline, the console split view, harness 17) after the suite, the frozen gate, the frozen e2e and the WSL2 suite passed; tags `iteration-4-closed`, `review-2-closed`, `h16-baseline`, `harness-17`; branch `h18` (rejected candidates) kept only as tag `h18-rejected` (2026-11-08); remote `origin` = public `bermuda-xrs/bucephalus` (`main`, the tags, and the results branches `cloud-8b`, `cloud-8b-2`, `cloud-8b-fam`, `cloud-8b-cfg` and `cloud-8b-cfg-2`, which carry run results and are never merged) | `git branch --show-current` |
| Harness version | **32**, bumped 2026-12-27 to close the third review (CHANGELOG "Third review close"): the prompt digest is that of 31, but the pytest check is stricter and checkpoints store less, so runs do not compare exactly. 31, bumped 2026-12-25 to close the review round (CHANGELOG "Review round close"): the prompt digest is that of 30, but cut texts, lost calls, checks and retries are now named to the model, so runs do not compare exactly. 30, bumped 2026-12-21 to close Wave D (G-X #97, G-D #98; CHANGELOG "Wave D close"): neither changed prompt bytes, so 29's numbers compare. 29, bumped 2026-12-21 to close Wave C (W7, G-M, G-C, S4, S6, M1; CHANGELOG "Wave C close"): no Wave C PR changed prompt bytes, so 28's numbers compare. 28, bumped 2026-12-18 for the code-quality fixes: five lookup tools become `find(query, layer)` and `expand(id, page)`, and tombstones, park seeds and the small kit name `expand` (CHANGELOG "two lookup tools"); the manual is in every prompt, so 27's numbers do not compare. 27, bumped 2026-12-14 for Wave B: W4 adds `arsenal_search`, `arsenal_get` and `arsenal_save` to the tool manual (CHANGELOG "W4 arsenal"); a later Wave B PR that changes prompt bytes refreshes the 27 digest. 26, bumped 2026-12-14 for Wave A: W2 adds `recall` and `expand` to the tool manual and a session boundary keeps the prefix (CHANGELOG "W2 recall"); no other Wave A PR changes prompt bytes. 25, bumped 2026-12-08 after the feature review: `search_history`'s description says "goals, answers and actions", and the planner no longer offers an `action_mode` of `delegate` (it did nothing; delegation happens only on context overflow), so every prompt changes. Same bump: `delegate` and `clarify` leave the deny-lists (no such tools), the unread config keys `autonomy.mode`, `limits.max_refinement_iterations`, `ui.background_opacity`, `ui.spinner`, `can_parallel` and `speculative_decoding` are gone (an old config gets the unknown-key note), and `policy.md` lets the reviewer approve `edit_file`, `apply_patch` and `edit_lines` under the same rules as `write_file`; 24's numbers compare except where the planner chose `delegate`. 24, bumped 2026-11-16 for one wave of PRs: `verify_before_stop` holds the full kit too (it fired only with `run_command`, a small-kit tool); a successful `run_code` after the last change releases it, and the note names the kit's runner, so full-kit prompts change. Same bump: tool output is shown at 40% of the window on every kit (it was 400 tokens on the full and patch kits), so full-kit observations change. Same bump: conversations can be cut into a branch and merged, a follow-up in a branch sees the exchanges up to the cut, and `search_history` also finds past tool calls (one result per task) and says which conversation a hit sits in; prompts and tool schemas are unchanged (the tool's description still says "goals and answers"; say "and actions" at the next prompt change); the full-kit hold means 23's full-kit numbers do not compare. 23, bumped 2026-11-15: a conversation can be deleted, and `verify` accepts a removal only when the anchor marker and the database row agree (INVARIANTS 22 amended); prompts and tools are unchanged, so 22's numbers still compare. 22, bumped 2026-11-09 for Wave 4: `webhook` joins the channel origins (same denied tools, budget clamp and no approving as Telegram); prompts and tools are unchanged, so 21's numbers still compare. 21, bumped 2026-11-09 for the console's Wave 3: the gate protects the key file, backends and the bot read keys through `keystore`, and the Telegram allowlist is config plus a table; prompts and tools are unchanged, so 20's numbers still compare. 20, bumped 2026-11-08 for the console's Wave 1: measurement tasks carry `origin='bench'` and schedules are sealed in the anchor; the agent's prompts, tools and gate are unchanged, so 19's numbers still compare. 19 (2026-11-05): the gate compares an absolute path inside the root as its relative form (CHANGELOG "Absolute paths"); 18 let `edit_lines` anchors through; prompts unchanged since 15; `kept` numbers that include E1 from 18 and earlier do not compare, nor do numbers from 16 and earlier | `grep HARNESS_VERSION src/agent/__init__.py` |
| Toolset version | **8** (search: globs at any depth, name search with a space searches contents) | `grep TOOLSET_VERSION src/agent/__init__.py` |
| Tests | not written down | `python -m pytest tests -q`; skips are live tests (marked `live`, run only with `--live` or `BUCEPHALUS_LIVE=1`; D26) and other-OS tests |
| Test sandbox | every test runs inside `tests/sandbox.py`: no real `claude`, `codex`, `copilot`, `gh`, `grok`, `ollama`, `docker`, `npm`, `npx` or `wsl` (by name or real path; logging stubs on `PATH`), no connection but loopback on an ephemeral port (never 11434), no lookups but `localhost`, no database in the checkout or the real user folders, scratch `HOME` and user folders, secrets removed, git limited to `file`, each test's environment restored. A refusal fails the test even when swallowed. A new test that needs a real program or port says so with `real_exe(name)`, `allow_port(n)` or `network`; give it a fake instead where one can be written (`Gh(exe=...)`, a fake client, a loopback server on a free port). Children that import `agent` get the same hook (`src/agent/testguard.py`) | `python -m pytest tests/test_sandbox.py -q` |
| Lint | bug rules only | `python -m ruff check src tests scripts packaging demo.py` |
| CI | `.github/workflows/ci.yml`: ruff and the parallel suite on GitHub's Windows, Ubuntu and macOS runners, Windows in four parts (`pytest --shard K/N`), Python 3.11, every push and PR; first green 2026-10-28 (`bermuda-xrs/bucephalus#2`). `rerun.yml` reruns a job that GitHub gave no machine, after 5, 15 and 30 minutes (`scripts/rerun_unassigned.py`). The dev extras cap pytest below 9.2, which silently drops every `xdist_group` (`tests/test_xdist_groups_hold.py`) | the repository's Actions tab |
| Run board | a long task (`plan --board`) keeps spec.md in runs/<task_id>/, pinned at approval; item state is the `board.item_*` events, claimed in one transaction by a named worker under a lease that the child renews each step, so several workers can share a board; features.json and progress.md are views, never read (W1, D84). Planner and workers (W7): the planner marks items coupled when their step scopes overlap, either step has no scope of its own, or one depends on the other; coupled items run in plan order, independent ones in parallel on `limits.board_workers` threads (code default 1, config.yaml 3), each with its own worker id and lock, its own context and the item's scope, through `run_delegated` into a worktree off the run branch `bucephalus/<run>`; a child that passes its checks (and the judge) is merged into the run branch with `git merge-tree`, a conflict returns the item; a paused item holds no lease | `src/agent/plan/board.py`, `src/agent/delegate/contracts.py`, `src/agent/gitmode.py` |
| Turn loop | `src/agent/execute/loop/` (R6): `turn` runs the steps and calls the rest; `protocol` asks for and parses the model's action; `checks` holds a final answer back (read first, edit or compute first, unread pages, verify first, evaluator); `notes` keeps carry, progress, checklist and stuck warnings in the tail; `dispatch` gates and runs a tool and writes its receipt; `observe` sizes or condenses its output; `session` compacts, flushes memory and keeps park and rewind seeds; `outcome` sweeps, commits and finishes. Every file under 1,000 lines | `wc -l src/agent/execute/loop/*.py` |
| Events | only `kernel/events.EventLog` queries the `events` table: `first`, `last`, `has`, `count`, `events` (task id, types, `since`, `match`), `select(columns, rest, params)` for any other read, `delete_removed_tasks` for removal only; a test fails on SQL naming the table anywhere else (R2) | `python -m pytest tests/test_event_reads.py tests/test_no_inline_event_queries.py -q` |
| GitHub intake | G-B and G-N: a signed `github` webhook kind (`X-Hub-Signature-256`, deduplicated on `X-GitHub-Delivery`), polling with ETag as the fallback, and a checks watcher started by each push; one filter (allowlisted repo, event type, `trigger` list plus write access at event time); the `github` origin has the channel denials and the clamp; `github.mode` auto, manual or plan, with `pr_push` the one push; other people's events become notifications (20 an hour per repo); G-M: `github.merge` never, ask or when-green (default), checked after the watcher, with the `trigger` and `merge` lists also managed in the console's Channels pane; G-C: with `github.app_id`, `github.installation_id` and the App key set (`docs/GITHUB_APP.md`), polling, webhook API calls, and pushes and merges of GitHub-started tasks use a one-repo installation token minted per task (`GithubPolicy.client`); attended work keeps the `gh` login; G-D: a review comment or failed check on `bucephalus/<task>` from a trigger-listed writer reopens that same task and worktree (`github.repair`), at most `github.repair_rounds` (3) per PR, each with a fresh channel clamp; a round's commit waits until the PR's checks pass in the injected isolator (none is wired until G-X: `repair.isolator`, D101) and the judge passes, then `pr_push` updates the same PR per `github.mode`; after the cap, or a round that is not pushed, the owner is notified; it never resolves threads, requests reviews, touches `.github/workflows/` or merges, and the merge gate asks after any repair | `src/agent/github/` |
| Judge | with `autonomy.judge` on (config.yaml: on; code default off), a pass of the task's mechanical verifier is followed by a fresh-context judge call (same backend as the builder) that sees the goal, done check, artifact, diff, written files and the mechanical output, never the builder's reasoning; done needs both. Any judge error or unparsable verdict is a fail. A board item the judge fails goes back to `todo` once with the reasons, then `blocked` (W5, D92) | `JudgeVerifier` in `src/agent/assure/verifiers.py`, `src/agent/assure/mesh.py`, `src/agent/plan/board.py` |
| Open issues | `docs/DEFERRED.md`, open entries only; items added since the last wave close are in `changes/deferred/D<n>.md` | its state table |
| Search | one FTS5 index with a `layer` column every writer sets (triggers for history, ledger, skill and arsenal; `sync_memory` for memory): `kernel/search.find(conn, query, layers, limit, offset, tasks)`; BM25 only (D90); skill retrieval, the `find` tool and `bucephalus search` go through it | `python -m pytest tests/test_search_layer.py -q` |
| Arsenal | code the agent saves with its own test: `arsenal_save` runs the test in the sandbox (draft until it passes), `find(layer="arsenal")` returns signatures through the search layer, `expand(id)` the code; a code action imports a verified item with `from arsenal import <id>`, never a draft or untrusted code; `skills --from-arsenal` makes a candidate skill for the unchanged gate (W4, D92) | `python -m pytest tests/test_arsenal.py -q` |
| CLI | 37 subcommands, each smoke-tested; `acp` serves editors (docs/IDE.md: Zed, JetBrains, and VS Code through the community ACP Client extension, no extension of our own); `bucephalus pr <task>` pushes a finished git-mode task's `bucephalus/<id>` branch and opens a draft PR through `gh` (G-A); the console and editors offer the same | `.\bucephalus.ps1 --help` |
| Claude subscription | `kind: claude_cli` runs the user's signed-in `claude -p` per call (S2): own process tree, private temp folder, no `ANTHROPIC_*` or keystore secrets in its env, `PlanLimit`/`Billing`/`NotLoggedIn` stop the task; `bucephalus status` shows sign-in and plan | `src/agent/models/claude_cli.py` |
| ChatGPT subscription | `bucephalus login chatgpt` (Sign in with ChatGPT, S3): PKCE S256, loopback on 127.0.0.1, tokens only in the keystore, refreshed 5 minutes before expiry; a backend with `auth: siwc` and `api_mode: responses` is built as `ChatGPTBackend` (`src/agent/models/chatgpt.py`) and bills as `plan`; the usage-limit error is `PlanLimit`, a dead refresh `NotLoggedIn`. `api_mode: responses` also works with an API key. No live call yet (D93) | `src/agent/siwc.py` |
| Copilot subscription | `kind: copilot` (S4) talks to GitHub Copilot only through GitHub's official Python SDK (`microsoft-copilot-sdk`, the optional `copilot` extra, imported only when used): signed-in user from `copilot login`, or `COPILOT_GITHUB_TOKEN` (gho_, ghu_ or fine-grained github_pat_; a classic ghp_ is refused before any call); `GH_TOKEN` and `GITHUB_TOKEN` are kept from its runtime; bills as `plan`; premium-request, credit or rate exhaustion is `PlanLimit`, sign-in trouble `NotLoggedIn` with the fix; harness tools become terminal SDK tools, the first call is the action; no built-in tools, a reject-all permission handler, temp working directory, no config discovery. Tested with a fake SDK client only (D97) | `src/agent/models/copilot.py` |
| Grok subscription | `kind: grok_cli` (S6) runs the user's signed-in `grok` CLI headless per call (`--prompt-file`, `streaming-json`): temp working directory, no built-in tools, subagents, web search, memory or compat scanning; `XAI_API_KEY` and secret-like names kept from its env so it bills the plan; a usage-limit error event is `PlanLimit`, sign-in trouble `NotLoggedIn`; harness tools are described in the prompt and the JSON action comes back as text; `model` optional (Auto). The API-key route is `kind: openai` at `https://api.grok.com/v1`. Tested with a fake `grok` only (D99) | `src/agent/models/grok_cli.py` |
| Anthropic models | `kind: anthropic` takes a tier (`opus`, `sonnet`, `haiku`, `fable`; config.yaml: `opus` and `sonnet`) resolved to the newest listed model through the Models API at first use and cached for the process, or a full id that pins; resolution failure stops with the tier named. `calls.model` holds the exact id; prices come from `cost.PRICES` by exact id, and an unlisted id of a known tier costs the tier's highest price with `calls.price_flag = tier_max`. Thinking and effort follow the Models API capabilities, disabled thinking a per-id table (D100). Fakes only (D26) | `src/agent/models/tiers.py` |
| Platforms | Windows. POSIX has run six times, in WSL2 (`docs/evidence/wsl-2026-10-12/` is the last full checklist; the suite passed again 2026-10-25). Since 2026-10-28 CI runs the suite on GitHub-hosted Ubuntu and macOS VMs: macOS (`src/agent/platform/darwin.py`) first ran there and needed four fixes (zombies, orphan adoption, commit ratio, a 35 s reverse DNS lookup; `bermuda-xrs/bucephalus#2`). Bare-metal Linux never, and the PLATFORMS checklist has never been run on a Mac | `docs/PLATFORMS.md` section 5 is the checklist |
| Cost | every call lands in `calls` with its four token counts, dollars and `billing` (`api` or `plan`); a run (task tree) is the only money budget: it stops at its root task's budget, capped by `cost.run_budget_usd` ($100), and warns at 80%; spend is read only from `calls` (`cost.spent_usd(conn, task_id)` over a task and its children, at `run_root` the run; the task JSON holds no dollars); children draw from it and a task's own budget gates only seconds; a call is priced by the backend's frozen `cost.Price` (`price.of(usage)`) and billed per `BackendConfig.billing`; a plan limit asks, or switches per `cost.on_plan_limit` (parsed once at load; the flow is `src/agent/plan_limit.py`); its question and the manual-mode push are harness asks on the approvals table (`src/agent/kernel/asks.py`, `asker` and `decided_by` columns), answered through the same consumer as tool approvals | `python -c "from agent.cost import run_ledger"` with a task id |
| Security posture | the capability gate is the boundary; the sandbox (Job Object limits, path and network fence, protected names at any depth) constrains a mistaken agent, not a hostile one: D32, D106, D107. Text that a program read counts as read by the agent; in memory and outward tools only the program's own literals pass. Code Bucephalus did not write runs only through `run_isolated` (G-X) | |
| Isolation | G-X: `run_isolated(worktree, argv, timeout_s=...)` imports a fresh WSL2 distro from `<data dir>\isolation\base.tar` per run, copies the worktree in (no `.git`, no secret files), and runs argv as a non-root uid with no capabilities, in its own network namespace whose only route out is TCP 443 to the resolved IPv4 addresses of GitHub and the hosts in `allow.txt`; no DNS, no IPv6, no sockets but UNIX and INET (seccomp, so no AF_VSOCK to the host), no drives, no interop; the distro is unregistered in a `finally`. WSL2 because this machine has no Docker or Podman and Windows 11 Home has no Windows Sandbox. Raises `IsolationUnavailable`, never runs on the host. Fakes only until the user builds the image (D102) | `src/agent/execute/isolate.py` |
| Phase program | complete | `RELEASE.md`, "ITERATION TWO: COMPLETE" |
| Running now | nothing | `Get-Process python, ollama -ErrorAction SilentlyContinue` |
| Uncommitted | nothing | `git status --porcelain` |

Workstyle: code carries no docstrings and almost no comments; the why is in commit messages
and failing tests. Frozen docs (never edited): FINDINGS, SPEC-DELTA, INVARIANTS, RELEASE,
PLATFORMS, AUDIT files. Live: this file, `docs/DEFERRED.md`, `CHANGELOG.md`.
A PR does not edit the top of `CHANGELOG.md` or add to `docs/DEFERRED.md`, so parallel PRs do not conflict.
Its changelog entry is its own file, `changes/<slug>.md`: one `## <title> - YYYY-MM-DD (<note>)` heading and
its bullets. A new D-item is `changes/deferred/D<n>.md`: its index row on the first line, then its `## D<n> - ...`
section. Closing or changing an existing D-item still edits `docs/DEFERRED.md`. The wave close runs
`python scripts/fold_fragments.py`, which folds every fragment in and deletes it; `--check` only validates, and
`tests/test_doc_fragments.py` fails on a malformed fragment. `changes/README.md` has an example.
Before any commit: tests red first, never weaken a check. Changes reach `main` through a pull request
whose `ci` run is green on all three OSes, never by a direct push; a results branch carries only the run folders
(gitignored, so added with `git add -f`; such a push skips CI) and is not merged. Delete a branch once
it is merged.

## Upgrading the vendored graph library

`src/agent/control/force-graph.min.js` is force-graph, vendored unmodified. To move to a new release:
1. Download `https://registry.npmjs.org/force-graph/-/force-graph-<version>.tgz` into an empty folder and check its
   sha512 against the `dist.integrity` the registry lists for that version. Never run anything from it.
2. Copy `package/dist/force-graph.min.js` over ours, byte for byte (`.gitattributes` keeps line endings).
3. Put the new SHA-256 and version in `tests/test_console_force_graph.py` and `THIRD_PARTY_NOTICES.md`, and re-check the
   dependency licenses listed there.
4. Run the suite; the bundle scan (no network, eval or worker paths) and the CSP tests must pass unchanged.

## Next step

Iteration 4 (harness 15, CHANGELOG "Harness 15") measured every item on held-out generated families
(`runs/iter4-heldout-20261015`, 3B, n = 12 paired instances per item over 2 families, n = 48 for the base). On for the
small profile: C1 evidence pins and C3 ceiling 0.5 (multipage 0/6 -> 6/6 and 5/6), B2 carry and B6 compact prompt
(same passes, fewer tokens), stuck detection, the escape diagnostic, E1 hashline edits. Off: B1 (was on), B3, B4
(11 -> 3), B5, C2, the evaluator pass, the tool list. F (isolation) was not built.

Harness-16 baseline (`runs/h16-heldout-20261025`, 3B, held-out seeds 13-39 that no arm had seen, n = 112 paired
instances over 8 families, 14 each): base 54/112, all kept items together 66/112 (18 only kept, 6 only base, McNemar
exact p = 0.023), with a smaller prompt in every family. They add up on multipage (0/14 -> 11/14) and write_function
(10/14 -> 14/14), but multi_file falls 11/14 -> 7/14; only D2 had been measured on multi_file alone. Same on needle and
extract_json (14/14), unanswerable (5/14), config_edit (0/14); arithmetic 0/14 -> 1/14.

Read (2026-10-26, no code): config_edit fails because the model never edits. All 58 failed runs, every arm, call
only read_file, then answer with the path; the held-out grader says only "failed", so it re-answers to a plateau.
arithmetic fails on mental arithmetic: 21 failed runs never call run_command; median error 61%.

Not working: multi_file with the kept items together; config_edit and arithmetic on the 3B; the desktop app on Linux
without GTK or Qt; D78 and D80.

Needs the user for G-B: a tunnel to the console's loopback port (Cloudflare Tunnel or Tailscale Funnel), then
`bucephalus github hook <name>` and a repo webhook with that URL and secret; or `bucephalus github poll` with no
tunnel. Before either: `bucephalus github allow owner/repo`, and `github.bot` set to the account to assign (D91).

X2 Wave D is done except user steps: G-X (#97) and G-D (#98) are merged, HARNESS_VERSION 30. X2's Execution table
ends with Wave D. G-E (self-hosted runner, D103) and G-F (read-only GitHub MCP server, D104) are plans in X2; each is
built only when the user picks it.

Needs the user for G-X (D102): download the Alpine minirootfs named there, then
`.\bucephalus.ps1 isolation setup <file>` once, then the two live tests in `tests/test_isolate.py` with `--live`.

Needs the user: the W2 recall measurement, `python scripts/measure_recall.py --config <config> --yes` (paid cloud
calls; D89); cloud compute for the 8B arithmetic run (plan item 1; 7.23 GB, 4.69 GB free here); D26 credentials;
a Mac for the PLATFORMS checklist (CI runs only the suite there) or bare-metal Linux.

multi_file leave-one-out (2026-10-26, same seeds, n = 14 per arm): base 11, kept 7; kept without B2 7, B6 7, C1 6,
C3 6, the stuck check 9, the escape check 7, E1 10. No single item restores it; two search traps do: glob='*' matched
only top-level files, and search(names=true, pattern='def name') matched no file name, after which the model answered
the example path from the question. Harness 17 fixes both in the tool (TOOLSET_VERSION 8); kept multi_file 7 -> 13/14
with 30% fewer prompt tokens, base 11/14 (`runs/h16-searchfix2-20261026`).

Harness 17 items, held-out seeds 13-39, n = 14 per family, against base (`runs/h16-heldout-20261025`): F1 `edit_first`
(hold the answer on a program-checked task until a file changed) config_edit 0 -> 9, write_function 10 -> 13, ON for
the small profile. F2 `compute_first` (hold a numeric answer until a script ran) arithmetic 0 -> 1 at twice the
tokens: the 3B cannot write and run a working script, OFF. The F1/F2 holds were designed from failures read on these
same seeds; the harness-17 baseline below confirms them on fresh seeds.

Harness-17 baseline (2026-10-27, dev seeds 0-26, n = 14 per family, `runs/h17-dev-20261027`): kept 81/112, base
54/112; kept alone passes 29, base alone 2, McNemar p = 5e-7. Per family, base -> kept: multipage 0 -> 14
(p = 0.0001), write_function 6 -> 13 (p = 0.016), config_edit 0 -> 5 (p = 0.06; 9 on the held-out seeds),
unanswerable 7 -> 8, multi_file 13 -> 12, arithmetic 0 -> 1, needle 14 -> 14, extract_json 14 -> 14. Prompt tokens
per family 0.4-0.9x base, except config_edit 2.4x (the edit hold's extra turns).

G1 `calc_tool` (branch `calc`, a tool for exact arithmetic on numbers and + - * / // % **, off by default), same dev
seeds against base: arithmetic 0 -> 1, extract_json 14 -> 14. The 3B called it in 1 of 14 arithmetic runs (the one
pass) and answered from its head in the rest. Not merged; branch `calc` deleted at the user's word.

Kept's failures on those dev seeds: config_edit 9/14 rewrite the whole file with write_file and lose or invent
settings (edit_lines is offered and never used); unanswerable 6/14 split into copying the sentence's full stop
("60 minutes." for "60 minutes") and answering a question the document does not answer, each resubmitted unchanged
until the plateau.

H18 candidates (branch `h18`, off by default, `SEEDS` 40 -> 80), on top of kept, fresh held-out seeds 41-67, n = 14
per family (`runs/h18-fresh-20261027`). H1 `write_diff` (an overwrite's receipt lists the lines it removed and added;
untrusted, it quotes the old file): config_edit kept 5 -> 6 (2 only kept, 3 only H1, p = 1), write_function 14 -> 14.
H2 `repeat_note` (an answer resubmitted unchanged after it failed, with no file changed since, is named as such):
unanswerable 4 -> 4, arithmetic 0 -> 0, the same runs passing; the note was sent and the model resubmitted the same
answer anyway. Both rejected; `h18` not merged. Kept against base on the same fresh seeds: config_edit 0 -> 5,
write_function 8 -> 14 (p = 0.03), unanswerable 5 -> 4, arithmetic 2 -> 0.

8B run (2026-10-28, a CPU-only cloud container, `bench/profile_run.py --suite bench/tasks --arms
control,full8b,small8b`, 3 reps x 5 tasks, branch `cloud-8b`, raw data `runs/cloud-8b/cloud-8b-full.tar.gz`):
control 4/15, full8b 9/15, small8b 9/15. Not a model comparison: `--out` was relative, so the config root was too,
and glob found no file in scope (full8b answered 0 on negative-control) and a path the harness showed was refused
when sent back (small8b could not read page 2 of the handbook). Fixed (CHANGELOG "Relative data dir"). The 8B's
other failure is its own: full8b re-read page 1 of 8 and invented ticket IDs. Temperature 0 was not deterministic
there: one prompt gave different code across reps.

8B re-run on the fix (2026-11-01, same command with `--out runs/cloud-8b-2`, code `917ab9b`, branch `cloud-8b-2`, raw
data `runs/cloud-8b-2/cloud-8b-2-full.tar.gz`): control 4/15, full8b 10/15 (1 crash), small8b 9/15; against control
p = 0.0703 and 0.2266, still a sighting (about 5 distinct tasks). The fix took effect: tool paths are absolute, full8b's
glob in the work folder finds the files, so negative-control passes in all 3 reps (was 0/3), and nothing inside it is
refused. Still failing: small8b's negative-control is `stuck`, searching only `.` (the run root, refused 15 times);
handbook-recall fails in every arm (small8b reads all 4 pages and names 1 of the 3 IDs, INF-6218, every rep; full8b
invents IDs). full8b rep 0's crash (extract-json, HTTP 500) and its write-function budget overrun came from a cold 8B
load, not the model: `profile_run` warmed only the 3B before timing (fixed, CHANGELOG "Warm each arm's model"). The
container was 30-60% slower per output token, so wall times and wall-clock budget statuses do not compare with the
first run (control's write-function ends `budget_exhausted`, not `max_steps`). A scan of the 232 run folders on this
machine found relative tool paths only in `profile-readfirst-20261011`; the h16, h17, h18 and iteration-4 numbers used
absolute roots and stand.

Families on the 8B (2026-11-03, branch `cloud-8b-fam`, code `1e593f8`, dev seeds 0-26, n = 14 per family, window
16384, budget 1800 s, raw data `runs/cloud-8b-fam/cloud-8b-fam-full.tar.gz`; the 3B on the same instances in
brackets): arithmetic base 4 [0], kept 2 [1]; config_edit base 14 [0], kept 0 [5]; unanswerable base 14 [7], kept 13
[8]; totals base 32/42 [7], kept 15/42 [14]. No crash, no instance beyond 700 s. The 8B on base settings beats the 3B
on every family (config_edit p = 0.0001, unanswerable 0.0156). Two findings: (a) arithmetic is answered from the
model's head, 28/28 instances called only `read_file` and never `run_command`; (b) under `kept` every `edit_lines`
call was refused by the gate (21 refusals, 14/14 instances): its anchors are copied from the read output, which the
taint tracker marks untrusted. Fixed in harness 18 (CHANGELOG "edit_lines anchors"); the 3B never called the tool, so
E1 was untested for it. The unanswerable failures left are the exact-match grader (`29 spaces.` with a full stop).
The cloud-8b-fam NOTES say the 3B scored 4-8/14 on unanswerable; on these instances it is 7 (base) and 8 (kept).

Config_edit on the 8B after harness 18 (2026-11-05, branch `cloud-8b-cfg`, code `5d082e2`, two attempts: the first
warm-up timed out loading the 8B, HTTP 500, no instance ran; the second loaded in 158 s and ran all 42 in 189 min; raw
data `runs/cloud-8b-cfg/cloud-8b-cfg-full.tar.gz`): base 14/14, kept 0/14 (all `plateau`), kept-E1 14/14. The anchor
fix did not make `edit_lines` usable: 26 gate refusals in 14/14 kept instances (21 before), 4 calls went through and
all four failed verification. Without E1 the 8B passes, so hashline editing is what costs it 14 instances. The refused
calls' arguments were not logged, so the cause of the rest is unknown; a replay on the real read output shows three
shapes still untrusted: an absolute path copied from the read output, an anchor with the line text appended
(`8:f5|on_hour = 52`), and content restating a line already in the file. The harness-18 claim that the anchor was the
cause is true for one shape only. `human.denied` now logs the call and the untrusted arguments (CHANGELOG "Denied
calls say why").

The denied-call log (2026-11-05, branch `cloud-8b-cfg-2`, code `37651ae`, two attempts: the first warm-up timed out,
the second ran all 28 in 132 min; archive SHA-256 `347bf5ee...a7e9`): base 14/14, kept 0/14 again. All 26 kept
refusals are `edit_lines` with `untrusted_args == ["path"]`, none on `start`, `end` or `content`, and in every one the
path is the absolute one (`/home/user/.../work/garden.ini`) that the `read_file` output header prints
(`{"ok": true, "path": "/home/user/..."}`); the 6 calls that got through used `work/garden.ini`. `known_paths` held only
the relative form, and the absolute form is also a token of the untrusted read output. Fixed in harness 19: an absolute
path inside the root is compared as its root-relative form (CHANGELOG "Absolute paths"). The other two shapes
(anchor with text, content restating a line) did not occur. The 4 accepted calls in cloud-8b-cfg and the 4 here that
changed the file still failed verification; why is not yet looked at.

Harness 19 on the 8B (2026-11-05, branch `cloud-8b-cfg-3`, code `547f4b0`; `base` copied from `cloud-8b-cfg-2`, harness
18; archive SHA-256 `f96c8810...0340`): kept 0/14 again, all `plateau`, but with 0 gate refusals (26 before) and 19 of
22 `edit_lines` calls on an absolute path, all allowed. The cause is now the model's use of the tool. 14 of 22 calls
failed with "anchor ... does not match the file now" (5 with a bare line number and no hash, 9 with a wrong hash). Of
the 8 applied edits (diffed against the first read of each file): 3 made one of the two required edits and never the
second (score 0.25), 3 replaced the wrong line by one (a `[lights]` header or `on_hour` for `off_hour`), 2 pasted
multi-line content that duplicated sections or put junk over a header. Not looked at: whether the model re-read after
an anchor error, and what the grader checks beyond the file. Hashline editing costs the 8B all 14 instances, with
`kept-E1` at 14/14, after two gate fixes.

Decision (2026-11-05, the user): E1 is dropped for the 8B. In the product the 8B is the reviewer, which runs the full
profile, so nothing there changes. In measurements the 8B runs `kept-E1`, never `kept`; 3B runs stay on `kept`. The 3B
never called `edit_lines` in any run, so E1 has not been shown to help any model.

Plan, in order:
1. Nothing else needs compute until the user's GPU machines are ready (up to 5 days, offered 2026-11-05). The question,
   fixed before the run: does the 8B with the kept items minus E1 (`kept-E1`) beat its own `base`? Both arms on all 8
   families, dev seeds, n = 14 (112 instances, 224 runs), window 16384, `--budget-seconds 1800`; pooled McNemar exact
   on `kept-E1` vs `base`, per-family counts reported next to it, no other arm and no re-cut afterwards. The odd
   (held-out) seeds stay unused for a confirmation. It also decides the 8B-as-default question this machine cannot
   test. Many machines: each runs `bench/families_run.py ... --shard K/N --out <its own folder>` (same `N` everywhere;
   a shard holds every N-th instance, with both arms of an instance on one machine), then
   `bench/families_merge.py <folders> --out <pooled>` writes the pooled jsonl and summary and refuses an instance
   measured in two shards. Each shard's `cards.json` records its model-server version and quantization; the merge
   keeps them in `shard_cards`, so mismatched setups show. Each machine writes `plan.json` first (`--dry-run` stops
   there, loading no model); the merge refuses a missing or unfinished shard and shards run with other settings;
   steps in `bench/README.md` "One run over many machines". Unanswerable is `family_version` 2 for this run (the
   answer ends its own line, no full stop; CHANGELOG "Unanswerable full stop"), so its numbers do not compare with
   earlier unanswerable numbers; every other family's instances are unchanged.
2. Arithmetic on the 8B stays open: it never calls `run_command`; a script hold (F2), a calculator (G1) and a repeat
   note (H2) did not move the 3B, so a nudge for the 8B is a new candidate, not a family.
   H1, H2, F2 and G1 are switches on every kit again (2026-11-16, the user: the harness is not sized to the 3B), off
   until measured on a capable model; that needs a cloud runner and the D26 credentials.
3. The console's look is black glass (the user's requests 2026-11-17 and 2026-11-21; it replaces "the basilica" of
   2026-11-15): black and white only, minimalist gothic (Perpetua Titling capitals, Sitka serif; the one colour left
   is the integrity alarm), and the bare background is black (white in light). Every
   surface is a square, translucent pane over one background, a WebGL canvas under the page. Settings chooses a
   background image (PNG, JPEG or WebP, kept in the user data dir, `ui.background_image` in the config is the
   fallback; `ui.background_opacity` is still unused). Under the pointer a lens glides after it: it refracts,
   glitches and blurs the background, with a hairline rim and a ripple per click, more with each click; no colour;
   it never touches the controls. The frieze, the ASCII rose and the title animation are gone.
   Text holds WCAG AA over any image because each pane tints and filters what is behind it; where the browser cannot
   filter a backdrop the panes are solid. Open with the user: Roman numerals on plan steps, the BVCEPHALVS wordmark
   and the braille spinner stay until they say. Nothing is loaded from outside; all motion stops under reduced
   motion and in a hidden tab (`tests/test_console_glass.py`). Since 2026-11-22 the structure is "inbox and run"
   (the user's request; research doc on claude.ai, candidate A): a rail with Needs you, To review and every run by
   status; a run page with the conversation's other runs folded; one inspector for trace or files; pages in three
   rail menus; approval cards effect first, plan-expected or not (by tool), type-to-allow on irreversible steps, all
   blocked while the record does not verify (`tests/test_console_inbox.py`). Not done, the user to decide: grants for
   a run or an hour and gate rules from approvals (advised against: they weaken the one-shot approval), naming the
   untrusted argument on an approval (advised for; a schema change and a bump), server-side snooze. The layout
   underneath is still the one taken from the official Hermes Agent UI (NousResearch/hermes-agent, MIT; the user's
   choice 2026-11-07): restyled in our plain JS, no React, no build, no npm, their brand fonts and names not copied, the CSP
   unchanged. `tests/test_console_reskin_guards.py` holds every route, control, pane, view and slash command the
   console had, refuses a call to a route the server lacks, and holds WCAG AA. Done: the dashboard shell and palette
   (nav sidebar, Control Center panes as pages, Hermes Teal / blue light); the chat thread after their desktop app's
   chat (pinned request bubble, prose reply, quiet tool rows, step rail, floating composer); the pages in their page
   patterns, plus Sessions, Files and Models pages over existing routes only. The pages we lack follow one approved
   plan (2026-11-08) in four waves by risk: 1 Analytics, Docs, Sessions/Files/Schedules gaps; 2 System, MCP read-only;
   3 config editor with a sign step, write-only keys, Telegram pairing; 4 loopback webhooks. Plugins, the skills hub,
   MCP install, MoA, cloud providers, update/restart and anything that sends data out are not built.
   Restore is `bucephalus restore`, with the console stopped; it is not on the page.
   Wave 1 done: Analytics (measurement tasks carry `origin='bench'` and are left out), Docs (read only, source
   checkout), bulk archive, new folder and removing a file you added, and schedules that pause, resume, run now,
   edit as a new record and are sealed in the anchor. Wave 2 done: System, MCP read-only, the reviewer model. Wave 3 done: Keys, Telegram sender allow, Config editor (a closed set of settings; review, typed phrase, backup; takes effect at next start). HARNESS_VERSION 21. Wave 4 done: loopback webhooks, HARNESS_VERSION 22. The dashboard plan is complete; what it left out is D81 and D83.

The branches already in `main` were deleted on 2026-10-27 at the user's yes; the tags stay.

History rewritten 2026-10-28 before the first push, every branch and tag, to drop `.alpha_token` (an old
local console token) and a `.venv` committed once: every commit ID changed. Commit IDs in this file and CHANGELOG are
remapped; the frozen docs quote the old ones. The old repository and the old -> new map are in
`OneDrive\Desktop\Βουκεφάλας\backups` (`bucephalus-pre-rewrite-20261028.bundle`, `bucephalus-rewrite-map-20261028.txt`).
