"""No provider requests. Exercise policy via the real API in a rollback-only local schema."""

import io
import os
from contextlib import contextmanager
from datetime import timedelta

import pytest
from docx import Document
from fastapi import FastAPI
from fastapi.testclient import TestClient
from openpyxl import Workbook
from psycopg import sql
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.cidfonts import UnicodeCIDFont
from reportlab.pdfgen.canvas import Canvas

from knowflow import db, knowledge, parsing
from knowflow.export_policy import eligible

FLASH = "deepseek-flash"
PRO = "deepseek-v4-pro"


def serialize(file):
    data = io.BytesIO()
    file.save(data)
    return data.getvalue()


def data_book():
    book = Workbook()
    bed = book.active
    bed.title = "住宿标准"
    bed.append(["城市", "等级", "住宿上限（元/人/晚）"])
    bed.append(["杭州", "B级", 456])
    bed.append(["上海", "B级", "=C2+1"])
    book.create_sheet("交通标准").append(["高铁", "二等座"])
    book.create_sheet("审批备注").append(["仅供本地查阅"])
    return serialize(book)


def test_parser_boundaries_are_not_derived_from_labels():
    md = "# 同名 / 分类\n" + "甲" * 400 + "\n# 同名 / 分类\n乙"
    rows = parsing.parse_document("样例.md", md.encode())
    assert [r.scope_id for r in rows] == ["section:1", "section:1", "section:3"]
    doc = Document()
    doc.add_heading("章一", level=1)
    doc.add_paragraph("正文")
    doc.add_heading("章二", level=1)
    doc.add_table(rows=1, cols=1).cell(0, 0).text = "表格"
    rows = parsing.parse_document("样例.docx", serialize(doc))
    assert [r.scope_id for r in rows] == [
        "section:1",
        "section:1",
        "section:3",
        "section:3",
    ]


def test_pdf_chapters_can_share_a_page_and_continue_over_pages():
    out = io.BytesIO()
    pdfmetrics.registerFont(UnicodeCIDFont("STSong-Light"))
    pdf = Canvas(out)
    pdf.setFont("STSong-Light", 14)
    pdf.drawString(50, 760, "第一章 差旅")
    pdf.drawString(50, 700, "第二章 备注")
    pdf.showPage()
    pdf.setFont("STSong-Light", 14)
    pdf.drawString(50, 740, "续页")
    pdf.save()
    rows = parsing.parse_document("制度.pdf", out.getvalue())
    assert len(rows) == 3
    assert rows[0].scope_id != rows[1].scope_id == rows[2].scope_id
    assert rows[2].locator == "第 2 页"


@pytest.fixture()
def env(tmp_path, monkeypatch):
    if os.getenv("KF_TEST_DB") != "1":
        pytest.skip("requires isolated local Postgres")
    monkeypatch.setenv("KF_FILES", str(tmp_path))
    monkeypatch.setenv("KF_MODELS", str(tmp_path))
    monkeypatch.setenv("KF_AUDIT_OFF", "0")
    user = {"user_id": "maintainer"}
    with db.db() as c, c.transaction(force_rollback=True):
        assert c.info.host in {"127.0.0.1", "localhost", "::1"}
        schema = sql.Identifier("test_export_" + db.uid().replace("-", ""))
        c.execute(sql.SQL("CREATE SCHEMA {}").format(schema))
        c.execute(sql.SQL("SET LOCAL search_path={}, public").format(schema))
        db.init_core(c)
        knowledge.init_knowledge(c)

        @contextmanager
        def local():
            with c.transaction():
                yield c

        monkeypatch.setattr(knowledge, "db", local)
        app = FastAPI()
        app.include_router(knowledge.router)
        app.dependency_overrides[db.current_user] = lambda: user
        with TestClient(app) as client:
            yield c, client, user


def publish(env, raw, name, doc=None, start=None):
    c, a, _ = env
    data = {"request_id": db.uid()}
    if doc:
        data["document_id"] = doc
    if start:
        data["effective_from"] = start.isoformat()
    up = a.post(
        "/knowledge-bases/travel/documents", data=data, files={"file": (name, raw)}
    )
    assert up.status_code == 202, up.text
    item = up.json()
    assert knowledge.process_one(c)
    job = a.get("/jobs/" + item["job_id"]).json()
    url = "/versions/" + item["version_id"]
    resp = a.post(
        url + "/publish",
        json={
            "request_id": db.uid(),
            "expected_attempt": job["attempt"],
            "expected_revision": job["revision"],
        },
    )
    assert resp.status_code == 200, resp.text
    chunks = a.get(url + "/preview").json()["chunks"]
    return (
        url + "/export-policy",
        [ch["chunk_id"] for ch in chunks],
        item["document_id"],
    )


