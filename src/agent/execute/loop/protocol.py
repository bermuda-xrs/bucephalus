from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any

from ..evidence import schema_route
from ..schema import LONG_ARGS, build_action_schema
from ..tools.spec import aliases, say


@dataclass
class ParsedAction:
    kind: str
    tool: str = ""
    args: dict = field(default_factory=dict)
    payload: Any = None
    raw: str = ""
    error: str = ""
    thought: str = ""
    carry: str = ""


_ACTION_RX = re.compile(r"<action\s+tool=\"([\w.]+)\"\s*>(.*?)</action>", re.S)
_CODE_RX = re.compile(r"<code>(.*?)</code>", re.S)
_FINAL_RX = re.compile(r"<final>(.*?)</final>", re.S)

ACTION_SCHEMA = {
    "type": "object",
    "properties": {
        "kind": {"type": "string", "enum": ["action", "code", "final"]},
        "tool": {"type": "string"},
        "args": {"type": "object"},
        "code": {"type": "string"},
        "answer": {},
    },
    "required": ["kind"],
}

ACTION_TAG_HINT = """\

Reply with exactly ONE block, nothing else:

  <action tool="read_file">{"path": "work/x.py"}</action>
  <code>
  # plain Python. No JSON, no quotes around it, no closing brace.
  import json
  </code>
  <final>{"answer": "..."}</final>

Inside <code> write ordinary Python exactly as you would in a file."""


ACTION_SCHEMA_HINT = """\

Answer with a single JSON object, not the tag syntax:
  {"kind": "action", "tool": "read_file", "args": {"path": "work/x.py"}}
  {"kind": "code",   "code": "..."}
  {"kind": "final",  "answer": {...}}"""

ACTION_SCHEMA_HINT_NO_CODE = """\

Answer with a single JSON object, not the tag syntax:
  {"kind": "action", "tool": "read_file", "args": {"path": "work/x.py"}}
  {"kind": "final",  "answer": {...}}"""


def _parse_json_action(text: str) -> ParsedAction | None:
    s = text.strip()
    if not s.startswith("{"):
        return None
    try:
        obj = json.loads(s)
    except json.JSONDecodeError:
        return None
    if not isinstance(obj, dict) or "kind" not in obj:
        return None

    kind = obj.get("kind")
    extra = {k: str(obj.get(k) or "") for k in ("thought", "carry")}
    if kind == "final":
        return ParsedAction("final", payload=obj.get("answer", obj), raw=s, **extra)
    if kind == "code":
        return ParsedAction("code", args={"code": obj["code"]} if "code" in obj else {}, raw=s, **extra)
    if kind == "action":
        tool = obj.get("tool", "")
        args = obj.get("args") or {}
        if not tool:
            return ParsedAction("none", raw=s, error="action object has no 'tool'")
        if not isinstance(args, dict):
            return ParsedAction("none", raw=s, error="'args' must be an object")
        return ParsedAction("action", tool=tool, args=args, raw=s, **extra)
    return None


def parse_action(text: str) -> ParsedAction:
    parsed = _parse_json_action(text)
    if parsed is not None:
        return parsed

    m = _FINAL_RX.search(text)
    if m:
        body = m.group(1).strip()
        try:
            return ParsedAction("final", payload=json.loads(body), raw=body)
        except json.JSONDecodeError:
            return ParsedAction("final", payload={"answer": body}, raw=body)

    m = _ACTION_RX.search(text)
    if m:
        tool, body = m.group(1), m.group(2).strip()
        try:
            args = json.loads(body) if body else {}
        except json.JSONDecodeError as e:
            return ParsedAction(
                "none", raw=body, error=f"action body was not valid JSON: {e}"
            )
        if not isinstance(args, dict):
            return ParsedAction("none", raw=body, error="action body must be a JSON object")
        return ParsedAction("action", tool=tool, args=args, raw=body)

    m = _CODE_RX.search(text)
    if m:
        return ParsedAction("code", args={"code": m.group(1)}, raw=m.group(1))

    return ParsedAction(
        "none",
        raw=text,
        error=(
            "no <action>, <code>, or <final> block found, and the reply was not "
            "a JSON action object. Emit exactly ONE of:\n"
            '  <action tool="read_file">{"path": "work/x.py"}</action>\n'
            "  <code>...</code>\n"
            '  <final>{"answer": "..."}</final>\n'
            'or a single JSON object such as {"kind": "action", "tool": '
            '"read_file", "args": {"path": "work/x.py"}}.\n'
            "The tool name goes in the tag attribute, and the body is JSON."
        ),
    )


