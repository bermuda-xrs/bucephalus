from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Callable

from ...kernel.types import Taint


@dataclass
class ToolSpec:
    name: str
    fn: Callable[..., dict]
    schema: dict
    side_effecting: bool
    max_arg_taint: Taint
    output_taint: Taint
    required_capability: str | None = None
    description: str = ""
    path_args: tuple = ()
    path_values: bool | str = False
    always_ask: str = ""

    def manual_line(self) -> str:
        args = ", ".join(sorted(self.schema.get("properties", {})))
        effect = "writes" if self.side_effecting else "reads"
        return f"  {self.name}({args}) — {self.description} [{effect}]"


def reader(name: str, fn: Callable[..., dict], schema: dict, description: str) -> ToolSpec:
    return ToolSpec(name, fn, schema, side_effecting=False, max_arg_taint=Taint.UNTRUSTED,
                    output_taint=Taint.UNTRUSTED, description=description)


class ToolRegistry:
    def __init__(self) -> None:
        self._tools: dict[str, ToolSpec] = {}

    def register(self, spec: ToolSpec) -> None:
        self._tools[spec.name] = spec

    def get(self, name: str) -> ToolSpec | None:
        return self._tools.get(name)

    def __contains__(self, name: str) -> bool:
        return name in self._tools

    def names(self) -> list[str]:
        return sorted(self._tools)

    def schemas(self) -> list[dict]:
        return [
            {
                "name": t.name,
                "description": t.description,
                "input_schema": t.schema,
            }
            for t in sorted(self._tools.values(), key=lambda t: t.name)
        ]

    def without(self, *names: str) -> ToolRegistry:
        out = ToolRegistry()
        for name in self.names():
            if name not in names:
                out.register(self._tools[name])
        return out

    def native(self, names: dict | None = None) -> list[dict]:
        names = names or {}
        return [{"type": "function", "function": {"name": names.get(t.name, t.name), "description": t.description,
                                                  "parameters": t.schema}}
                for t in sorted(self._tools.values(), key=lambda t: t.name)]

    def manual(self) -> str:
        lines = [
            t.manual_line() for t in sorted(self._tools.values(), key=lambda t: t.name)
        ]
        libs = _library_manual() if "run_code" in self._tools else ""
        if libs:
            lines.append("")
            lines.append("Inside run_code you may also import:")
            lines.append(libs)
            lines.append(
                "  Use them for exact arithmetic or unit conversion "
                "rather than computing it in your head.")
        return "\n".join(lines)


FAMILIAR = {"run_command": "bash", "read_file": "read", "write_file": "write", "search": "grep", "list_dir": "ls",
            "edit_file": "edit", "apply_patch": "patch", "update_plan": "plan"}


def aliases(ctx) -> dict[str, str]:
    b = ctx.backends.get("cloud") if hasattr(ctx, "backends") else None
    if b is None or getattr(b.cfg, "tool_names", "internal") != "familiar":
        return {}
    return {k: v for k, v in FAMILIAR.items() if k in ctx.tools}


def say(ctx, text: str) -> str:
    for name, alias in sorted(aliases(ctx).items(), key=lambda kv: -len(kv[0])):
        text = re.sub(rf"\b{name}\b", alias, text)
    return text


def _library_manual() -> str:
    try:
        from ..libraries import REGISTRY
        return REGISTRY.manual()
    except Exception:  # noqa: BLE001
        return ""


def _s(**props) -> dict:
    return {"type": "object", "properties": props, "required": list(props)}


_STR = {"type": "string"}