def decision(*scopes, revision=0, model=FLASH):
    return {
        "request_id": db.uid(),
        "expected_revision": revision,
        "synthetic": True,
        "rules": [
            {
                "scope_id": s.lstrip("!"),
                "model": model,
                "effect": "deny" if s.startswith("!") else "allow",
            }
            for s in scopes
        ],
    }


def test_workbook_denies_unapproved_sheet_formula_and_unauthorized_actor(
    env, monkeypatch
):
    c, a, user = env
    url, ids, _ = publish(env, data_book(), "制度.xlsx")

    def decisions(model=FLASH):
        return [eligible(c, ch, model) for ch in ids]

    scopes = a.get(url).json()["scopes"]
    assert [s["label"] for s in scopes] == [
        "整个版本",
        "住宿标准",
        "交通标准",
        "审批备注",
    ]
    assert scopes[1]["blocked"] == 1
    assert not any(decisions())
    allow = decision("sheet:1")
    user["user_id"] = "employee"
    assert a.get(url).status_code == 404
    assert a.put(url, json=allow).status_code == 404
    user["user_id"] = "maintainer"
    assert a.put(url, json=decision("sheet:4")).status_code == 422
    assert a.put(url, json=decision("sheet:1", "!sheet:1")).status_code == 422
    assert a.put(url, json=dict(allow, synthetic=False)).status_code == 422
    first = a.put(url, json=allow)
    assert first.status_code == 200, first.text
    assert a.put(url, json=allow).json() == first.json()
    assert decisions() == [True, True, False, False, False]
    assert not any(decisions(PRO))
    assert a.put(url, json=decision("version")).status_code == 409
    r = decision("version", "!sheet:3", revision=1, model=PRO)
    assert a.put(url, json=r).status_code == 200
    assert decisions(PRO) == [True, True, False, True, False]
    assert not any(decisions())
    monkeypatch.setenv("KF_AUDIT_OFF", "1")
    assert a.put(url, json=decision("version", revision=2)).status_code == 503
    assert a.get(url).json()["revision"] == 2
    assert a.put(url, json=decision(revision=2)).status_code == 200
    assert not any(decisions(PRO))
    assert c.execute("SELECT count(*) n FROM export_reviews").fetchone()["n"] == 3
    assert c.execute(
        "SELECT 1 FROM emergency_audit WHERE action='revoke' AND replayed_at IS NULL"
    ).fetchone()
    assert db.replay_emergency(c) == 0
    monkeypatch.setenv("KF_AUDIT_OFF", "0")
    assert db.replay_emergency(c) == 1
    assert db.replay_emergency(c) == 0
    assert (
        c.execute(
            "SELECT count(*) n FROM audit_events WHERE action IN ('export_policy','revoke')"
        ).fetchone()["n"]
        == 3
    )


def test_scope_revision_and_replacement_do_not_reactivate_old_approval(env):
    c, a, _ = env
    raw = "# 通用\n出差需提前申请。\n# 备注\n内部信息".encode()
    yesterday = knowledge.today() - timedelta(days=1)
    url, ids, doc = publish(env, raw, "制度.md", start=yesterday)
    assert a.put(url, json=decision("section:1")).status_code == 200
    assert eligible(c, ids[0], FLASH) and not eligible(c, ids[1], FLASH)
    c.execute("UPDATE chunks SET requires_review=true WHERE chunk_id=%s", (ids[0],))
    assert not eligible(c, ids[0], FLASH)
    c.execute("UPDATE chunks SET requires_review=false WHERE chunk_id=%s", (ids[0],))
    new, fresh, _ = publish(env, raw, "制度.md", doc)
    assert not eligible(c, ids[0], FLASH)
    assert not eligible(c, ids[0], FLASH, yesterday)
    assert not eligible(c, fresh[0], FLASH)
    assert a.put(url, json=decision("version", revision=1)).status_code == 409
    assert a.put(new, json=decision("!version", "section:1")).status_code == 200
    assert not eligible(c, fresh[0], FLASH)
    assert a.put(new, json=decision("version", revision=1)).status_code == 200
    assert eligible(c, fresh[0], FLASH)
    c.execute("UPDATE documents SET deleted_at=now() WHERE document_id=%s", (doc,))
    assert not eligible(c, fresh[0], FLASH)
    assert a.get(new).status_code == 404


def test_legacy_metadata_requires_explicit_whole_version_review(env):
    c, a, _ = env
    url, ids, _ = publish(env, "# 旧版\n合成制度".encode(), "制度.md")
    c.execute("UPDATE chunks SET export_scope=NULL,scope_label=NULL")
    assert not eligible(c, ids[0], PRO)
    assert a.get(url).json()["legacy"]
    assert a.put(url, json=decision("section:1", model=PRO)).status_code == 422
    assert a.put(url, json=decision("version", model=PRO)).status_code == 200
    assert eligible(c, ids[0], PRO)
