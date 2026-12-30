from __future__ import annotations

import json
from pathlib import Path

from rich.text import Text

from .. import keystore
from ..gitmode import GitModeError
from ..kernel.tasks import load_task
from . import app, checks, intake
from .client import Gh
from .pr import pr_open
from .runner import Poller, run_pending


def cmd_pr(ctx, args, console) -> int:
    try:
        out = pr_open(ctx, load_task(ctx.conn, args.task_id), Gh(cwd=ctx.config.root), remote=args.remote)
    except GitModeError as e:
        console.print(f"refused: {e}", style="red")
        return 1
    console.print(f"draft PR: {out['url']}")
    console.print(Text("\n".join(f"{k}: {v}" for k, v in out["who"].items())))
    return 0


def cmd_github(ctx, args, console) -> int:
    if args.action in ("allow", "deny"):
        lst = args.list or ("repo" if "/" in args.name else "trigger")
        try:
            if args.action == "deny":
                console.print(Text(f"{args.name} removed from {lst}" if intake.deny(ctx.conn, args.name, lst)
                                   else f"{args.name} was not on {lst}"))
                return 0
            if lst == "repo":
                name, owner = intake.allow_repo(ctx.conn, args.name, ctx.config.github.me)
            else:
                name, owner = intake.allow(ctx.conn, args.name, lst), None
        except ValueError as e:
            console.print(Text(f"refused: {e}"))
            return 1
        if owner:
            console.print(Text(f"{owner} is now on the trigger and merge lists"))
        console.print(Text(f"{name} added to {lst}"))
        return 0
    if args.action == "list":
        for lst in intake.LISTS:
            console.print(Text(f"{lst}: {', '.join(intake.listed(ctx.conn, lst)) or 'nobody'}"))
        console.print(Text(f"mode: {ctx.config.github.mode}; merge: {ctx.config.github.merge}; strangers notified: {ctx.config.github.notify.strangers}"))
        console.print(Text(f"git_mode: {'on' if ctx.config.git_mode else f'off. {intake.NEEDS_GIT_MODE}'}"))
        policy = ctx.config.github.policy
        console.print(Text(f"unattended credential: {'GitHub App ' + str(policy.app_id) if app.wanted(policy) else 'gh login (no App set up)'}"))
        return 0
    if args.action == "hook":
        from ..control import webhooks

        try:
            out = webhooks.create(ctx, args.name, "GitHub events", "work", kind="github")
        except webhooks.Refused as e:
            console.print(Text(f"refused: {e}"))
            return 1
        console.print(Text(f"payload URL: https://<your tunnel>/hooks/{out['name']}\n"
                           "content type must be application/json (GitHub's other choice is not read)\n"
                           f"secret: {out['secret']}\n"
                           f"events to tick: {', '.join(intake.HOOK_EVENTS)}\n"
                           "The secret is shown once and kept in the keystore."))
        return 0
    if args.action == "app-forget":
        keystore.remove(app.KEY)
        app.forget()
        console.print(Text(f"{app.KEY} removed from the keystore"))
        return 0
    if args.action == "app-key":
        try:
            app.store_key(Path(args.name).read_text(encoding="utf-8"))
        except (OSError, app.AppSetupError, ValueError) as e:
            console.print(Text(f"refused: {e}"))
            return 1
        console.print(Text(f"the App private key is in the keystore as {app.KEY}; delete {args.name} now"))
        return 0
    if not ctx.config.git_mode:
        console.print(Text(f"refused: {intake.NEEDS_GIT_MODE}"))
        return 2
    try:
        if args.action == "run":
            gh = Gh(cwd=ctx.config.root)
            for r in (*run_pending(ctx, gh, hurry=True), *checks.look(ctx, gh)):
                console.print(Text(json.dumps(r, default=str)))
            return 0
        if not intake.listed(ctx.conn, "repo"):
            console.print("no repo is allowlisted: bucephalus github allow owner/repo")
            return 2
        if app.wanted(ctx.config.github.policy):
            app.ready(ctx.config.github.policy)
        Poller(ctx, Gh(cwd=ctx.config.root), say=lambda t: console.print(Text(t))).run()
    except app.AppSetupError as e:
        console.print(Text(str(e)))
        return 2
    return 0


def register(sub) -> None:
    pr = sub.add_parser("pr", help="push a finished task's bucephalus/ branch and open a draft PR (needs gh)")
    pr.add_argument("task_id")
    pr.add_argument("--remote", default="origin")
    pr.set_defaults(fn=cmd_pr)

    gh = sub.add_parser("github", help="GitHub as a task source: allowlists, a signed webhook, polling, running tasks")
    gh.add_argument("action", choices=["allow", "deny", "list", "hook", "poll", "run", "app-key", "app-forget"])
    gh.add_argument("name", nargs="?", default="", help="owner/repo, a login, a hook name, or the App's .pem file")
    gh.add_argument("--list", choices=list(intake.LISTS), default=None)
    gh.set_defaults(fn=cmd_github)
