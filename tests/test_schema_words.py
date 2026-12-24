from __future__ import annotations

import json
import time

import pytest

from agent.assure import schema as S
from agent.assure.verifiers import ExpectedValueVerifier, JsonSchemaVerifier
from agent.kernel.tasks import create_task
from agent.kernel.types import Budget, TaskContract


def _of(**words):
    return {"type": "object", "required": ["v"], "properties": {"v": words}}


def _check(schema, value):
    return JsonSchemaVerifier().check(json.dumps({"v": value}), TaskContract(goal="g", output_schema=schema))


@pytest.mark.parametrize("words,good,bad", [
    ({"minimum": 3}, 3, 2), ({"maximum": 3}, 3, 4), ({"exclusiveMinimum": 3}, 4, 3), ({"exclusiveMaximum": 3}, 2, 3),
    ({"multipleOf": 0.1}, 0.3, 0.35), ({"minLength": 2}, "ab", "a"), ({"maxLength": 2}, "ab", "abc"),
    ({"pattern": "^a+$"}, "aa", "ab"), ({"pattern": "^[a-z]+$"}, "abc", "abc\n!!"), ({"const": 1}, 1, True),
    ({"enum": ["a"]}, "a", "b"), ({"minItems": 1}, [1], []), ({"maxItems": 1}, [1], [1, 2]),
    ({"uniqueItems": True}, [1, True, "1"], [1, 1.0]), ({"uniqueItems": True}, [{"a": 1}, {"a": 2}], [{"a": 1}, {"a": 1}]),
    ({"items": {"minimum": 0}}, [0, 1], [0, -1]), ({"required": ["a"]}, {"a": 1}, {}),
    ({"properties": {"a": {}}, "additionalProperties": False}, {"a": 1}, {"b": 1}),
    ({"additionalProperties": {"type": "string"}}, {"b": "x"}, {"b": 1}),
    ({"minProperties": 1}, {"a": 1}, {}), ({"maxProperties": 1}, {"a": 1}, {"a": 1, "b": 1}),
    ({"anyOf": [{"type": "string"}, {"minimum": 5}]}, 6, 4), ({"allOf": [{"minimum": 1}, {"maximum": 2}]}, 2, 3),
    ({"oneOf": [{"minimum": 1}, {"minimum": 5}]}, 2, 6), ({"not": {"type": "string"}}, 1, "x"),
    ({"format": "date"}, "2026-12-24", "24/12/2026"), ({"format": "ipv4"}, "10.0.0.1", "10.0.0"),
], ids=str)
def test_the_common_words_are_checked(words, good, bad):
    assert _check(_of(**words), good).passed
    r = _check(_of(**words), bad)
    assert not r.passed and "$.v" in r.observation, r.observation


BAD = [({"minimun": 3}, "minimun"), ({"$ref": "#/$defs/x"}, "$ref"), ({"type": "int"}, "int"), ({"pattern": "("}, "pattern"),
       ({"format": "postcode"}, "postcode"), ({"minimum": "3"}, "minimum"), ({"items": {"maximun": 1}}, "maximun"),
       ({"properties": {"a": {"constt": 1}}}, "constt"), ({"anyOf": [{"xor": 1}]}, "xor"), ({"required": "a"}, "required"),
       ({"additionalProperties": 3}, "additionalProperties"), ({"multipleOf": 0}, "multipleOf")]


@pytest.mark.parametrize("words,named", BAD, ids=str)
@pytest.mark.parametrize("criterion", ["json_schema", "expected_value"])
def test_a_task_with_a_schema_word_nobody_checks_is_refused(ctx, words, named, criterion):
    n = ctx.conn.execute("SELECT count(*) FROM tasks").fetchone()[0]
    with pytest.raises(ValueError, match="output_schema") as e:
        create_task(ctx.conn, ctx.log, TaskContract(goal="g", success_criterion=criterion, output_schema=_of(**words)),
                    Budget(usd=1, seconds=60))
    assert named in str(e.value)
    assert ctx.conn.execute("SELECT count(*) FROM tasks").fetchone()[0] == n


@pytest.mark.parametrize("v", [JsonSchemaVerifier(), ExpectedValueVerifier()])
def test_an_older_task_with_such_a_word_fails_with_the_word_named(v):
    c = TaskContract(goal="g", output_schema={**_of(minimun=3), "x-expected": {"v": 1}})
    r = v.check('{"v": 1}', c)
    assert not r.passed and "minimun" in r.observation


def test_notes_names_and_our_own_words_are_no_problem():
    assert S.problems({"title": "t", "description": "d", "x-tier": "hard", "x-expected": {"minimun": 1}, "type": "object",
                       "properties": {"minimun": {"default": 1, "examples": [2]}, "pattern": True}}) == []


def test_a_slow_pattern_is_stopped_and_fails(monkeypatch):
    from agent.execute.tools import files

    monkeypatch.setattr(files, "GREP_SECONDS", 1)
    t0 = time.monotonic()
    r = _check(_of(pattern="^(a+)+$"), "a" * 60 + "!")
    assert not r.passed and "too long" in r.observation and time.monotonic() - t0 < 20


def test_the_console_answers_a_bad_schema_with_the_reason(ctx):
    from fastapi.testclient import TestClient

    from agent.control.server import create_app

    app = create_app(ctx)
    c = TestClient(app, base_url="http://127.0.0.1", headers={"Authorization": f"Bearer {app.state.token}"})
    r = c.post("/tasks", json={"goal": "g", "success_criterion": "json_schema", "output_schema": _of(minimun=1)})
    assert r.status_code == 400 and "minimun" in r.text


def test_a_saved_suite_task_and_a_delegated_task_are_refused_too(ctx, task):
    from agent.delegate.contracts import SubtaskPlan, may_delegate
    from agent.userdata.store import SuiteTask, validate_task

    t = SuiteTask(task_key="k", goal="g", success_criterion="json_schema", output_schema=_of(minimun=1))
    assert any("minimun" in p for p in validate_task(t))
    ok, why = may_delegate(ctx, task, SubtaskPlan("g", output_schema=_of(minimun=1), success_criterion="json_schema",
                                                  budget=Budget(usd=1, seconds=60), planned=True))
    assert not ok and "minimun" in why
