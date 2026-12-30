# GitHub App for unattended work

Unattended GitHub work (polling, webhook handling, pushes and merges for tasks GitHub started) uses a short-lived
installation token from your own GitHub App. Each token is scoped to one repository, minted per task, and lives about
an hour. Attended work (`bucephalus pr`, the console's "open PR") keeps your `gh` login.

Until the App is set up, unattended work also uses your `gh` login.

## Before you start

1. Install the GitHub CLI, `gh`, from https://cli.github.com and sign in with `gh auth login`. Bucephalus makes every
   GitHub call through it, also when the App is set up.
2. Turn on git mode: put `git_mode: true` at the top level of your `config.yaml` and start Bucephalus again. It is off by
   default. With it each task works in its own folder and commits to its own branch, `bucephalus/<task id>`, and your
   checkout is left alone. Without it there is nothing to push, so `bucephalus github poll` and `bucephalus github run`
   refuse to start, and events that arrive by webhook are kept until it is on.
3. Each GitHub task may use $0.50 and 600 seconds. To change that, set `channel_task_budget_usd` and
   `channel_task_budget_seconds` under `limits` in `config.yaml`. The text of an issue cannot raise them.
4. A task starts from `github.bot` (the account whose assignment or @mention starts a task) or from the
   label in `github.label` (default `bucephalus`).
5. `bucephalus github poll` prints nothing while all is well and stops with Ctrl+C.

## 1. Create the App

1. Open https://github.com/settings/apps/new (for an organization: the organization's Settings, Developer settings,
   GitHub Apps, New GitHub App).
2. **GitHub App name:** anything unique, for example `bucephalus-<your login>`.
3. **Homepage URL:** any URL you own, for example your GitHub profile.
4. **Webhook:** clear **Active**. Bucephalus already takes signed repository webhooks (`bucephalus github hook`) or
   polls; the App needs none.
5. **Repository permissions:**
   - Contents: **Read and write**
   - Pull requests: **Read and write**
   - Issues: **Read and write**
   - Checks: **Read-only**
   - Commit statuses: **Read-only**
   - Metadata: **Read-only** (GitHub sets this)
   - Workflows: **No access**. Leave it unset. Bucephalus never edits `.github/`.
   - Leave every other permission at **No access**.
6. **Organization and account permissions:** none.
7. **Where can this GitHub App be installed?** **Only on this account**.
8. Click **Create GitHub App**.
9. On the App's page, note the **App ID** (a number near the top).
10. Under **Private keys**, click **Generate a private key**. Your browser downloads a `.pem` file.

## 2. Install it on selected repos only

1. On the App's page, click **Install App**, then **Install** next to your account.
2. Choose **Only select repositories** and pick the repos Bucephalus works on (the ones you added with
   `bucephalus github allow owner/repo`).
3. Click **Install**.
4. The browser lands on a URL ending in `/settings/installations/<number>`. That number is the **installation id**.

## 3. Store the key and the ids

1. Store the private key in the keystore (it goes in as one line under the name `BUCEPHALUS_GITHUB_APP_KEY`, through
   `keystore.put`):

   ```powershell
   bucephalus github app-key C:\path\to\your-app.private-key.pem
   ```

2. Delete the `.pem` file. The keystore copy is the only one Bucephalus needs.
3. Add the ids to your `config.yaml`, under `github`:

   ```yaml
   github:
     app_id: 123456
     installation_id: 7890123
   ```

4. Check it:

   ```powershell
   bucephalus github list
   ```

   The last line is the unattended credential. Once `app_id`, `installation_id` and the key are set it
   reads `unattended credential: GitHub App 123456`.

## What happens

- For each task (and for each polled repo) Bucephalus signs a 9-minute JWT with the App key and asks
  `POST /app/installations/<installation id>/access_tokens` for a token limited to that one repository. A reply
  that covers any other repository is refused.
- Tokens are cached in memory only, per task and repo, and minted again 5 minutes before they expire.
- The token goes only to the `gh` and `git` processes Bucephalus runs for that GitHub call (`GH_TOKEN` for `gh`, a
  credential helper bound to `https://github.com` that reads an environment variable for `git push`). It never enters the sandbox, model processes,
  events, or logs. The App key is removed from every child environment like any keystore key.
- If something is missing (the key, `app_id` or `installation_id`) or GitHub refuses the token, Bucephalus says
  which part and points here. `bucephalus github poll` stops with that message; an approved push is kept and tried again.
- When a GitHub task ends without a push (no budget or steps left, stuck, failed, or no file changed), you get one
  notification that says why: `bucephalus notifications`, the console, and Telegram if it is on.

To stop using the App, remove `app_id` and `installation_id` from `config.yaml`, run `bucephalus github app-forget`,
then uninstall the App on GitHub.
