"""Exercise TTL candidates with disposable records only, never a production sweep."""

import os
import re
from datetime import date
from pathlib import Path

import test_turns
from psycopg import sql

from knowflow import knowledge, retention
from knowflow.db import db

api = test_turns.api


def isolated(c, tmp_path, *, seeding=False):
    schema = c.execute("SELECT current_schema() AS s").fetchone()["s"]
    if (
        not re.fullmatch("test_chat_[0-9a-f]{32}", schema)
        or Path(os.environ["KF_FILES"]).resolve() != tmp_path.resolve()
    ):
        raise RuntimeError("Requires the test_turns disposable fixture")
    if seeding:
        return  # The synthetic ingest fixture needs public.vector.
    # Do not fall back to tables in the public schema.
    c.execute(sql.SQL("SET LOCAL search_path={}").format(sql.Identifier(schema)))


def due(c, scope):
    # All statements come from the same fixed rules used by the preview.
    records = c.execute(retention.INVENTORY[scope][2]).fetchall()
    return [next(iter(item.values())) for item in records]


def test_expired_file_copies_and_failed_imports(api, tmp_path):
    with db() as c:
        isolated(c, tmp_path, seeding=True)
        paths = {}
        for number, days in enumerate((30, 29)):
            doc = knowledge.seed_document(
                c,
                "travel",
                f"历史{number}.md",
                f"合成场地 {number}".encode(),
                "maintainer",
            )
            row = c.execute(
                """UPDATE document_versions SET effective_to=(now() AT TIME ZONE 'Asia/Shanghai')::date-%s
                       WHERE version_id=%s RETURNING storage_key""",
                (days, doc["version_id"]),
            ).fetchone()
            paths[doc["version_id"]] = tmp_path / row["storage_key"]
            queued = knowledge._enqueue(
                c,
                "maintainer",
                "travel",
                f"残留{number}.md",
                f"合成残留 {number}".encode(),
                "残留",
                date(2000, 1, 1),
                None,
            )
            c.execute(
                """UPDATE ingest_jobs SET status='failed', updated_at=now()-%s*interval '1 hour'
                      WHERE job_id=%s""",
                (24 - number, queued["job_id"]),
            )
            row = c.execute(
                "SELECT storage_key FROM document_versions WHERE version_id=%s",
                (queued["version_id"],),
            ).fetchone()
            paths[queued["version_id"]] = tmp_path / row["storage_key"]
        isolated(c, tmp_path)
        failed = due(c, "ingest")
        expired = due(c, "historical_versions")
        assert len(expired) == len(failed) == 1
        versions = c.execute(
            """SELECT v.document_id,v.version_id FROM document_versions v
          JOIN ingest_jobs j USING(version_id) WHERE j.job_id=ANY(%s) OR v.version_id=ANY(%s)""",
            (failed, expired),
        ).fetchall()
        assert len(versions) == 2 and all(path.exists() for path in paths.values())
        selected = {v["version_id"] for v in versions}
        assert selected == set(list(paths)[:2])
        for row in versions:
            # Fixtures deliberately have a single version. Never sweep siblings.
            doc = row["document_id"]
            assert (
                c.execute(
                    "SELECT count(*) n FROM document_versions WHERE document_id=%s",
                    (doc,),
                ).fetchone()["n"]
                == 1
            )
            retention._originals(c, doc, knowledge._file, knowledge._original)
            for fn in (
                retention._derived,
                retention._releases,
                retention._chunks,
                retention._indexes,
                retention._metadata,
            ):
                fn(c, doc)
        assert {v for v, p in paths.items() if not p.exists()} == selected
        for table in ("chunks", "version_releases", "index_builds"):
            check = sql.SQL(
                "SELECT count(*) n FROM {} WHERE version_id=ANY(%s)"
            ).format(sql.Identifier(table))
            assert not c.execute(check, (list(selected),)).fetchone()["n"]


