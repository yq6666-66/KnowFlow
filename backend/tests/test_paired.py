"""Development fixtures only. No formal pack, key or network access."""

import json
from types import SimpleNamespace

import httpx
import pytest
import test_deepseek_policy

from knowflow import cases, deepseek
from knowflow.cases import paired
from knowflow.db import digest

gateway = test_deepseek_policy.gateway


@pytest.fixture
def pack(tmp_path, monkeypatch):
    pin = "a" * 64
    packet = {
        "manifest_sha256": pin,
        "case_id": "dev_01",
        "task": "合成住宿条件",
        "as_of": "2026-01-01",
        "scoring_turn": 1,
        "evidence": [
            {
                "id": "E1",
                "text": "住宿 B 级每晚 300 元",
                "document": "local-only",
                "locator": "A2",
            }
        ],
        "simulated": [{"name": "get_my_travel_grade", "values": {"grade": "B"}}],
    }
    doc = paired.template([packet], pin)
    doc.update(
        reviewer="fixture",
        authorization_ref="mock",
        expires_at="2030-01-01T00:00:00+00:00",
    )
    dest = tmp_path / "sheet.json"
    monkeypatch.setattr(
        cases,
        "formal",
        SimpleNamespace(verify_packet=lambda folder, pin, p: True),
        raising=False,
    )

    def permit(count=2):
        for i, m in enumerate(deepseek.MODELS):
            doc["cases"]["dev_01"]["models"][m] = i < count
        dest.write_text(json.dumps(doc))
        return paired.Permit(tmp_path, pin, packet, dest, digest(doc))

    return permit


@pytest.mark.parametrize("withdraw", [True, False])
def test_pair_uses_same_projection_or_stops(gateway, monkeypatch, pack, withdraw):
    calls = []

    def fake(body, key):
        assert "local-only" not in str(body) and "dev_01" not in str(body)
        calls.append(body["messages"])
        if withdraw:
            pack(0)
        return httpx.Response(
            200,
            json={
                "model": body["model"],
                "usage": {"prompt_tokens": 200, "completion_tokens": 22},
                "choices": [
                    {
                        "finish_reason": "stop",
                        "message": {
                            "content": json.dumps(
                                {
                                    "generated_text": "300 元",
                                    "citation_ids": ["E1", "E2"],
                                }
                            )
                        },
                    }
                ],
            },
        )

    monkeypatch.setattr(gateway, "_post", fake)
    approved = pack()
    assert paired.pair(approved)["status"] == "ready" and not calls
    result = paired.pair(approved, True)
    if withdraw:
        assert len(calls) == 1 and not result["paired"]
        assert result["attempts"][0]["status"] == "access_changed"
    else:
        assert len(calls) == 2 and calls[0] == calls[1] and result["paired"]
        assert paired.pair(approved, True)["attempts"][0]["status"] == "duplicate"


def test_missing_permission_and_invalid_packet_stay_local(gateway, pack):
    assert paired.pair(pack(1), True)["status"] == "not_approved"
    permit = pack()
    permit.packet["evidence"][0]["text"] = "新内容"
    assert paired.pair(permit, True)["status"] == "local_only"
    permit.packet["evidence"] = []
    assert not paired.pair(permit, True)["attempts"]
