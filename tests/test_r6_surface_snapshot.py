from __future__ import annotations

import argparse
import json
from pathlib import Path

SNAPSHOT = Path(__file__).parent / "fixtures" / "r6_surface.json"


def _parser_tree(p: argparse.ArgumentParser) -> dict:
    out = {"description": p.description, "defaults": {k: getattr(v, "__name__", v) for k, v in sorted(p._defaults.items())},  # noqa: SLF001
           "actions": [], "commands": {}}
    for a in p._actions:  # noqa: SLF001
        if isinstance(a, argparse._SubParsersAction):  # noqa: SLF001
            helps = {c.dest: c.help for c in a._choices_actions}  # noqa: SLF001
            out["commands"] = {name: {"help": helps.get(name), **_parser_tree(sp)} for name, sp in a.choices.items()}
            out["actions"].append({"subparsers": a.dest, "required": a.required})
            continue
        out["actions"].append({"flags": a.option_strings, "dest": a.dest, "nargs": a.nargs, "const": a.const,
                               "default": a.default if not callable(a.default) else repr(a.default),
                               "type": getattr(a.type, "__name__", a.type), "choices": list(a.choices) if a.choices else None,
                               "required": a.required, "help": a.help, "metavar": a.metavar, "kind": type(a).__name__})
    return out


def _routes(app) -> list:
    return sorted([sorted(r.methods or []), r.path, getattr(r, "status_code", None), r.name,
                   getattr(r, "include_in_schema", None)] for r in app.routes)


def surface(ctx) -> dict:
    from agent.cli import build_parser
    from agent.control.server import create_app

    tree = _parser_tree(build_parser())
    tree["actions"] = [a for a in tree["actions"] if a.get("dest") != "config"]
    return json.loads(json.dumps({"cli": tree, "routes": _routes(create_app(ctx))}, default=str))


def test_the_cli_tree_and_the_route_table_are_the_ones_snapshotted(ctx):
    got = surface(ctx)
    want = json.loads(SNAPSHOT.read_text(encoding="utf-8"))
    assert got["routes"] == want["routes"]
    for name, cmd in want["cli"]["commands"].items():
        assert got["cli"]["commands"][name] == cmd, name
    assert got == want