def test_disposable_content_cleanup_and_live_controls(api, tmp_path):
    a, sid = api
    travel = test_turns.ask(
        api, "下周去上海出差，住宿标准是多少，需提前申请吗？请起草申请。"
    )
    assert travel["draft"]["fields"]["limit"]
    report = test_turns.ask(api, "按币种汇总我在2026年一季度的差旅金额")
    assert report["report"]
    with db() as c:
        isolated(c, tmp_path)
        c.execute(
            "UPDATE sessions SET updated_at=now()-interval '30 days' WHERE session_id=%s",
            (sid,),
        )
        c.execute(
            "INSERT INTO sessions(session_id,owner_id,title) VALUES ('new-session','employee','保留对照')"
        )
        c.execute(
            "UPDATE messages SET created_at=now()-interval '30 days' WHERE session_id=%s",
            (sid,),
        )
        c.execute(
            "UPDATE drafts SET edited_at=now()-interval '30 days' WHERE session_id=%s",
            (sid,),
        )
        c.execute(
            "UPDATE turns SET created_at=now()-interval '31 days' WHERE session_id=%s",
            (sid,),
        )
        c.execute("""INSERT INTO audit_events(event_id,action,created_at)
          VALUES ('expired','fixture',now()-interval '90 days'),('live','fixture',now()-interval '89 days')""")
        c.execute(
            """INSERT INTO feedback(feedback_id,actor_id,message_id,rating,correction,created_at)
          VALUES ('expired','employee',%s,'correction','测试反馈',now()-interval '30 days')""",
            (travel["message_id"],),
        )
        for days in (29, 30, 90):
            c.execute(
                """INSERT INTO evaluation_runs(run_id,comparison_id,position,dataset_revision,experiment,variant,
              actor_id,config_snapshot,status,case_count,summary,finished_at)
              VALUES (%s,'synthetic',%s,'kf-core-v1','retrieval','hybrid','evaluator','{}','completed',1,'{}',now()-%s*interval '1 day')""",
                (str(days), days, days),
            )
            c.execute(
                "INSERT INTO case_results VALUES (%s,'test',1,'{}')", (str(days),)
            )
        todo = {key: due(c, key) for key in retention.INVENTORY}
        assert todo["sessions"] == [sid] and todo["summaries"] == [sid]
        assert todo["drafts"] == [travel["draft"]["draft_id"]]
        assert todo["reports"] == [report["report"]["report_id"]]
        assert len(todo["traces"]) == 2
        assert todo["audit"] == todo["feedback"] == ["expired"]
        assert set(todo["snapshots"]) == {"30", "90"} and todo["aggregates"] == ["90"]
        # Purge the test payloads; the remaining metadata is discarded with this schema.
        c.execute("DELETE FROM draft_fields WHERE draft_id=ANY(%s)", (todo["drafts"],))
        c.execute("DELETE FROM drafts WHERE draft_id=ANY(%s)", (todo["drafts"],))
        c.execute(
            "DELETE FROM summaries WHERE session_id=ANY(%s)", (todo["summaries"],)
        )
        c.execute("DELETE FROM feedback WHERE feedback_id=ANY(%s)", (todo["feedback"],))
        c.execute(
            "UPDATE claims SET value='{}' WHERE claim_id=ANY(%s)",
            (todo["reports"],),
        )
        c.execute("DELETE FROM spans WHERE trace_id=ANY(%s)", (todo["traces"],))
        c.execute("DELETE FROM audit_events WHERE event_id=ANY(%s)", (todo["audit"],))
        c.execute("DELETE FROM case_results WHERE run_id=ANY(%s)", (todo["snapshots"],))
        c.execute(
            "DELETE FROM evaluation_runs WHERE run_id=ANY(%s)", (todo["aggregates"],)
        )
        c.execute("DELETE FROM messages WHERE session_id=ANY(%s)", (todo["sessions"],))
        c.execute(
            "UPDATE sessions SET title=NULL WHERE session_id=ANY(%s)",
            (todo["sessions"],),
        )
        assert not c.execute(
            "SELECT 1 FROM messages WHERE session_id=%s", (sid,)
        ).fetchone()
        assert (
            c.execute(
                "SELECT title FROM sessions WHERE session_id='new-session'"
            ).fetchone()["title"]
            == "保留对照"
        )
        assert not c.execute(
            "SELECT 1 FROM claims WHERE value->>'report' IS NOT NULL"
        ).fetchone()
        assert not c.execute("SELECT 1 FROM spans").fetchone()
        assert c.execute(
            "SELECT event_id FROM audit_events WHERE action='fixture'"
        ).fetchall() == [{"event_id": "live"}]
        assert c.execute("SELECT run_id FROM case_results").fetchall() == [
            {"run_id": "29"}
        ]
        assert {
            r["run_id"] for r in c.execute("SELECT run_id FROM evaluation_runs")
        } == {"29", "30"}
        assert not any(
            due(c, key)
            for key in ("summaries", "drafts", "feedback", "aggregates", "audit")
        )
    assert a.get(f"sessions/{sid}/messages").status_code == 404
    assert a.get("drafts/" + travel["draft"]["draft_id"]).status_code == 404
    assert a.get("reports/" + report["report"]["report_id"]).status_code == 404
