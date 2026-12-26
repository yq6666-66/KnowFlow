"""No provider traffic. Exercise planning against fresh synthetic data."""

import json
from uuid import uuid4

import httpx
import pytest
import test_reviewed
import test_turns

from knowflow import deepseek, dispatcher, planning
from knowflow.db import db

setup = test_reviewed.setup
api = test_turns.api


@pytest.mark.parametrize(
    "proposal,mode",
    [
        ({"goal": "limit", "action": "grade", "source": "E1"}, "model"),
        ({"goal": "limit", "action": "grade", "source": "E2"}, "local"),
        (
            {"goal": "limit", "action": "grade", "source": "E1", "subject": "manager"},
            "local",
        ),
        ({"goal": "limit", "action": "report", "source": "E1"}, "local"),
        ({"goal": "limit", "action": "clarify", "source": "E1"}, "model"),
    ],
)
def test_planning_is_constrained(setup, monkeypatch, proposal, mode):
    a, vid = setup
    test_reviewed.approve(a, vid, [deepseek.MODELS[0]])
    sid = a.post("sessions", json={}).json()["session_id"]
    calls = []

    def mock(body, key, timeout):
        calls.append(body)
        if len(calls) > 1:
            return test_reviewed.mock(body)
        assert timeout <= 8
        assert body["messages"][0]["content"] == planning.SYSTEM
        assert all(
            s not in str(body)
            for s in ("泉州", "386", "内部", "employee", "chunk_id", "备注")
        )
        return httpx.Response(
            200,
            json={
                "model": body["model"],
                "usage": {"prompt_tokens": 90, "completion_tokens": 42},
                "choices": [
                    {
                        "finish_reason": "stop",
                        "message": {"content": json.dumps({"steps": [proposal]})},
                    }
                ],
            },
        )

    monkeypatch.setattr(deepseek, "_post", mock)
    body = {
        "question": "泉州住两晚最多多少钱？",
        "model_planning": True,
        "request_id": str(uuid4()),
    }
    path = f"sessions/{sid}/messages"
    assert a.post(path, json=body).status_code == 422
    body.update(
        request_id=str(uuid4()), reviewed_only=True, generation_model=deepseek.MODELS[0]
    )
    res = a.post(path, json=body)
    assert res.status_code == 202
    dispatcher.dispatch(dispatcher.take())
    tid = res.json()["turn_id"]
    answer = a.get("turns/" + tid).json()
    trace = a.get("traces/" + answer["trace_id"]).json()
    assert trace["plans"][0]["decision"]["mode"] == mode, trace
    clarified = proposal["action"] == "clarify"
    assert len(calls) == (1 if clarified else 2)
    with db() as c:
        assert c.execute("select count(*) n from tool_calls").fetchone()["n"] == int(
            not clarified
        )
    if clarified:
        assert answer["state"] == "sources_only"
    else:
        assert answer["state"] == "published" and "772" in answer["generated_text"]


def test_independent_policy_and_ticket_survive_rejected_lookup(api):
    result = test_turns.ask(
        api,
        "年假制度需要提前几天申请？同事的年假余额是多少？VPN 客户端 3.0 登录超时如何处理？",
    )
    assert result["state"] == "partial", result
    assert {x["claim_key"] for x in result["claims"]} == {"ticket", "policy"}
    with db() as c:
        assert not c.execute("SELECT 1 FROM tool_calls").fetchone()
