from __future__ import annotations

import sys
import tomllib
from pathlib import Path

from rich.console import Console
from rich.segment import Segment

from ..shown import clean

DEFAULT_COLORS = {
    "accent": "#7DB4C8",
    "success": "#88C070",
    "warning": "#D9A441",
    "danger": "#FF4B4B",
    "muted": "#7A7A7A",
    "background": "#0E1116",
}

BRAILLE = ["⠋", "⠙", "⠹", "⠸", "⠼", "⠴", "⠦", "⠧", "⠇", "⠏"]
ASCII_SPINNER = ["-", "\\", "|", "/"]

PLAIN_BANNER = "Bucephalus"


class PlainConsole(Console):
    def __init__(self, **kw):
        super().__init__(markup=False, emoji=False, **kw)

    def render(self, renderable, options=None):
        for s in super().render(renderable, options):
            yield s if s.control else Segment(clean(s.text), s.style)


def supports_glyphs(stream=None) -> bool:
    enc = getattr(stream or sys.stdout, "encoding", None) or ""
    if not enc:
        return False
    try:
        "⠋▄α".encode(enc)
    except (UnicodeEncodeError, LookupError):
        return False
    return True


def load(theme_path: str | Path, root: str | Path = ".") -> dict:
    colors = dict(DEFAULT_COLORS)
    banner_rel = "./assets/banner.ans"
    p = Path(theme_path)
    if not p.is_absolute():
        p = Path(root) / p
    try:
        data = tomllib.loads(p.read_text(encoding="utf-8"))
        colors.update(data.get("colors", {}))
        banner_rel = data.get("banner", banner_rel)
    except Exception:  # noqa: BLE001
        pass
    return {"colors": colors, "banner_path": banner_rel,
            "spinner": BRAILLE if supports_glyphs() else ASCII_SPINNER}


def banner_text(theme: dict, root: str | Path = ".", glyphs: bool | None = None) -> str:
    if glyphs is None:
        glyphs = supports_glyphs()
    if not glyphs:
        return PLAIN_BANNER
    p = Path(theme.get("banner_path", ""))
    if not p.is_absolute():
        p = Path(root) / p
    try:
        return p.read_text(encoding="utf-8", errors="replace").rstrip("\n")
    except OSError:
        return PLAIN_BANNER


DEFAULT_THEME = {
    "accent": "#7DB4C8",
    "success": "#88C070",
    "warning": "#D9A441",
    "danger": "#FF4B4B",
    "muted": "#7A7A7A",
}
PACKAGE = Path(__file__).parents[1]


def find_asset(configured: str, ctx) -> Path | None:
    p = Path(ctx.config.resolve(configured))
    if p.exists():
        return p
    packaged = PACKAGE / Path(configured).name
    for sub in ("themes", "assets"):
        cand = PACKAGE / sub / Path(configured).name
        if cand.exists():
            return cand
    return packaged if packaged.exists() else None


def load_theme(ctx) -> dict:
    p = find_asset(ctx.config.ui.theme, ctx)
    if p is None or not p.exists():
        return DEFAULT_THEME
    try:
        data = tomllib.loads(p.read_text(encoding="utf-8"))
        return {**DEFAULT_THEME, **data.get("colors", {})}
    except Exception:  # noqa: BLE001
        return DEFAULT_THEME


def banner(ctx, console) -> None:
    p = find_asset(ctx.config.ui.banner_art, ctx)
    if p is not None and p.exists():
        console.print(p.read_text(encoding="utf-8", errors="replace"))
    else:
        console.print("Bucephalus", style="bold")
