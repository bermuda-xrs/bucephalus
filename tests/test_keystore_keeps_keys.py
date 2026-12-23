from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from agent import keystore

SRC = str(Path(keystore.__file__).resolve().parents[1])


def test_one_failed_read_of_the_key_file_stops_the_save_and_keeps_every_key(monkeypatch):
    keystore.put("FIRST", "one")
    keystore.put("SECOND", "two")
    before, real, failed = keystore.path().read_bytes(), Path.read_text, []

    def read_text(self, *a, **k):
        if self == keystore.path() and not failed:
            failed.append(self)
            raise PermissionError(13, "in use")
        return real(self, *a, **k)

    monkeypatch.setattr(Path, "read_text", read_text)
    with pytest.raises(keystore.Unreadable, match="nothing was saved"):
        keystore.put("THIRD", "three")
    assert keystore.path().read_bytes() == before
    keystore.put("THIRD", "three")
    assert sorted(keystore.names()) == ["FIRST", "SECOND", "THIRD"]


@pytest.mark.parametrize("text", ["", '{"FIRST": "one", ', "[]"])
@pytest.mark.parametrize("change", [lambda: keystore.put("NEW", "x"), lambda: keystore.remove("FIRST")])
def test_a_damaged_key_file_is_left_as_it_is(text, change):
    keystore.path().write_text(text, encoding="utf-8")
    with pytest.raises(keystore.Unreadable, match="keys.json"):
        change()
    assert keystore.path().read_text(encoding="utf-8") == text


def test_the_message_about_a_damaged_key_file_shows_none_of_it():
    keystore.path().write_text('{"FIRST": "sk-VALUE', encoding="utf-8")
    with pytest.raises(keystore.Unreadable) as e:
        keystore.put("NEW", "x")
    assert "sk-VALUE" not in str(e.value) and e.value.__suppress_context__


def test_two_processes_saving_keys_at_once_lose_none():
    code = ("import sys; sys.path.insert(0, sys.argv[1]); from agent import keystore\n"
            "for i in range(40): keystore.put(f'{sys.argv[2]}_{i}', 'v')")
    running = [subprocess.Popen([sys.executable, "-c", code, SRC, who], stderr=subprocess.PIPE, text=True) for who in "AB"]
    errors = [p.communicate(timeout=120)[1] for p in running]
    assert [p.returncode for p in running] == [0, 0], errors
    assert set(keystore.names()) == {f"{who}_{i}" for who in "AB" for i in range(40)}


def test_the_console_answers_a_damaged_key_file_with_a_reason(ctx):
    from fastapi.testclient import TestClient

    from agent.config import BackendConfig
    from agent.control.server import create_app

    ctx.config.backends["remote"] = BackendConfig(kind="openai", model="m", endpoint="https://x.example/v1",
                                                  api_key_env="REMOTE_KEY")
    app = create_app(ctx)
    api = TestClient(app, base_url="http://127.0.0.1", headers={"Authorization": "Bearer " + app.state.token})
    keystore.path().write_text("damaged", encoding="utf-8")
    for r in (api.put("/keys/REMOTE_KEY", json={"value": "x"}), api.delete("/keys/REMOTE_KEY")):
        assert r.status_code == 409 and "nothing was saved" in r.json()["detail"]


def test_a_github_webhook_whose_secret_cannot_be_saved_is_not_created(ctx):
    from agent.control import webhooks

    keystore.path().write_text("damaged", encoding="utf-8")
    with pytest.raises(webhooks.Refused, match="nothing was saved"):
        webhooks.create(ctx, "repo", "GitHub events", "work", kind="github")
    assert webhooks.listing(ctx) == []
