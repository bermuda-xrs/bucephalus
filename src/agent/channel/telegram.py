from __future__ import annotations

import collections
import json
import logging
import re
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Protocol

from .. import keystore, retries
from ..execute.loop import run_task
from ..kernel.asks import answers, owner, to_resume, to_run
from ..kernel.db import chain_lock, transaction
from ..kernel.events import NOT_A_PART, EventLog, sha256_hex
from ..kernel.tasks import create_task, load_task, set_status
from ..kernel.types import TaskContract, TaskStatus
from ..runlock import RunLockBusy
from ..security.origin import GITHUB, TELEGRAM, channel_budget
from ..shown import cut

log = logging.getLogger("agent.telegram")

API = "https://api.telegram.org"

MAX_RECORDED_BODY = 4096

MAX_DROPS = 500

MAX_SEEN_UPDATES = 1000

# after a week without a message Telegram may start again from any number, also a lower one; it keeps a message for a day
QUIET_S = 5 * 86400.0

REFUSED = f"{TELEGRAM}:refused"

OWED = f"{TELEGRAM}:owed"

LOOK_S = 1.0

# the console and the terminal run a task themselves after its approval; the bot takes only what they leave
ELSEWHERE_S = 5.0

PART_S = 1.1  # Telegram allows about one message a second in a chat

_MUTE = threading.local()  # _send holds this while Telegram asked us to wait

HELP = re.compile(r"/(start|help)(@\w+)?(\s|$)", re.I)
HELP_TEXT = ("Write a task as a message. I work on it and send the answer here. If I need your approval, I ask here with buttons.\n"
             "Each task may use ${usd:.2f} and {seconds} seconds, and only the files in: {scope}")


class Transport(Protocol):
    def get_updates(self, offset: int, timeout: int) -> list[dict]: ...
    def send_message(self, chat_id, text: str, buttons: list | None = None) -> dict: ...
    def answer_callback(self, callback_id: str, text: str) -> dict: ...


MAX_MESSAGE = 4000  # HttpTransport cuts a longer one
MAX_SHOWN = 6 * MAX_MESSAGE


