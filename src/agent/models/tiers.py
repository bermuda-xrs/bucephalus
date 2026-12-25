from __future__ import annotations

import re
from dataclasses import dataclass

from .base import BackendError

TIERS = ("opus", "sonnet", "haiku", "fable")

# The Models API reports thinking types and effort levels, not whether `{type: "disabled"}` is accepted (D100).
# Ids that accept it, and the effort above which they stop accepting it. Unlisted ids get no disabled thinking.
DISABLE_THINKING_UP_TO = {
    "claude-opus-5": "high", "claude-sonnet-5": "max", "claude-haiku-5-5": "high",
    "claude-opus-4-8": "max", "claude-opus-4-7": "max", "claude-opus-4-6": "max", "claude-sonnet-4-6": "max",
}
_LEVELS = ("low", "medium", "high", "xhigh", "max")
# An exact id in the config is not looked up, so the older ids that take less are listed here.
_NO_ADAPTIVE = frozenset({"claude-opus-4-5", "claude-sonnet-4-5", "claude-haiku-4-5"})
_EFFORTS = {
    "claude-opus-4-6": ("low", "medium", "high", "max"), "claude-sonnet-4-6": ("low", "medium", "high", "max"),
    "claude-opus-4-5": ("low", "medium", "high"), "claude-sonnet-4-5": (), "claude-haiku-4-5": (),
}


@dataclass(frozen=True)
class Resolved:
    id: str
    caps: object | None = None


_RESOLVED: dict[str, Resolved] = {}


def forget() -> None:
    _RESOLVED.clear()


def bare(model: str) -> str:
    return re.sub(r"-\d{8}$", "", model.split("/")[-1].removesuffix("[1m]"))


def known(tier: str) -> str | None:
    return bare(_RESOLVED[tier].id) if tier in _RESOLVED else None


def tier_of(model: str) -> str | None:
    if model in TIERS:
        return model
    m = re.fullmatch(r"claude-([a-z]+)-\d.*", model)
    return m.group(1) if m and m.group(1) in TIERS else None


def resolve(client, tier: str) -> Resolved:
    if tier in _RESOLVED:
        return _RESOLVED[tier]
    try:
        listed = [m for m in client.models.list() if tier_of(m.id) == tier]
    except Exception as e:  # noqa: BLE001
        raise BackendError(f"cannot resolve model tier '{tier}' through the Models API: {e}. "
                           f"Sign in or set ANTHROPIC_API_KEY, or pin an exact id in config.") from e
    if not listed:
        raise BackendError(f"the Models API lists no model of tier '{tier}'; pin an exact id in config")
    newest = max(listed, key=lambda m: m.created_at)
    _RESOLVED[tier] = Resolved(newest.id, getattr(newest, "capabilities", None))
    return _RESOLVED[tier]


def _ok(node, *path) -> bool | None:
    for p in path:
        node = getattr(node, p, None)
        if node is None:
            return None
    return bool(getattr(node, "supported", node))


def thinking_param(r: Resolved, want: str, effort: str) -> dict | None:
    if want == "disabled":
        top = DISABLE_THINKING_UP_TO.get(r.id)
        return {"type": "disabled"} if top and _LEVELS.index(effort) <= _LEVELS.index(top) else None
    takes = _ok(r.caps, "thinking", "types", "adaptive")
    if takes is None:
        takes = bare(r.id) not in _NO_ADAPTIVE
    return {"type": "adaptive"} if takes else None


def accepts_effort(r: Resolved, effort: str) -> bool:
    known = _ok(r.caps, "effort", effort)
    return effort in _EFFORTS.get(bare(r.id), _LEVELS) if known is None else known


def effort_param(r: Resolved, effort: str) -> str | None:
    if _ok(r.caps, "effort") is False or (r.caps is None and _EFFORTS.get(bare(r.id)) == ()):
        return None
    if not accepts_effort(r, effort):
        raise BackendError(f"{r.id} does not accept effort '{effort}'; set another effort on this backend")
    return effort
