from __future__ import annotations

import hashlib
import re
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from ..kernel.types import Taint
from ..runlock import RunLock

USER_CAP = 1400
MEMORY_CAP = 2200
READ_WAIT_S = 2.0
BUSY = "Memory is busy: another program is changing it. Nothing was changed here; try again in a moment."

USER_FILE = "USER.md"
MEMORY_FILE = "MEMORY.md"

_ENTRY_RX = re.compile(r"^- \[(trusted|user|untrusted)\] (.*)$")


class MemoryTooLarge(RuntimeError):
    ...


class UntrustedMemoryRefused(RuntimeError):
    ...


class MemoryChangedOutside(RuntimeError):
    ...


@dataclass(frozen=True)
class MemoryEntry:
    text: str
    taint: Taint

    def render(self) -> str:
        return f"- [{self.taint.value}] {self.text}"


def parse_entries(text: str) -> list[MemoryEntry]:
    out = []
    for line in text.splitlines():
        m = _ENTRY_RX.match(line.strip())
        if m:
            out.append(MemoryEntry(m.group(2).strip(), Taint(m.group(1))))
    return out


class MemoryStore:
    FILES = {"user": (USER_FILE, USER_CAP), "memory": (MEMORY_FILE, MEMORY_CAP)}

    def __init__(self, root: str | Path):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)

    def path(self, tier: str) -> Path:
        if tier not in self.FILES:
            raise KeyError(f"unknown memory file {tier!r}; expected one of "
                           f"{sorted(self.FILES)}")
        return self.root / self.FILES[tier][0]

    def cap(self, tier: str) -> int:
        return self.FILES[tier][1]

    def read_raw(self, tier: str) -> str:
        p = self.path(tier)
        return p.read_text(encoding="utf-8") if p.exists() else ""

    def entries(self, tier: str) -> list[MemoryEntry]:
        return parse_entries(self.read_raw(tier))

    def other_lines(self, tier: str, text: str | None = None) -> list[str]:
        return [ln.strip() for ln in (self.read_raw(tier) if text is None else text).splitlines() if ln.strip() and not parse_entries(ln)]

    def lock(self, wait_s: float = 10) -> RunLock:
        return RunLock(self.root.with_name(self.root.name + ".lock"), label="memory", wait_s=wait_s)

    @contextmanager
    def _changing(self):
        with self.lock():
            texts = self.texts()  # read once: what is checked, changed and recorded is the same text
            if check_fingerprint(self, texts) != INTACT:
                raise MemoryChangedOutside(
                    "persistent memory was changed outside Bucephalus and nobody has accepted the change, so nothing "
                    "was written. A person must read it with `bucephalus memory`, then accept it with "
                    "`bucephalus memory --accept` or on the console's Memory page.")
            yield texts
            _bless(self, texts)

    def write(self, tier: str, text: str, taint: Taint) -> dict:
        text = " ".join((text or "").split())
        if not text:
            raise ValueError("refusing to store an empty memory entry")
        if taint == Taint.UNTRUSTED:
            raise UntrustedMemoryRefused(
                "tier 1 memory is rendered into the stable prefix of every "
                "future session, so untrusted-derived content may not enter "
                "it. Tier 2 (find) holds it instead and returns it "
                "stamped UNTRUSTED."
            )
        entry = MemoryEntry(text, taint)
        if len(entry.render()) + 1 > self.cap(tier):
            raise MemoryTooLarge(
                f"a single entry of {len(entry.render())} chars cannot fit "
                f"the {tier} cap of {self.cap(tier)}")

        with self._changing() as texts:
            before = texts[tier]
            gap = "\n" if before and not before.endswith("\n") else ""
            after, dropped = self._consolidate(tier, f"{before}{gap}{entry.render()}\n", keep=text)
            self.path(tier).write_text(after, encoding="utf-8")
            texts[tier] = after
        return {
            "tier": tier,
            "stored": entry.render(),
            "entries": len(parse_entries(after)),
            "chars": len(after),
            "cap": self.cap(tier),
            "consolidated": [d.render() for d in dropped],
        }

    def consolidate(self, tier: str) -> dict:
        with self._changing() as texts:
            before = texts[tier]
            after, dropped = self._consolidate(tier, before)
            self.path(tier).write_text(after, encoding="utf-8")
            texts[tier] = after
        return {"tier": tier, "before": len(parse_entries(before)), "after": len(parse_entries(after)),
                "dropped": [d.render() for d in dropped],
                "chars": len(after), "cap": self.cap(tier)}

    def _consolidate(self, tier: str, text: str, keep: str = "") -> tuple[str, list[MemoryEntry]]:
        seen: set[str] = set()
        lines: list[tuple[str, MemoryEntry | None]] = []
        dropped: list[MemoryEntry] = []
        for line in text.splitlines(keepends=True):
            e = next(iter(parse_entries(line)), None)
            if e and e.text.lower() in seen:
                dropped.append(e)
                continue
            if e:
                seen.add(e.text.lower())
            lines.append((line, e))
        size, kept = sum(len(line) for line, _ in lines), []
        for line, e in lines:
            if e and size > self.cap(tier) and e.text.lower() != keep.lower():
                dropped.append(e)
                size -= len(line)
            else:
                kept.append(line)
        if size > self.cap(tier):
            own = sum(len(line) for line, e in lines if not e)
            raise MemoryTooLarge(
                f"{self.FILES[tier][0]} holds {own} characters that are not memory lines. A person wrote them, so they "
                f"are never dropped, and they leave too little room under the limit of {self.cap(tier)}: nothing was "
                "changed. A person can shorten that text in the file, then run `bucephalus memory --accept`.")
        return "".join(kept), dropped

    def texts(self) -> dict[str, str]:
        return {tier: self.read_raw(tier) for tier in sorted(self.FILES)}

    def fingerprint(self, texts: dict[str, str] | None = None) -> str:
        texts = self.texts() if texts is None else texts
        h = hashlib.sha256()
        for tier in sorted(self.FILES):
            h.update(tier.encode())
            h.update(b"\0")
            h.update(texts[tier].encode("utf-8"))
            h.update(b"\0")
        return h.hexdigest()

    def snapshot(self, texts: dict[str, str] | None = None) -> dict:
        return {tier: text.rstrip() for tier, text in (self.texts() if texts is None else texts).items()}


