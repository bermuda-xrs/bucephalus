from __future__ import annotations

import contextlib
import ipaddress
import json
import math
import re
import uuid
from datetime import date, datetime, time

TYPES = {
    "object": dict, "array": list, "string": str, "null": type(None),
    "integer": int, "number": (int, float), "boolean": bool,
}
READERS = ("json_schema", "expected_value")
NOTES = {"title", "description", "default", "examples", "deprecated", "readOnly", "writeOnly", "$schema", "$id", "$comment"}
FORMATS = {"date": date.fromisoformat, "date-time": datetime.fromisoformat, "time": time.fromisoformat, "uuid": uuid.UUID,
           "ipv4": ipaddress.IPv4Address, "ipv6": ipaddress.IPv6Address}


def _number(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def _count(v) -> bool:
    return isinstance(v, int) and not isinstance(v, bool) and v >= 0


def _schema(v) -> bool:
    return isinstance(v, (dict, bool))


def _schemas(v) -> bool:
    return isinstance(v, list) and bool(v) and all(map(_schema, v))


def _regex(v) -> bool:
    try:
        return isinstance(v, str) and bool(re.compile(v))
    except (re.error, OverflowError, RecursionError):
        return False


WORDS = {
    "type": lambda v: v in TYPES if isinstance(v, str) else
    isinstance(v, list) and bool(v) and all(isinstance(t, str) and t in TYPES for t in v),
    "enum": lambda v: isinstance(v, list), "const": lambda v: True,
    "required": lambda v: isinstance(v, list) and all(isinstance(k, str) for k in v),
    "properties": lambda v: isinstance(v, dict) and all(map(_schema, v.values())),
    "additionalProperties": _schema, "minProperties": _count, "maxProperties": _count,
    "items": _schema, "minItems": _count, "maxItems": _count, "uniqueItems": lambda v: isinstance(v, bool),
    "minimum": _number, "maximum": _number, "exclusiveMinimum": _number, "exclusiveMaximum": _number,
    "multipleOf": lambda v: _number(v) and v > 0,
    "minLength": _count, "maxLength": _count, "pattern": _regex, "format": lambda v: isinstance(v, str) and v in FORMATS,
    "anyOf": _schemas, "oneOf": _schemas, "allOf": _schemas, "not": _schema,
}


def problems(schema, path: str = "$") -> list[str]:
    if isinstance(schema, bool):
        return []
    if not isinstance(schema, dict):
        return [f"{path}: a schema is an object, not {type(schema).__name__}"]
    out = []
    for word, v in schema.items():
        if word in NOTES or word.startswith("x-"):
            continue
        if word not in WORDS:
            out.append(f"{path}: {word!r} is not a word this check knows, so it would be skipped")
        elif not WORDS[word](v):
            out.append(f"{path}: {word}: {json.dumps(v, default=str)[:80]} is not a value this check can use")
        elif word == "properties":
            for k, sub in v.items():
                out += problems(sub, f"{path}.{k}")
        elif word in ("additionalProperties", "items", "not"):
            out += problems(v, f"{path}.{word}")
        elif word in ("anyOf", "oneOf", "allOf"):
            for i, sub in enumerate(v):
                out += problems(sub, f"{path}.{word}[{i}]")
    return out


def refusal(criterion: str | None, schema: dict | None) -> str | None:
    if criterion not in READERS or not (found := problems(schema or {})):
        return None
    return "output_schema cannot be checked: " + "; ".join(found)


def _is_type(data, t: str) -> bool:
    return isinstance(data, TYPES[t]) and (t == "boolean" or not isinstance(data, bool))


def _same(a, b) -> bool:
    if isinstance(a, dict) and isinstance(b, dict):
        return a.keys() == b.keys() and all(_same(a[k], b[k]) for k in a)
    if isinstance(a, list) and isinstance(b, list):
        return len(a) == len(b) and all(map(_same, a, b))
    return isinstance(a, bool) == isinstance(b, bool) and a == b


def _key(v):
    # equal exactly when _same says so, and hashable: comparing every pair of a long list would take too long
    if isinstance(v, dict):
        return "object", frozenset((k, _key(x)) for k, x in v.items())
    if isinstance(v, list):
        return "array", tuple(map(_key, v))
    return ("boolean" if isinstance(v, bool) else "value"), v


class _Patterns:
    def __init__(self, stack: contextlib.ExitStack):
        self.stack, self.open = stack, {}

    def finds(self, pattern: str, text: str) -> bool:
        from ..execute.tools.files import _matching

        if pattern not in self.open:
            self.open[pattern] = self.stack.enter_context(_matching(re.compile(pattern), whole=True))
        return bool(self.open[pattern](text, 1))


def validate(data, schema: dict | bool, path: str = "$") -> list[str]:
    with contextlib.ExitStack() as stack:
        try:
            return _errors(data, schema, path, _Patterns(stack))
        except TimeoutError:
            return [f"{path}: matching a pattern of the schema took too long, so the answer was not accepted"]


def _errors(data, schema, path: str, patterns: _Patterns) -> list[str]:
    if isinstance(data, float) and not math.isfinite(data):
        return [f"{path}: {data} is not a finite number"]
    if isinstance(schema, bool):
        return [] if schema else [f"{path}: nothing is allowed here"]
    has = schema.__contains__
    if has("type"):
        wanted = schema["type"] if isinstance(schema["type"], list) else [schema["type"]]
        if not any(_is_type(data, w) for w in wanted):
            return [f"{path}: expected {' or '.join(wanted)}, got {type(data).__name__}"]
    errs: list[str] = []

    def need(word: str, ok) -> None:
        if has(word) and not ok(schema[word]):
            errs.append(f"{path}: {data!r:.80} breaks {word} {schema[word]!r}")

    def within(sub, where: str = path) -> list[str]:
        return _errors(data, sub, where, patterns)

    if isinstance(data, dict):
        errs += [f"{path}: missing required key {k!r}" for k in schema.get("required", []) if k not in data]
        named = schema.get("properties") or {}
        for k, sub in named.items():
            if k in data:
                errs += _errors(data[k], sub, f"{path}.{k}", patterns)
        extra = schema.get("additionalProperties", True)
        for k in sorted(data.keys() - named.keys()) if extra is not True else ():
            errs += [f"{path}: the key {k!r} is not allowed"] if extra is False else \
                _errors(data[k], extra, f"{path}.{k}", patterns)
        need("minProperties", lambda n: len(data) >= n)
        need("maxProperties", lambda n: len(data) <= n)
    elif isinstance(data, list):
        if has("items"):
            for i, item in enumerate(data):
                errs += _errors(item, schema["items"], f"{path}[{i}]", patterns)
        need("minItems", lambda n: len(data) >= n)
        need("maxItems", lambda n: len(data) <= n)
        need("uniqueItems", lambda on: not on or len(set(map(_key, data))) == len(data))
    elif isinstance(data, str):
        need("minLength", lambda n: len(data) >= n)
        need("maxLength", lambda n: len(data) <= n)
        need("pattern", lambda p: patterns.finds(p, data))
        need("format", lambda f: _parses(f, data))
    elif _number(data):
        need("minimum", lambda n: data >= n)
        need("maximum", lambda n: data <= n)
        need("exclusiveMinimum", lambda n: data > n)
        need("exclusiveMaximum", lambda n: data < n)
        need("multipleOf", lambda n: _multiple(data, n))
    if has("const") and not _same(data, schema["const"]):
        errs.append(f"{path}: {data!r} is not {schema['const']!r}")
    if has("enum") and not any(_same(data, v) for v in schema["enum"]):
        errs.append(f"{path}: {data!r} not in enum")
    for sub in schema.get("allOf", []):
        errs += within(sub)
    if has("anyOf") and not any(not within(s) for s in schema["anyOf"]):
        errs.append(f"{path}: fits none of anyOf")
    if has("oneOf") and (n := sum(not within(s) for s in schema["oneOf"])) != 1:
        errs.append(f"{path}: fits {n} of oneOf, not exactly one")
    if has("not") and not within(schema["not"]):
        errs.append(f"{path}: fits what `not` forbids")
    return errs


def _parses(name: str, text: str) -> bool:
    try:
        FORMATS[name](text)
        return True
    except ValueError:
        return False


def _multiple(data, n) -> bool:
    if isinstance(data, int) and isinstance(n, int):
        return data % n == 0
    try:
        q = data / n
    except OverflowError:
        return False
    return math.isfinite(q) and abs(q - round(q)) <= 1e-9 * max(1.0, abs(q))
