from __future__ import annotations

import hashlib
import json
import re
import time
import uuid

from ..channel.telegram import send_to_allowed
from ..shown import short

PER_HOUR = 20
TEXT_MAX = 200
LINE_FIELDS = ("repo", "event", "login", "title", "text", "more", "branch", "result", "url")
_PLAIN = re.compile("[\x00-\x1f\x7f-\x9f\u200b-\u200f\u202a-\u202e\u2066-\u2069\ufeff]")


def plain(s: str, n: int = TEXT_MAX) -> str:
    return short(" ".join(_PLAIN.sub(" ", str(s)).split()), n)


def line(n: dict) -> str | None:
    if not n["kind"].startswith(("github", "telegram", "web")):
        return None
    d = n["detail"]
    return f"{n['id']}  {n['kind']}  " + "  ".join(str(d.get(k, "")) for k in LINE_FIELDS if d.get(k) not in (None, ""))


def insert(ctx, nid: str, kind: str, detail: dict, at: float, task_id: str | None = None) -> None:
    ctx.conn.execute("INSERT INTO notifications(id, task_id, kind, detail_json, created_at, seen_at) "
                     "VALUES (?,?,?,?,?,NULL) ON CONFLICT(id) DO UPDATE SET detail_json=excluded.detail_json",
                     (nid, task_id, kind, json.dumps(detail, sort_keys=True), at))
    ctx.conn.commit()


def event_trouble(ctx, repo: str, e: Exception) -> None:
    from ..retries import notice

    repo = plain(repo, 200)
    if not ctx.conn.execute("SELECT 1 FROM notifications WHERE kind='github.trouble' AND created_at>? "
                            "AND json_extract(detail_json,'$.repo')=?", (time.time() - 3600, repo)).fetchone():
        notice(ctx, None, "github.trouble", {"repo": repo, "text": (
            f"A GitHub event of {repo} was not handled: {plain(str(e) or type(e).__name__)}. If polling is on it is tried "
            "again; otherwise press Redeliver on the webhook's page")})


def notify(ctx, repo: str, kind: str, login: str, f: dict) -> dict:
    now = time.time()
    hour = int(now // 3600) * 3600
    n = ctx.conn.execute("SELECT COUNT(*) FROM notifications WHERE kind='github' AND created_at>=? AND created_at<? "
                         "AND json_extract(detail_json,'$.repo')=?", (hour, hour + 3600, repo)).fetchone()[0]
    if n >= PER_HOUR:
        nid = f"n_ghmore_{hashlib.sha256(repo.encode()).hexdigest()[:10]}_{hour}"
        row = ctx.conn.execute("SELECT detail_json FROM notifications WHERE id=?", (nid,)).fetchone()
        more = (json.loads(row[0])["more"] if row else 0) + 1
        insert(ctx, nid, "github.more", {"repo": repo, "more": more, "hour": hour}, now)
        return {"action": "capped", "more": more}
    detail = {"repo": repo, "event": kind, "login": plain(login, 45).replace("@", ""), "title": plain(f["title"], 200),
              "text": plain(f["text"]), "url": plain(f["url"], 300)}
    nid = "n_" + uuid.uuid4().hex[:12]
    insert(ctx, nid, "github", detail, now)
    send_to_allowed(ctx, f"{detail['repo']} {detail['event']} by {detail['login']}: {detail['title']}\n"
                         f"{detail['text']}\n(link in bucephalus notifications)")
    return {"action": "notified", "notification_id": nid}
