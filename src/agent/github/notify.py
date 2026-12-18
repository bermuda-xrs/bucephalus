from __future__ import annotations

import hashlib
import json
import re
import time
import uuid

from ..channel.telegram import allowed_senders

PER_HOUR = 20
TEXT_MAX = 200
LINE_FIELDS = ("repo", "event", "login", "title", "text", "more", "branch", "result", "url")
_PLAIN = re.compile("[\x00-\x1f\x7f-\x9f\u200b-\u200f\u202a-\u202e\u2066-\u2069\ufeff]")


def plain(s: str, n: int = TEXT_MAX) -> str:
    return " ".join(_PLAIN.sub(" ", str(s)).split())[:n]


def line(n: dict) -> str | None:
    if not n["kind"].startswith("github"):
        return None
    d = n["detail"]
    return f"{n['id']}  {n['kind']}  " + "  ".join(str(d.get(k, "")) for k in LINE_FIELDS if d.get(k) not in (None, ""))


def _telegram(ctx):
    from .. import keystore
    from ..channel.telegram import HttpTransport

    cfg = ctx.config.channels.telegram
    token = keystore.get(cfg.token_env) if cfg.enabled else None
    return HttpTransport(token) if token else None


def insert(ctx, nid: str, kind: str, detail: dict, at: float, task_id: str | None = None) -> None:
    ctx.conn.execute("INSERT INTO notifications(id, task_id, kind, detail_json, created_at, seen_at) "
                     "VALUES (?,?,?,?,?,NULL) ON CONFLICT(id) DO UPDATE SET detail_json=excluded.detail_json",
                     (nid, task_id, kind, json.dumps(detail, sort_keys=True), at))
    ctx.conn.commit()


def notify(ctx, repo: str, kind: str, login: str, f: dict) -> dict:
    now = time.time()
    hour = int(now // 3600) * 3600
    n = ctx.conn.execute("SELECT COUNT(*) FROM notifications WHERE kind='github' AND created_at>=? AND created_at<? "
                         "AND json_extract(detail_json,'$.repo')=?", (hour, hour + 3600, repo)).fetchone()[0]
    if n >= PER_HOUR:
        nid = f"n_ghmore_{hashlib.sha256(repo.encode()).hexdigest()[:10]}_{hour}"
        row = ctx.conn.execute("SELECT detail_json FROM notifications WHERE id=?", (nid,)).fetchone()
        more = (json.loads(row[0])["more"] if row else 0) + 1
        insert(ctx, nid, "github.more", {"repo": repo, "more": more, "hour": hour}, hour + 3600)
        return {"action": "capped", "more": more}
    detail = {"repo": repo, "event": kind, "login": plain(login, 45).replace("@", ""), "title": plain(f["title"], 200),
              "text": plain(f["text"]), "url": plain(f["url"], 300)}
    nid = "n_" + uuid.uuid4().hex[:12]
    insert(ctx, nid, "github", detail, now)
    tx = _telegram(ctx)
    if tx is not None:
        text = (f"{detail['repo']} {detail['event']} by {detail['login']}: {detail['title']}\n{detail['text']}\n"
                f"(link in bucephalus notifications)")
        for s in allowed_senders(ctx.conn, ctx.config.channels.telegram):
            try:
                tx.send_message(s["sender"], text)
            except Exception:  # noqa: BLE001, S112
                continue
    return {"action": "notified", "notification_id": nid}
