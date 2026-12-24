from __future__ import annotations

import json
import re

# control characters except tab and line feed, and the marks that reorder or hide text; the joiners stay, scripts need them
_CONTROL = re.compile("[\x00-\x08\x0b-\x1f\x7f-\x9f\u200b\u200e\u200f\u2028-\u202e\u2066-\u2069\ufeff]")


def clean(text) -> str:
    return _CONTROL.sub("", str(text))


def visible(text) -> str:
    return _CONTROL.sub(lambda m: m[0].encode("unicode_escape").decode(), str(text).replace("\r\n", "\n"))


def json_line(obj) -> str:
    return _CONTROL.sub(lambda m: f"\\u{ord(m[0]):04x}", json.dumps(obj, ensure_ascii=False, default=str))


def cut(text: str, n: int) -> str:
    return text if len(text) <= n else f"{text[:n]} [cut: {len(text) - n} more characters]"


def short(text: str, n: int) -> str:
    return text if len(text) <= n else text[:n - 3] + "..."