THOUGHT_MAX = 300
CARRY_MAX = 400


BODY_NOTE = ("Now write {what}. Reply with it as one fenced block (``` on its own line before and after), and "
             "nothing else.")
NATIVE_HINT = ("Call one of the tools. When you have the answer, reply with the answer itself as JSON, without "
               "calling a tool.")


def _tool_list(ctx, backend):
    if not backend.cfg.needs_action_envelope:
        return ctx.tools.schemas()
    if backend.cfg.tool_call_mode == "native":
        return ctx.tools.native(aliases(ctx))
    return ctx.tools.schemas() if backend.cfg.send_tool_list else None


def _canonical(ctx, backend, parsed, text: str):
    if backend.cfg.needs_action_envelope and backend.cfg.tool_call_mode == "native" and parsed.kind == "none":
        try:
            payload = json.loads(text)
        except ValueError:
            payload = {"answer": text.strip()}
        return ParsedAction("final", payload=payload, raw=text)
    back = {v: k for k, v in aliases(ctx).items()}
    if parsed.kind == "action" and parsed.tool in back:
        parsed.tool = back[parsed.tool]
    return parsed


def _needs_body(ctx, backend, parsed) -> bool:
    if not (backend.cfg.code_out_of_json and schema_route(ctx, backend)):
        return False
    if parsed.kind == "code":
        return "code" not in parsed.args
    return parsed.kind == "action" and parsed.tool in LONG_ARGS and LONG_ARGS[parsed.tool] not in parsed.args


def _fenced(text: str) -> str:
    m = re.search(r"```[^\n]*\n(.*?)```", text, re.S)
    if m:
        return m.group(1)
    if "```" in text:
        return text.split("```", 1)[1].split(chr(10), 1)[-1]
    return text


def _fetch_body(ctx, task, backend, prefix: str, tail: str, parsed, step: int):
    tool = "run_code" if parsed.kind == "code" else parsed.tool
    arg = "code" if parsed.kind == "code" else LONG_ARGS[tool]
    shown = ", ".join(f"{k}={v!r}" for k, v in parsed.args.items())
    what = "the Python program to run" if parsed.kind == "code" else f"the complete {arg} for {tool}({shown})"
    resp = ctx.call_model(task, backend, "action_body", prefix=prefix,
                          tail=tail + chr(10) + chr(10) + say(ctx, BODY_NOTE.format(what=what)), tools=None,
                          max_tokens=backend.default_max_tokens(), temperature=0.0, schema=None)
    body = _fenced(resp.text)
    ctx.log.append(task.id, "action.body_fetched", {"step": step, "tool": tool, "chars": len(body)})
    return ParsedAction(parsed.kind, tool=parsed.tool, args={**parsed.args, arg: body}, raw=parsed.raw,
                        thought=parsed.thought, carry=parsed.carry)


def _envelope(ctx, backend, tail: str, withheld: str | None = None, observed: bool = True) -> tuple[str, dict | None]:
    if not backend.cfg.needs_action_envelope:
        return tail, None
    if backend.cfg.tool_call_mode == "native":
        return tail + "\n" + NATIVE_HINT, None
    if backend.cfg.action_protocol == "tags":
        return tail + "\n" + say(ctx, ACTION_TAG_HINT), None
    if not schema_route(ctx, backend):
        return tail + "\n" + ACTION_SCHEMA_HINT, ACTION_SCHEMA
    hint = ACTION_SCHEMA_HINT if ctx.code_as_action else ACTION_SCHEMA_HINT_NO_CODE
    if withheld:
        hint += chr(10) + withheld
    schema = build_action_schema(
        ctx.tools, ctx.code_as_action, withheld is None,
        thought=THOUGHT_MAX if backend.cfg.requires_thought else 0,
        carry=CARRY_MAX if backend.cfg.requires_carry and observed else 0,
        text_out=backend.cfg.code_out_of_json, names=aliases(ctx))
    return tail + "\n" + say(ctx, hint), schema