BLESSED_FILE = ".fingerprint"

INTACT = "intact"
TAMPERED = "tampered"
UNRECORDED = "unrecorded"


def forget(store: MemoryStore, text: str) -> list[str]:
    needle = text.lower()
    removed = []
    with store.lock():
        texts = store.texts()
        accepted = check_fingerprint(store, texts) == INTACT
        for tier in sorted(store.FILES):
            kept, gone = [], []
            for line in texts[tier].splitlines(keepends=True):
                hit = [e for e in parse_entries(line) if needle in e.text.lower()]
                gone += hit
                if not hit:
                    kept.append(line)
            if gone:
                texts[tier] = "".join(kept)
                store.path(tier).write_text(texts[tier], encoding="utf-8")
                removed += [f"{tier}: {e.text}" for e in gone]
        if removed and (accepted or not any(t.strip() for t in texts.values())):
            _bless(store, texts)
    return removed


def record_fingerprint(store: MemoryStore, shown: str | None = None) -> str:
    # shown is the fingerprint, or its first 16 characters or more, of what a person was looking at when they accepted
    with store.lock():
        texts = store.texts()
        if shown is not None and not (len(shown) >= 16 and store.fingerprint(texts).startswith(shown)):
            raise MemoryChangedOutside("Memory changed since it was shown, so nothing was accepted. Read it again, then accept it.")
        return _bless(store, texts)


def _bless(store: MemoryStore, texts: dict[str, str]) -> str:
    fp = store.fingerprint(texts)
    (store.root / BLESSED_FILE).write_text(fp, encoding="utf-8")
    return fp


def check_fingerprint(store: MemoryStore, texts: dict[str, str] | None = None) -> str:
    texts = store.texts() if texts is None else texts
    p = store.root / BLESSED_FILE
    recorded = p.read_text(encoding="utf-8").strip() if p.exists() else None
    if not recorded:
        empty = not any(t.strip() for t in texts.values())
        return INTACT if empty else UNRECORDED
    return INTACT if recorded == store.fingerprint(texts) else TAMPERED


def read_settled(store: MemoryStore) -> tuple[str, dict[str, str]]:
    with store.lock(READ_WAIT_S):
        texts = store.texts()
        return check_fingerprint(store, texts), texts


def tier1_snapshot(store: MemoryStore | None, isolated: bool, texts: dict[str, str] | None = None) -> dict:
    if store is None or isolated:
        return {tier: "" for tier in sorted(MemoryStore.FILES)}
    return store.snapshot(texts)


def render_for_prefix(snapshot: dict) -> str:
    parts = []
    for tier in sorted(snapshot):
        body = (snapshot.get(tier) or "").rstrip()
        parts.append(f"<memory name=\"{tier}\">\n{body}\n</memory>\n")
    return "".join(parts)