class HttpTransport:
    def __init__(self, token: str, base: str = API):
        if not token:
            raise ValueError(
                "no bot token. Set the environment variable named by "
                "channels.telegram.token_env; the token must not be written "
                "into config.yaml."
            )
        self._token = token
        self._base = base

    def _call(self, method: str, payload: dict, timeout: float = 60.0) -> dict:
        url = f"{self._base}/bot{self._token}/{method}"
        req = urllib.request.Request(
            url, data=json.dumps(payload).encode("utf-8"),
            headers={"content-type": "application/json"},
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                body = json.loads(r.read().decode("utf-8"))
        except urllib.error.URLError as e:
            raise TransportError(f"{method} failed: {e.reason}") from None
        if not body.get("ok"):
            raise TransportError(f"{method} refused: {body.get('description', '?')}")
        return body.get("result", {})

    def get_updates(self, offset: int, timeout: int) -> list[dict]:
        return self._call("getUpdates",
                          {"offset": offset, "timeout": timeout},
                          timeout=timeout + 10) or []

    def send_message(self, chat_id, text: str, buttons: list | None = None) -> dict:
        payload: dict = {"chat_id": chat_id, "text": text[:4000]}
        if buttons:
            payload["reply_markup"] = {"inline_keyboard": buttons}
        return self._call("sendMessage", payload)

    def answer_callback(self, callback_id: str, text: str) -> dict:
        return self._call("answerCallbackQuery",
                          {"callback_query_id": callback_id, "text": text[:200]})


class TransportError(RuntimeError):
    after = 0.0


def _refusal(e: BaseException | None) -> tuple[str, float]:
    # what Telegram says, and the seconds it asks us to wait; the reason alone must do when it cannot be read
    if not isinstance(e, urllib.error.HTTPError):
        return "", 0.0
    try:
        body = json.loads(e.read())
        said, after = body.get("description"), (body.get("parameters") or {}).get("retry_after")
    except Exception:  # noqa: BLE001
        return "", 0.0
    return (f" ({said[:300]})" if isinstance(said, str) and said else "",
            float(after) if type(after) is int and after > 0 else 0.0)


class Quiet:
    def __init__(self, inner: Transport, token: str):
        self._inner, self._token = inner, token

    def __getattr__(self, name: str):
        call = getattr(self._inner, name)

        def quiet(*args, **kwargs):
            try:
                return call(*args, **kwargs)
            except TransportError as e:
                said, after = _refusal(e.__context__)
                why = (str(e) + said).replace(self._token, "[token]")
            except Exception as e:  # noqa: BLE001 - its text can hold the address, and the address holds the token
                why, after = f"{name} failed: {type(e).__name__}", 0.0
            err = TransportError(why)
            err.after = after
            raise err
        return quiet


@dataclass
class FakeTransport:
    updates: list[dict] = field(default_factory=list)
    sent: list[dict] = field(default_factory=list)
    answered: list[dict] = field(default_factory=list)

    def get_updates(self, offset: int, timeout: int) -> list[dict]:
        out = [u for u in self.updates if u.get("update_id", 0) >= offset]
        return out

    def send_message(self, chat_id, text: str, buttons: list | None = None) -> dict:
        self.sent.append({"chat_id": chat_id, "text": text, "buttons": buttons})
        return {"message_id": len(self.sent)}

    def answer_callback(self, callback_id: str, text: str) -> dict:
        self.answered.append({"id": callback_id, "text": text})
        return {}


def record_drop(conn, channel: str, sender: str, reason: str, body: str) -> None:
    digest = sha256_hex(body[:MAX_RECORDED_BODY])
    conn.execute(
        """INSERT INTO channel_drops(channel, sender, reason, body_sha256,
                                     body_len, created_at)
           VALUES (?,?,?,?,?,?)""",
        (channel, str(sender), reason, digest, len(body), time.time()),
    )
    conn.execute(
        """DELETE FROM channel_drops WHERE id NOT IN
           (SELECT id FROM channel_drops ORDER BY id DESC LIMIT ?)""",
        (MAX_DROPS,),
    )
    conn.commit()


def _listed(conn, channel: str) -> list[str]:
    return [r[0] for r in conn.execute(
        "SELECT sender FROM channel_allowlist WHERE channel=? ORDER BY added_at, rowid", (channel,)).fetchall()]


def _list(conn, sender: str, to: str, off: str) -> None:
    with transaction(conn) as w:
        w.execute("DELETE FROM channel_allowlist WHERE channel=? AND sender=?", (off, str(sender)))
        w.execute("INSERT OR IGNORE INTO channel_allowlist(channel, sender, added_at, added_by) VALUES (?,?,?,?)",
                  (to, str(sender), time.time(), "console"))


def console_allowed(conn) -> list[str]:
    return _listed(conn, TELEGRAM)


def allow_sender(conn, sender: str) -> None:
    _list(conn, sender, TELEGRAM, off=REFUSED)


def revoke_sender(conn, sender: str) -> None:
    _list(conn, sender, REFUSED, off=TELEGRAM)


def allowed_senders(conn, cfg) -> list[dict]:
    refused = _listed(conn, REFUSED)
    seen = [str(x) for x in cfg.allowed_senders if str(x) not in refused]
    return ([{"sender": s, "source": "config"} for s in seen]
            + [{"sender": s, "source": "console"} for s in console_allowed(conn) if s not in seen and s not in refused])


def send_to_allowed(ctx, text: str) -> None:
    if getattr(_MUTE, "n", 0):
        return
    cfg = ctx.config.channels.telegram
    token = keystore.get(cfg.token_env) if cfg.enabled else None
    if not token:
        return
    transport = Quiet(HttpTransport(token), token)
    for s in allowed_senders(ctx.conn, cfg):
        try:
            transport.send_message(s["sender"], text)
        except Exception:  # noqa: BLE001, S112
            continue


def recent_drops(conn, limit: int = 50) -> list[dict]:
    rows = conn.execute(
        """SELECT channel, sender, reason, body_sha256, body_len, created_at
           FROM channel_drops ORDER BY id DESC LIMIT ?""", (limit,)
    ).fetchall()
    return [{"channel": r[0], "sender": r[1], "reason": r[2],
             "body_sha256": r[3], "body_len": r[4], "created_at": r[5]}
            for r in rows]


def _shown(answer) -> str:
    value = answer
    if isinstance(answer, str):
        try:
            value = json.loads(answer)
        except ValueError:
            return answer
        if not isinstance(value, (dict, list)):
            return answer
    if isinstance(value, dict) and set(value) == {"answer"}:
        value = value["answer"]
    return value if isinstance(value, str) else json.dumps(value, indent=2, ensure_ascii=False)


def _why(e: Exception) -> str:
    return str(e) or type(e).__name__


# a video note and an animation come with a second field, so the more exact name is first
UNREAD = (("photo", "picture"), ("animation", "animation"), ("video", "video"), ("video_note", "video"), ("voice", "voice message"),
          ("audio", "sound file"), ("document", "file"), ("sticker", "sticker"), ("paid_media", "picture or video"),
          ("story", "story"), ("contact", "contact"), ("venue", "place"), ("location", "location"), ("poll", "poll"),
          ("checklist", "checklist"), ("dice", "dice"), ("game", "game"))


def _unread(msg: dict) -> str | None:
    known = next((name for key, name in UNREAD if key in msg), None)
    # a kind that is newer than this list still names a file; a note of the chat itself (somebody joined) does not
    return known or next(("message" for v in msg.values() if isinstance(v, dict) and "file_id" in v), None)


class TelegramBot:
    def __init__(self, ctx, transport: Transport, cfg=None):
        self.ctx = ctx
        self.tx = transport
        self.cfg = cfg or ctx.config.channels.telegram
        self.offset = self._resume_offset()
        self.queued = False
        self._resume: collections.deque = collections.deque()
        self._later: dict[str, float] = {}
        self._taken: set[str] = set()
        self._unsendable: set[str] = set()
        self._look_at = 0.0
        self._unsent: collections.deque = collections.deque()
        self._album = None
        self._stop = threading.Event()
        self._skip_unseen, self._say = False, None

    def _resume_offset(self) -> int:
        row = self.ctx.conn.execute(
            "SELECT update_id, seen_at FROM channel_updates WHERE channel=? ORDER BY rowid DESC LIMIT 1",
            (TELEGRAM,)).fetchone()
        self._heard = row[1] if row else time.time()
        return row[0] + 1 if row else 0

    def _claim(self, update_id: int) -> bool:
        cur = self.ctx.conn.execute(
            """INSERT OR IGNORE INTO channel_updates(channel, update_id, seen_at)
               VALUES (?,?,?)""", (TELEGRAM, int(update_id), time.time()))
        claimed = cur.rowcount == 1
        self.ctx.conn.execute(
            """DELETE FROM channel_updates WHERE channel=? AND rowid NOT IN
               (SELECT rowid FROM channel_updates WHERE channel=?
                ORDER BY rowid DESC LIMIT ?)""",
            (TELEGRAM, TELEGRAM, MAX_SEEN_UPDATES))
        self.ctx.conn.commit()
        return claimed

    def _bind(self, task_id: str, chat_id, conn=None) -> None:
        (conn or self.ctx.conn).execute(
            """INSERT OR REPLACE INTO channel_routes(task_id, channel, chat_id,
                                                     created_at)
               VALUES (?,?,?,?)""",
            (task_id, TELEGRAM, str(chat_id), time.time()))
        if conn is None:
            self.ctx.conn.commit()

    def _chat(self, task_id: str | None):
        while task_id:
            row = self.ctx.conn.execute(
                "SELECT r.chat_id, t.parent_id FROM tasks t LEFT JOIN channel_routes r ON r.task_id=t.id WHERE t.id=?",
                (task_id,)).fetchone()
            if row is None or row[0] is not None:
                return row and row[0]
            task_id = row[1]
        return None

    def _owner(self, task_id: str) -> str:
        return owner(self.ctx.conn, task_id)

    def _trouble(self, text: str) -> None:
        log.warning(text)
        retries.notice(self.ctx, None, "telegram.trouble", {"text": text})

    def _send(self, chat, text: str, task_id: str | None = None, buttons: list | None = None) -> bool:
        limit = self.ctx.config.limits.max_retries
        text = text if len(text) <= MAX_MESSAGE else cut(text, MAX_MESSAGE - 40)  # the transport cuts there without a word
        for n in range(1, limit + 2):
            try:
                self.tx.send_message(chat, text, buttons=buttons)
                return True
            except Exception as e:  # noqa: BLE001
                why, last, after = _why(e), n > limit, getattr(e, "after", 0.0)
            if after:
                _MUTE.n = getattr(_MUTE, "n", 0) + 1
            try:
                if task_id:
                    retries.tell(self.ctx, task_id, "A Telegram message", n, why, stopped=last)
                else:
                    self._trouble(f"A Telegram message was not sent: {why}. "
                                  + ("It is not tried again" if last else f"It is tried again, retry {n} of {limit}"))
                if not last:
                    self._stop.wait(retries.wait_s(min(n, 6), after))
            finally:
                if after:
                    _MUTE.n -= 1
        return False

    def _reply(self, callback_id: str, text: str) -> None:
        try:
            self.tx.answer_callback(callback_id, text)
        except Exception as e:  # noqa: BLE001 - Telegram takes no reply to an old press, and the press counts all the same
            log.warning("the reply to a button was not sent: %s", _why(e))

    def _waiting(self) -> list[str]:
        rows = self.ctx.conn.execute(
            f"SELECT id FROM tasks WHERE origin=? AND status IN ('pending', 'running') AND {NOT_A_PART} "
            "ORDER BY created_at, rowid", (TELEGRAM,)).fetchall()
        return [r[0] for r in rows]

    def _owe(self, task_id: str) -> None:
        self.ctx.conn.execute("INSERT OR IGNORE INTO webhook_deliveries(hook, delivery_id, task_id, created_at) VALUES (?,?,?,?)",
                              (OWED, task_id, task_id, time.time()))
        self.ctx.conn.commit()

    def _tell_result(self, task_id: str, text: str) -> None:
        chat = self._chat(task_id)
        if chat is not None and not self._send(chat, text, task_id):
            self._unsendable.add(task_id)
            return
        self.ctx.conn.execute("DELETE FROM webhook_deliveries WHERE hook=? AND delivery_id=? AND EXISTS "
                              "(SELECT 1 FROM tasks WHERE id=? AND status IN ('done', 'failed', 'halted'))",
                              (OWED, task_id, task_id))
        self.ctx.conn.commit()

    def _owed(self) -> list[str]:
        return [r[0] for r in self.ctx.conn.execute(
            "SELECT t.id FROM webhook_deliveries d JOIN tasks t ON t.id=d.delivery_id WHERE d.hook=? "
            "AND t.status IN ('done', 'failed', 'halted') ORDER BY d.created_at, d.rowid", (OWED,)).fetchall()]

    def _tell_owed(self, task_id: str, note: str = "") -> None:
        if task_id not in self._owed():
            return
        row = self.ctx.conn.execute(
            "SELECT content FROM artifacts WHERE task_id=? AND kind='answer' AND json_extract(origin_json, '$.source')='final' "
            "ORDER BY created_at DESC, rowid DESC LIMIT 1", (task_id,)).fetchone()
        last = self.ctx.log.last(task_id, "task.status_changed")
        status = last and last["payload"].get("reason") or load_task(self.ctx.conn, task_id).status.value
        self._tell_result(task_id, f"{task_id} {status}\n\n{note}{_shown(row[0]) if row else ''}")

    def _due(self, task_id: str) -> bool:
        # asked under the run lock: another program may have ended the task since it was listed
        answered = {to_run(self.ctx.conn, a.task_id) for a in answers(self.ctx.conn, origin=TELEGRAM)}
        if load_task(self.ctx.conn, task_id).status not in (TaskStatus.PENDING, TaskStatus.RUNNING) and task_id not in answered:
            return False
        self._owe(task_id)
        return True

    def allowed(self, sender) -> bool:
        return str(sender) in {a["sender"] for a in allowed_senders(self.ctx.conn, self.cfg)}

    def handle_update(self, update: dict) -> dict:
        if "callback_query" in update:
            cb = update["callback_query"]
            try:
                return self._handle_callback(cb)
            except Exception:
                self._taken.discard((cb.get("data") or "").partition(":")[2])  # the worker finds the decision, if there is one
                raise
        if "message" in update:
            return self._handle_message(update["message"])
        return {"action": "ignored", "why": "no message or callback"}

    def _handle_message(self, msg: dict) -> dict:
        sender = (msg.get("from") or {}).get("id", "")
        chat = (msg.get("chat") or {}).get("id", sender)
        text = msg.get("text") or msg.get("caption") or ""

        if not self.allowed(sender):
            record_drop(self.ctx.conn, TELEGRAM, sender, "sender not allowlisted", text)
            return {"action": "dropped", "sender": str(sender)}

        unread, album = _unread(msg), msg.get("media_group_id")
        told, self._album = album is not None and album == self._album, album
        if not text.strip():
            if unread and not told:
                self._send(chat, f"Your {unread} was not read: this bot reads only text. Write the task as text, or as the "
                                 "caption of a file")
            return {"action": "ignored", "why": f"no text, only a {unread}" if unread else "empty message"}

        if HELP.match(text.strip()):
            budget = channel_budget(self.ctx.config.limits)
            self._send(chat, HELP_TEXT.format(usd=budget.usd, seconds=budget.seconds, scope=", ".join(self.cfg.artifact_scope)))
            return {"action": "helped"}

        if len(self._waiting()) >= self.cfg.max_queue:
            self._send(chat, f"the queue is full ({self.cfg.max_queue} waiting); try again later")
            return {"action": "refused", "why": "queue full"}

        contract = TaskContract(
            goal=text,
            success_criterion="always_pass",
            artifact_scope=list(self.cfg.artifact_scope),
        )
        budget = channel_budget(self.ctx.config.limits)
        # in one step: the worker can take a task the moment it is there, and needs its chat for the answer
        with chain_lock(), transaction(self.ctx.conn) as w:
            log = EventLog(w)
            task = create_task(w, log, contract, budget, origin=TELEGRAM)
            self._bind(task.id, chat, w)
        waiting = self._waiting()
        ahead = waiting.index(task.id) if task.id in waiting else 0
        self._send(
            chat,
            (f"queued {task.id}, {ahead} ahead\n" if ahead else f"started {task.id}\n") +
            f"budget ${budget.usd:.2f} / {budget.seconds}s\n"
            f"restricted: {', '.join(sorted(self.ctx.tool_policy(task.id).denied))}"
            + (f"\nThe {unread} itself was not read: this bot reads only text, so the task is only what you wrote with it"
               if unread else ""),
            task.id,
        )
        return {"action": "created", "task_id": task.id, "chat_id": chat}

    def run(self, task_id: str) -> dict:
        try:
            result = run_task(self.ctx, task_id, due=lambda: self._due(task_id))
        except RunLockBusy:
            self._owe(task_id)
            self._later[task_id] = time.monotonic() + retries.MAX_WAIT_S
            return {"action": "busy"}
        except Exception as e:  # noqa: BLE001
            why = f"{type(e).__name__}: {e}"
            if not self._again(task_id, why):
                self._tell_result(task_id, f"{task_id} failed: {why}")
            return {"action": "failed", "error": why}
        if result.status == "not_due":
            self._owe(task_id)
            self._tell_owed(task_id, "It was finished outside this chat.\n\n")
            return {"action": "not_due"}
        if result.status == "paused" and result.approval_id:
            self._ask(task_id, result.approval_id)
            return {"action": "parked", "approval_id": result.approval_id}
        why = result.reason if result.status in ("already_done", "retry_limit") else ""
        self._tell_result(task_id, f"{task_id} {result.status}\n\n{_shown(result.answer) if result.answer else why}")
        return {"action": "finished", "status": result.status}

    def _again(self, task_id: str, why: str) -> bool:
        task = load_task(self.ctx.conn, task_id)
        if task.status not in (TaskStatus.PENDING, TaskStatus.PAUSED, TaskStatus.RUNNING):
            return False
        n = len(self.ctx.log.events(task_id, "retry.started", match={"what": "The task"})) + 1
        stopped = n > self.ctx.config.limits.max_retries
        if stopped:
            set_status(self.ctx.conn, self.ctx.log, task, TaskStatus.FAILED, "retry_limit")
        else:
            self._later[task_id] = time.monotonic() + retries.wait_s(min(n, 6), 0)
        retries.tell(self.ctx, task_id, "The task", n, why, stopped=stopped)
        return not stopped

    def _ask(self, task_id: str, approval_id: str) -> None:
        chat = self._chat(task_id)
        if chat is None:
            return
        p = next((a for a in self.ctx.pending_approvals() if a["id"] == approval_id), None)
        if p is None:
            return
        text = f"approval needed for {task_id}\ntool: {p['tool']}\n{p['preview']}\nwhy: {p['reason']}"
        buttons = [{"text": "deny", "callback_data": f"deny:{approval_id}"}]
        if len(text) > MAX_SHOWN:
            text = (f"approval needed for {task_id}\ntool: {p['tool']}\nwhy: {p['reason']}\n\nIt is too long to show here. "
                    "Read it and decide in the console or with `bucephalus approvals`.")
        else:
            buttons.insert(0, {"text": "approve", "callback_data": f"approve:{approval_id}"})
        size = MAX_MESSAGE - 20
        parts = [text] if len(text) <= MAX_MESSAGE else [text[i:i + size] for i in range(0, len(text), size)]
        if len(parts) > 1:  # Telegram refuses a message that is only spaces, and the reader must see that none is missing
            parts = [f"[{n} of {len(parts)}]\n{part}" for n, part in enumerate(parts, 1)]
        for part in parts[:-1]:
            if not self._send(chat, part, task_id):
                parts, buttons = [f"A part of the question for {task_id} could not be sent, so it can only be denied here. Read it "
                                  "whole and decide in the console or with `bucephalus approvals`."], buttons[-1:]
                break
            if PART_S:
                self._stop.wait(PART_S)
        self._send(chat, parts[-1], task_id, [buttons])

    def _handle_callback(self, cb: dict) -> dict:
        sender = (cb.get("from") or {}).get("id", "")
        data = cb.get("data") or ""
        cb_id = cb.get("id", "")

        if not self.allowed(sender):
            record_drop(self.ctx.conn, TELEGRAM, sender,
                        "callback from non-allowlisted sender", data)
            self._reply(cb_id, "not authorised")
            return {"action": "refused", "why": "sender not allowlisted"}

        decision, _, approval_id = data.partition(":")
        if decision not in ("approve", "deny") or not approval_id:
            return {"action": "ignored", "why": "unparseable callback"}

        row = self.ctx.conn.execute(
            "SELECT task_id FROM approvals WHERE id=?", (approval_id,)).fetchone()
        if row is not None and self.ctx.task_origin(row[0]) == GITHUB:
            self.ctx.log.append(row[0], "channel.refused",
                                {"approval_id": approval_id, "sender": str(sender),
                                 "why": "a GitHub task is approved only in the console, desktop or IDE"})
            self._reply(cb_id, "approve this one in the console")
            return {"action": "refused", "why": "a GitHub task is approved only in the console, desktop or IDE"}
        if row is not None:
            routed = self._chat(row[0])
            pressed_in = ((cb.get("message") or {}).get("chat") or {}).get("id")
            if routed is None or str(routed) != str(pressed_in):
                self.ctx.log.append(row[0], "channel.refused",
                                    {"approval_id": approval_id, "sender": str(sender),
                                     "why": "approval not routed to this chat"})
                self._reply(cb_id, "not this chat's decision")
                return {"action": "refused", "why": "approval not routed to this chat"}

        if self.queued:
            self._taken.add(approval_id)  # before it is decided, or the worker could take it up a second time
        try:
            out = self.ctx.resolve_approval(approval_id, decision == "approve", by=f"telegram {sender}")
        except KeyError:
            self._reply(cb_id, "no such approval")
            return {"action": "ignored", "why": "no such approval"}

        task_id = out["task_id"]
        if out.get("already_decided"):
            self._taken.discard(approval_id)
            self.ctx.log.append(task_id, "channel.refused",
                                {"approval_id": approval_id, "sender": str(sender),
                                 "why": "already decided",
                                 "standing_decision": out.get("decision")})
            self._reply(cb_id, f"already {out.get('decision')}")
            return {"action": "already_decided", "decision": out.get("decision")}

        self.ctx.log.append(task_id, "channel.approved_by",
                            {"approval_id": approval_id, "sender": str(sender),
                             "decision": decision, "channel": TELEGRAM})
        from ..kernel.integrity import checkpoint
        checkpoint(self.ctx.log, self.ctx.anchor, task_id)

        self._reply(cb_id, "approved" if out["approved"] else "denied")
        # either way the task resumes: a refusal is consumed at its next start, and it carries on without the action
        if self.queued:
            self._resume.append(to_run(self.ctx.conn, task_id))
        else:
            self.run(to_run(self.ctx.conn, task_id))
        return {"action": decision, "task_id": task_id, "sender": str(sender)}

    def poll_once(self, timeout: int | None = None) -> list[dict]:
        if time.time() - self._heard > QUIET_S:
            self.offset, self._heard = 0, time.time()
        updates = self.tx.get_updates(
            self.offset, timeout if timeout is not None else self.cfg.poll_timeout_s)
        out = []
        for u in updates:
            uid = u.get("update_id", 0)
            claimed = self._claim(uid)
            self.offset, self._heard = max(self.offset, uid + 1), time.time()
            if not claimed:
                out.append({"action": "duplicate", "update_id": uid})
                continue
            try:
                out.append(self.handle_update(u))
            except Exception as e:  # noqa: BLE001
                out.append({"action": "error", "error": f"{type(e).__name__}: {e}"})
                if self.allowed(((u.get("message") or u.get("callback_query") or {}).get("from") or {}).get("id", "")):
                    self._trouble(f"A Telegram message was not handled: {_why(e)}. Send it again")
        return out

    def resend_pending(self) -> list[str]:
        asked = []
        for a in self.ctx.pending_approvals():
            if self._chat(a["task_id"]) is None:
                continue
            self._ask(self._owner(a["task_id"]), a["id"])
            asked.append(a["id"])
        return asked

    def resume_decided(self, after_s: float = 0.0) -> None:
        rows = self.ctx.conn.execute(
            "SELECT a.id, a.task_id FROM approvals a JOIN tasks t ON t.id=a.task_id WHERE t.origin=? AND a.consumed_at IS NULL "
            "AND a.status IN ('approved', 'denied') AND a.decided_at<=?", (TELEGRAM, time.time() - after_s)).fetchall()
        fresh = {aid: to_run(self.ctx.conn, tid) for aid, tid in rows if aid not in self._taken}
        for task_id in to_resume(self.ctx.conn, TELEGRAM) if fresh else ():
            if ids := {aid for aid, tid in fresh.items() if tid == task_id}:
                self._taken |= ids
                self._resume.append(task_id)

    def _look(self) -> None:
        self._look_at = time.monotonic() + LOOK_S
        self.resume_decided(ELSEWHERE_S)
        self._unsent.extend(t for t in self._owed() if t not in self._unsendable and t not in self._unsent)

    def _next(self) -> str | None:
        now = time.monotonic()
        for task_id, at in self._later.items():
            if at <= now:
                del self._later[task_id]
                return task_id
        if self._resume:
            return self._resume.popleft()
        return next((t for t in self._waiting() if t not in self._later), None)

    def drain_once(self) -> str | None:
        if self.queued and time.monotonic() >= self._look_at:
            self._look()
        if self._unsent:
            self._tell_owed(task_id := self._unsent.popleft())
            return task_id
        task_id = self._next()
        if task_id is not None:
            try:
                self.run(task_id)
            except Exception:
                self._later[task_id] = time.monotonic() + retries.MAX_WAIT_S
                raise
        return task_id

    def _keep_going(self, stop: threading.Event, what: str, work, idle_s: float, say=None) -> None:
        fails = 0
        while not stop.is_set():
            try:
                pause = 0 if work() else idle_s
                fails = 0
            except Exception as e:  # noqa: BLE001
                fails += 1
                pause = retries.wait_s(min(fails, 6), getattr(e, "after", 0.0))
                if fails == 1:
                    try:
                        why = _why(e)
                        if what.startswith("Telegram is not read") and "Conflict" in why:
                            why += (". A webhook is set for this bot, or another program is reading it. "
                                    "Stop the other program, or remove the webhook with Telegram's deleteWebhook")
                        text = f"{what}: {why}. It is tried again, with growing waits"
                        if say is not None:
                            say(text)
                        self._trouble(text)
                    except Exception:  # noqa: BLE001
                        log.exception(what)
            stop.wait(pause)

    def _skip_old(self) -> None:
        if self.ctx.conn.execute(
                "SELECT 1 FROM channel_updates WHERE channel=? LIMIT 1", (TELEGRAM,)).fetchone():
            return
        updates = self.tx.get_updates(-1, 0)
        if not updates:
            return
        uid = max(int(u.get("update_id") or 0) for u in updates)
        self._claim(uid)
        self.offset, self._heard = max(self.offset, uid + 1), time.time()
        if self._say is not None:
            self._say("Telegram messages from before this bot first started were skipped. "
                "Send a task now if you still want it done.")

    def _poll(self) -> list[dict]:
        if self._skip_unseen:
            self._skip_old()
            self._skip_unseen = False
        return self.poll_once()

    def work_queue(self, stop: threading.Event, idle_s: float = 0.5, say=None) -> None:
        self.queued, self._stop, self._say = True, stop, say
        self.resend_pending()
        self.resume_decided()
        self._unsent.extend(self._owed())

        w = threading.Thread(target=self._keep_going, args=(stop, "The Telegram tasks stopped", self.drain_once, 0.05),
                             name="telegram-queue", daemon=True)
        w.start()
        try:
            self._keep_going(stop, "Telegram is not read", self._poll, idle_s, say)
        except KeyboardInterrupt:
            pass
        finally:
            stop.set()
            w.join(1)
            if w.is_alive():
                if say is not None:
                    say("A task is still working. The bot waits up to a minute for it. "
                        "Ctrl+C again stops at once; the task is taken up again at the next start.")
                try:
                    w.join(60)
                except KeyboardInterrupt:
                    pass

    def serve_forever(self, say=None) -> None:
        self._skip_unseen = True
        self.work_queue(threading.Event(), say=say)


def build(ctx, transport: Transport | None = None) -> TelegramBot:
    cfg = ctx.config.channels.telegram
    if transport is None:
        token = keystore.get(cfg.token_env) or ""
        transport = Quiet(HttpTransport(token), token)
    return TelegramBot(ctx, transport, cfg)
