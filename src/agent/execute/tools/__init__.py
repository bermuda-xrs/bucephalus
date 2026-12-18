from __future__ import annotations

from . import files, lookup, outward, run, web
from .spec import ToolRegistry


SMALL_TOOLS = ("read_file", "write_file", "search", "run_command", "update_plan", "expand")
SMALL_ONLY = ("search", "run_command", "update_plan")
PATCH_ONLY = ("apply_patch",)


def apply_profile(registry: ToolRegistry, profile: str) -> ToolRegistry:
    if profile == "small":
        drop = set(registry.names()) - set(SMALL_TOOLS)
    elif profile == "patch":
        drop = {*SMALL_ONLY, "edit_file"}
    else:
        drop = {*SMALL_ONLY, *PATCH_ONLY}
    return registry.without(*drop)


def default_registry() -> ToolRegistry:
    r = ToolRegistry()
    for spec in (*files.SPECS, *lookup.SPECS, *run.SPECS, *web.SPECS, *outward.SPECS):
        r.register(spec)
    return r
