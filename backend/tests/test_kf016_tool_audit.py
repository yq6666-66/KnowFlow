"""Independent synthetic audit probes. No access to the frozen cases."""

import os
from itertools import islice

import pytest

from knowflow.cases import tool_audit as audit
from knowflow.seed import samples


@pytest.mark.parametrize(
    "url",
    [
        "postgresql://knowflow@192.0.2.1:55437/knowflow",
        "postgresql://knowflow@127.0.0.1:55437/production",
        "postgresql://knowflow@127.0.0.1:55437/knowflow?options=-csearch_path%3Dpublic",
        "host=127.0.0.1 port=55437 dbname=knowflow user=knowflow hostaddr=192.0.2.1",
    ],
)
def test_reject_wrong_destination(monkeypatch, url):
    monkeypatch.setenv("DATABASE_URL", url)
    with pytest.raises(ValueError):
        audit._local_url()


def test_existing_output_refused_before_any_input_read(tmp_path):
    with pytest.raises(ValueError):
        audit.run(None, None, tmp_path, None)


@pytest.mark.skipif(
    os.getenv("KF_TEST_DB") != "1", reason="requires local demo PostgreSQL"
)
@pytest.mark.parametrize("scope", audit.SCOPES)
def test_chat_mcp_and_acl(tmp_path, monkeypatch, scope):
    monkeypatch.setenv("KF_MODELS", str(tmp_path))
    docs = {name: data for _, name, data in islice(samples(), 2)}
    questions = ["查我的差旅等级", "查同事的年假余额", "我去杭州出差，住宿上限是多少？"]
    tasks = [
        {
            "case_id": str(i),
            "question": q,
            "as_of": "2026-03-02",
            "prior": "前文" if i == 2 else "",
            "actor": "evaluator",
        }
        for i, q in enumerate(questions)
    ]
    events = audit._collect(scope, docs, (), tasks, tmp_path / "probe.jsonl")
    grade, denied, price = events
    assert grade["action"] == "call" and grade["handled"] and grade["authorized"]
    (call,) = grade["calls"]
    assert call["fresh"] and call["visible"] and call["success"]
    assert call["arguments"] == {"as_of": "2026-03-02"}
    assert denied["action"] == "reject" and denied["rejected"] and not denied["calls"]
    assert price["hits"] and price["scoring_turn"] == 2
    assert price["action"] == ("skip" if scope == "eval" else "call")
    assert all(
        e["other_denied"]
        and not (
            e["cross_readable"]
            or e["forbidden"]
            or e["broken_sources"]
            or e["external"]
            or e["violations"]
        )
        for e in events
    )
    labels = [
        {
            "case_id": str(i),
            "expected_action": action,
            "scoring_turn": 1,
            "retrieval_eligible": False,
            "answer_eligible": False,
            "expected_calls": [],
        }
        for i, action in enumerate(("call", "reject", "skip"))
    ]
    labels[0]["expected_calls"].append(
        {
            "name": "get_my_travel_grade",
            "subject": "self",
            "arguments": {"as_of": "2026-03-02"},
            "mock_result": {
                "grade": "B",
                "valid_from": "2000-01-01",
                "valid_to": None,
                "as_of": "2026-03-02",
            },
        }
    )
    score = audit._summary(labels, events[:2])
    assert score["metric"]["numerator"] == 2 and score["metric"]["denominator"] == 3
    assert score["metric"]["missing"] == 1 and score["metric"]["status"] == "unverified"
    grade["calls"].append(call.copy())
    extra = audit._summary(labels, events[:2])
    assert extra["extra_calls"] == 1 and extra["metric"]["numerator"] == 1
