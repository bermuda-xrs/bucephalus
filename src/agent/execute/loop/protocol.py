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


_OPEN_RX = re.compile(r"<action\s+tool=\"([\w.]+)\"\s*>|<(code|final)>|\{\s*\"(?:kind|thought|carry|tool|args|code|answer)\"\s*:")
_CLOSE_RX = re.compile(r"\s*</action>")
_SPACE_RX = re.compile(r"\s*")
_LINE_END_RX = re.compile(r"[ \t]*\r?\n")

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
    except (json.JSONDecodeError, RecursionError):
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
        if not isinstance(tool, str):
            return ParsedAction("none", raw=s, error="'tool' must be the name of one tool, as text")
        if not isinstance(args, dict):
            return ParsedAction("none", raw=s, error="'args' must be an object")
        return ParsedAction("action", tool=tool, args=args, raw=s, **extra)
    return None


def _json_end(text: str, at: int) -> int:
    try:
        return json.JSONDecoder().raw_decode(text, at)[1]
    except (ValueError, RecursionError):
        return -1


def _outer_blocks(text: str):
    # a tag inside another block is that block's text: a file about this format must not end the task
    last = {tag: text.rfind(tag) for tag in ("</action>", "</code>", "</final>")}
    at = 0
    while m := _OPEN_RX.search(text, at):
        tool, tag, at = m.group(1), m.group(2), m.end()
        if tag == "final":
            if last["</final>"] < at:
                continue
            yield "final", "", text[at:text.find("</final>", at)]
            return
        if tag == "code":
            if last["</code>"] >= at:
                yield "code", "", text[at:text.find("</code>", at)]
                at = last["</code>"] + len("</code>")
            elif _LINE_END_RX.match(text, at):
                return
        elif tool:
            start = _SPACE_RX.match(text, at).end()
            end = _json_end(text, start) if text[start:start + 1] == "{" else -1
            if end >= 0:
                close = _CLOSE_RX.match(text, end)
                if close:
                    yield "action", tool, text[start:end]
                at = close.end() if close else end
            elif last["</action>"] >= at:
                yield "action", tool, text[at:text.find("</action>", at)]
                at = last["</action>"] + len("</action>")
            elif text[start:start + 1] == "{":
                return
        else:
            at = _json_end(text, m.start())
            if at < 0:
                return


def _parsed_block(kind: str, tool: str, body: str) -> ParsedAction:
    if kind == "code":
        return ParsedAction("code", args={"code": body}, raw=body)
    body = body.strip()
    if kind == "final":
        try:
            return ParsedAction("final", payload=json.loads(body), raw=body)
        except (json.JSONDecodeError, RecursionError):
            return ParsedAction("final", payload={"answer": body}, raw=body)
    try:
        args = json.loads(body) if body else {}
    except (json.JSONDecodeError, RecursionError) as e:
        return ParsedAction("none", raw=body, error=f"action body was not valid JSON: {e}")
    if not isinstance(args, dict):
        return ParsedAction("none", raw=body, error="action body must be a JSON object")
    return ParsedAction("action", tool=tool, args=args, raw=body)


def parse_action(text: str) -> ParsedAction:
    parsed = _parse_json_action(text)
    if parsed is not None:
        return parsed

    found: dict[str, ParsedAction] = {}
    for kind, tool, body in _outer_blocks(text):
        if kind not in found:
            found[kind] = _parsed_block(kind, tool, body)
        if kind == "final":
            break
    for kind in ("final", "action", "code"):
        if kind in found:
            return found[kind]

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


_FENCE_LINE = re.compile(r"[ \t]*(`{3,})[ \t]*([^`\n]*)$")
_FENCE_OPEN = re.compile(r"(?:^[ \t]*(`{3,})[^`\n]*|(`{3,})[\w+#.-]*[ \t]*)\n", re.M)
PROSE = (".md", ".markdown", ".mdx", ".rst", ".txt")


def _fenced(text: str, path: str = "") -> str:
    m = _FENCE_OPEN.search(text)
    if not m:
        return text.strip().strip("`") if text.strip().startswith("```") else text
    ticks = len(m.group(1) or m.group(2))
    lines, open_, bare = text[m.end():].splitlines(keepends=True), [ticks], []
    for i, line in enumerate(lines):
        f = _FENCE_LINE.match(line.rstrip())
        if not f:
            continue
        if f.group(2):
            open_.append(len(f.group(1)))
        elif len(f.group(1)) >= open_[-1]:
            bare.append(i)
            open_.pop()
            if not open_:
                break
    end = bare[-1] if bare and not open_ else None
    tail = next((i for i in range(len(lines) - 1, -1, -1) if lines[i].strip()), -1)
    f = _FENCE_LINE.match(lines[tail].rstrip()) if tail >= 0 else None
    if f and not f.group(2) and len(f.group(1)) >= ticks and (end is None or path.lower().endswith(PROSE)):
        end = tail  # a document may hold bare fences of its own, and nothing but the body was asked for
    if end is not None:
        return "".join(lines[:end])
    if not bare:
        for i, line in enumerate(lines):
            if line.rstrip().endswith("```"):
                return "".join(lines[:i]) + line.rstrip()[:-3]
    return "".join(lines)


def _was_cut(resp) -> bool:
    return any(resp.raw.get(k) in ("length", "max_tokens", "max_output_tokens", "model_context_window_exceeded")
               for k in ("stop_reason", "finish_reason", "done_reason"))


BODY_CUT = ("The reply that held {what} reached the output limit before it was complete. Nothing was written or run. "
            "Send it again in smaller parts: a short first part now, then add the rest with further calls.")


def _fetch_body(ctx, task, backend, prefix: str, tail: str, parsed, step: int):
    tool = "run_code" if parsed.kind == "code" else parsed.tool
    arg = "code" if parsed.kind == "code" else LONG_ARGS[tool]
    shown = ", ".join(f"{k}={v!r}" for k, v in parsed.args.items())
    what = "the Python program to run" if parsed.kind == "code" else f"the complete {arg} for {tool}({shown})"
    resp = ctx.call_model(task, backend, "action_body", prefix=prefix,
                          tail=tail + chr(10) + chr(10) + say(ctx, BODY_NOTE.format(what=what)), tools=None,
                          max_tokens=backend.default_max_tokens(), temperature=0.0, schema=None)
    if _was_cut(resp):
        ctx.log.append(task.id, "action.body_fetched", {"step": step, "tool": tool, "chars": len(resp.text), "cut": True})
        return ParsedAction("none", raw=parsed.raw, error=say(ctx, BODY_CUT.format(what=what)),
                            thought=parsed.thought, carry=parsed.carry)
    body = _fenced(resp.text, str(parsed.args.get("path", "")))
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
