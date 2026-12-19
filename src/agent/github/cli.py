from __future__ import annotations

import json

from rich.text import Text

from ..gitmode import GitModeError
from ..kernel.tasks import load_task
from . import intake
from .client import Gh
from .pr import pr_open
from .runner import Poller, run_pending


def cmd_pr(ctx, args, console) -> int:
    try:
        out = pr_open(ctx, load_task(ctx.conn, args.task_id), Gh(cwd=ctx.config.root), remote=args.remote)
    except GitModeError as e:
        console.print(f"[red]refused: {e}[/red]")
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
        return 0
    if args.action == "hook":
        from ..control import webhooks

        try:
            out = webhooks.create(ctx, args.name, "GitHub events", "work", kind="github")
        except webhooks.Refused as e:
            console.print(Text(f"refused: {e}"))
            return 1
        console.print(Text(f"payload URL: https://<your tunnel>/hooks/{out['name']}  (content type application/json)\n"
                           f"secret: {out['secret']}\nThe secret is shown once and kept in the keystore."))
        return 0
    if args.action == "run":
        for r in run_pending(ctx, Gh(cwd=ctx.config.root)):
            console.print(Text(json.dumps(r, default=str)))
        return 0
    if not intake.listed(ctx.conn, "repo"):
        console.print("no repo is allowlisted: bucephalus github allow owner/repo")
        return 2
    Poller(ctx, Gh(cwd=ctx.config.root)).run()
    return 0


def register(sub) -> None:
    pr = sub.add_parser("pr", help="push a finished task's bucephalus/ branch and open a draft PR (needs gh)")
    pr.add_argument("task_id")
    pr.add_argument("--remote", default="origin")
    pr.set_defaults(fn=cmd_pr)

    gh = sub.add_parser("github", help="GitHub as a task source: allowlists, a signed webhook, polling, running tasks")
    gh.add_argument("action", choices=["allow", "deny", "list", "hook", "poll", "run"])
    gh.add_argument("name", nargs="?", default="", help="owner/repo, a login, or a hook name")
    gh.add_argument("--list", choices=list(intake.LISTS), default=None)
    gh.set_defaults(fn=cmd_github)
