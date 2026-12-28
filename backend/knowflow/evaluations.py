"""P06–P09, P11. Local retrieval diagnostics are separate from release certification."""

from __future__ import annotations

import re
from difflib import SequenceMatcher
from typing import Annotated, Literal

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query
from psycopg.types.json import Jsonb
from pydantic import BaseModel, ConfigDict, Field

from .cases import agent_eval, model_eval
from .cases.benchmark import benchmark, resolve_calls
from .cases.runs import enqueue, execute, paired
from .cases.scoring import normalize
from .cases.store import (
    begin,
    evaluator,
    feedback_visible,
    finish,
    init_evaluations,
    invisible,
    lookup_request,
)
from .db import allowed, current_user, db, digest, uid
from .retrieval import fetch_chunk

__all__ = ["init_evaluations", "lookup_request", "router"]
router = APIRouter()


class RequestBody(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")
    request_id: str = Field(min_length=1, max_length=160)


class CreateSet(RequestBody):
    name: str = Field(min_length=1, max_length=80)
    purpose: Literal["development", "regression"] = "development"


class CaseInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")
    question: str = Field(min_length=3, max_length=300)
    evidence: str = Field(min_length=2, max_length=180)
    domain: str = Field(default="合成回归", min_length=1, max_length=32)
    primary_format: Literal["PDF", "Word", "Excel", "Markdown"] | None = None


class Freeze(RequestBody):
    cases: list[CaseInput] = Field(min_length=1, max_length=100)


class Start(RequestBody):
    dataset_revision: str
    experiment: Literal["retrieval", "rerank", "agents", "models", "single"]
    model_case_limit: int = Field(default=3, ge=1, le=model_eval.MAX_CASES, strict=True)
    confirm_external: bool = Field(default=False, strict=True)


class Review(RequestBody):
    expected_review_revision: int = Field(ge=0)
    verdict: Literal["agree", "disagree", "pending"]
    reason: str = Field(min_length=1, max_length=500)


class Feedback(RequestBody):
    rating: Literal["up", "down", "correction"]
    correction: str | None = Field(default=None, max_length=500)


class Decision(RequestBody):
    decision: Literal["adopted", "rejected", "needs_info"]
    reason: str = Field(min_length=1, max_length=500)
    question: str | None = Field(default=None, max_length=300)
    evidence: str | None = Field(default=None, max_length=180)


SessionUser = Annotated[dict, Depends(current_user)]


def _actor(user: SessionUser):
    with db() as conn:
        if not evaluator(conn, user["user_id"]):
            raise HTTPException(403, "需要评测和评测资料读取权限。")
    return user["user_id"]


Actor = Annotated[str, Depends(_actor)]


class Page:
    def __init__(
        self, cursor: int = Query(0, ge=0), limit: int = Query(100, ge=1, le=200)
    ):
        self.offset = cursor
        self.end = cursor + limit

    def __call__(self, items):
        return {
            "items": items[self.offset : self.end],
            "total": len(items),
            "next_cursor": str(self.end) if self.end < len(items) else None,
        }


Paging = Annotated[Page, Depends()]
_PRIVATE = re.compile(
    r"[\w.+-]+@[\w.-]+\.\w+|(?:\d[\s-]?){7,}|https?://\S+|(?:token|密码|身份证|密钥|姓名|手机号|住址)\s*[:：=]?\s*\S+|sk-[\w-]+",
    re.IGNORECASE,
)


def _clean(text):
    return _PRIVATE.sub("【已遮蔽】", text) if text else None


def _synthetic(entries):
    questions = {normalize(c["question"]) for c in benchmark()}
    cases = []
    for i, entry in enumerate(entries, 1):
        question = normalize(entry.question)
        if question in questions:
            raise HTTPException(409, "题目重复或与内置诊断集相同，请改用独立合成情境。")
        if any(
            _PRIVATE.search(x) for x in (entry.question, entry.evidence, entry.domain)
        ):
            raise HTTPException(422, "仅允许脱敏的合成问题和证据。")
        questions.add(question)
        cases.append(
            {
                "case_id": f"REG{i:03d}",
                "domain": entry.domain,
                "primary_format": entry.primary_format,
                "question": entry.question,
                "expected_evidence": [entry.evidence],
                "groups": [
                    {"id": "reference", "alternatives": [[{"terms": [entry.evidence]}]]}
                ],
                "expected_action": "skip",
                "retrieval_eligible": True,
                "answer_eligible": False,
                "scoring_turn": 1,
                "expected_calls": [],
                "expected_facts": [],
            }
        )
    return cases


def _freeze(conn, dataset_id, cases):
    # A new feedback case and a manual freeze must not race each other's check.
    conn.execute("SELECT pg_advisory_xact_lock(735769)")
    is_feedback = (
        conn.execute(
            "SELECT purpose FROM datasets WHERE dataset_id=%s", (dataset_id,)
        ).fetchone()["purpose"]
        == "feedback"
    )
    for row in conn.execute(
        """SELECT v.cases FROM dataset_versions v JOIN datasets d USING(dataset_id)
        WHERE d.dataset_id<>%s AND (%s OR d.purpose='feedback')""",
        (dataset_id, is_feedback),
    ):
        for item in cases:
            if any(_same_case(item, prior) for prior in row["cases"]):
                raise HTTPException(409, "与已冻结案例重复或近似，请复核来源后再处理。")
    current = conn.execute(
        """
        SELECT coalesce(max(version),0) AS latest FROM dataset_versions WHERE dataset_id=%s
    """,
        (dataset_id,),
    ).fetchone()
    revision = uid()
    version = current["latest"] + 1
    conn.execute(
        """
        INSERT INTO dataset_versions(dataset_revision,dataset_id,version,cases,content_digest)
        VALUES (%s,%s,%s,%s,%s)
    """,
        (revision, dataset_id, version, Jsonb(cases), digest(cases)),
    )
    return {
        "dataset_id": dataset_id,
        "dataset_revision": revision,
        "version": version,
        "case_count": len(cases),
    }


def _same_case(item, prior):
    """Flag close rewrites with matching evidence, preserving version differences."""
    left, right = (
        re.sub(r"[^\w.]", "", normalize(case["question"])) for case in (item, prior)
    )
    if left == right:
        return True
    if re.findall(r"\d+(?:\.\d+)?", left) != re.findall(r"\d+(?:\.\d+)?", right):
        return False
    evidence = {normalize(e) for e in item["expected_evidence"]}
    return bool(
        evidence.intersection(normalize(e) for e in prior["expected_evidence"])
    ) and (SequenceMatcher(None, left, right, autojunk=False).ratio() >= 0.8)


@router.get("/datasets")
def datasets(actor: Actor, page: Paging):
    with db() as conn:
        rows = conn.execute("""
            SELECT d.*,v.dataset_revision,coalesce(v.version,0) AS revision_count,
              coalesce(jsonb_array_length(v.cases),0) AS case_count
            FROM datasets d LEFT JOIN LATERAL(
                SELECT * FROM dataset_versions v WHERE v.dataset_id=d.dataset_id
                ORDER BY version DESC LIMIT 1
            ) v ON true ORDER BY d.dataset_id='kf-core' DESC,d.created_at DESC,d.dataset_id
        """).fetchall()
        return page(rows)


@router.post("/datasets", status_code=201)
def create_set(body: CreateSet, actor: Actor):
    with db() as conn:
        if replay := begin(conn, actor, "dataset", "datasets", body):
            return replay
        result = {
            "dataset_id": uid(),
            "name": _clean(body.name),
            "purpose": body.purpose,
        }
        conn.execute(
            "INSERT INTO datasets(dataset_id,name,purpose) VALUES (%s,%s,%s)",
            (result["dataset_id"], result["name"], body.purpose),
        )
        return finish(conn, actor, "dataset", body, result)


@router.get("/datasets/{dataset_id}/versions")
def versions(dataset_id: str, actor: Actor, page: Paging):
    with db() as conn:
        if not conn.execute(
            "SELECT 1 FROM datasets WHERE dataset_id=%s", (dataset_id,)
        ).fetchone():
            invisible()
        rows = conn.execute(
            """
            SELECT *,jsonb_array_length(cases) AS case_count FROM dataset_versions
            WHERE dataset_id=%s ORDER BY version DESC
        """,
            (dataset_id,),
        ).fetchall()
        for row in rows:
            row.update(frozen=True, independent_review="unverified")
        return page(rows)


@router.post("/datasets/{dataset_id}/versions", status_code=201)
def freeze(dataset_id: str, body: Freeze, actor: Actor):
    with db() as conn:
        row = conn.execute(
            "SELECT purpose FROM datasets WHERE dataset_id=%s FOR UPDATE", (dataset_id,)
        ).fetchone()
        if not row:
            invisible()
        if row["purpose"] not in {"development", "regression"}:
            raise HTTPException(409, "内置诊断集和反馈复测集禁止追加或覆盖。")
        if replay := begin(conn, actor, "dataset_version", dataset_id, body):
            return replay
        result = _freeze(conn, dataset_id, _synthetic(body.cases))
        return finish(conn, actor, "dataset_version", body, result)


def _launch(conn, actor, revision, experiment, tasks, *, limit=3, confirmed=False):
    row = conn.execute(
        "SELECT cases,content_digest FROM dataset_versions WHERE dataset_revision=%s",
        (revision,),
    ).fetchone()
    if not row:
        invisible()
    if (
        experiment in {"models", "agents"}
        and digest(row["cases"]) != row["content_digest"]
    ):
        raise HTTPException(409, "冻结题集摘要不一致。")
    result = enqueue(
        conn,
        actor,
        revision,
        experiment,
        row["cases"],
        limit=limit,
        confirmed=confirmed,
    )
    tasks.add_task(execute, result["comparison_id"])
    return result


@router.post("/evaluations/runs", status_code=202)
def start(body: Start, actor: Actor, tasks: BackgroundTasks):
    with db() as conn:
        if replay := begin(conn, actor, "evaluation_run", body.dataset_revision, body):
            return replay
        result = _launch(
            conn,
            actor,
            body.dataset_revision,
            body.experiment,
            tasks,
            limit=body.model_case_limit,
            confirmed=body.confirm_external,
        )
        return finish(conn, actor, "evaluation_run", body, result)


_RUNS = """
    SELECT r.*,d.name AS dataset_name,d.purpose,v.content_digest
    FROM evaluation_runs r JOIN dataset_versions v USING(dataset_revision)
    JOIN datasets d USING(dataset_id) WHERE r.actor_id=%s
"""


def _permitted(conn, actor, row):
    return bool(row) and all(
        allowed(conn, actor, k) for k in row["config_snapshot"]["kb_ids"]
    )


def _run(conn, actor, run_id):
    row = conn.execute(_RUNS + " AND run_id=%s", (actor, run_id)).fetchone()
    if not _permitted(conn, actor, row):
        invisible()
    return row


@router.get("/evaluations/runs")
def runs(
    actor: Actor, page: Paging, status: str | None = None, version_id: str | None = None
):
    with db() as conn:
        rows = conn.execute(
            _RUNS + " ORDER BY r.created_at DESC,r.position DESC,run_id", (actor,)
        ).fetchall()
        return page(
            [
                r
                for r in rows
                if (not status or r["status"] == status)
                and _permitted(conn, actor, r)
                and (
                    not version_id
                    or any(
                        v["version_id"] == version_id
                        for v in r["config_snapshot"]["versions"]
                    )
                )
            ]
        )


@router.get("/evaluations/runs/{run_id}")
def run(run_id: str, actor: Actor):
    with db() as conn:
        return _run(conn, actor, run_id)


@router.get("/evaluations/comparisons/{comparison_id}")
def comparison(comparison_id: str, actor: Actor):
    with db() as conn:
        rows = conn.execute(
            _RUNS + " AND comparison_id=%s ORDER BY position", (actor, comparison_id)
        ).fetchall()
        if not rows or not all(_permitted(conn, actor, r) for r in rows):
            invisible()
        experiment = rows[0]["experiment"]
        result = {
            "comparison_id": comparison_id,
            "experiment": experiment,
            "runs": rows,
            "reason": "当前运行未提供完整可比的对照结果。",
            "paired": None,
        }
        configs = [row["config_snapshot"] for row in rows]
        if any(cfg != configs[0] for cfg in configs[1:]):
            names = {
                "embedding_profile": "向量模型",
                "reranker_profile": "重排模型",
                "generator": "生成模型",
                "model_plan": "模型方案",
                "agent_plan": "角色方案",
                "versions": "资料版本",
                "dataset_revision": "题集版本",
                "scope_revision": "授权版本",
            }
            changes = [
                names.get(key, key)
                for key in sorted(set().union(*configs))
                if any(
                    (key in cfg, cfg.get(key))
                    != (key in configs[0], configs[0].get(key))
                    for cfg in configs[1:]
                )
            ]
            result["reason"] = "、".join(changes) + "不一致，无法将差异归因于单一变量。"
            return result
        if (
            experiment in {"models", "agents"}
            and len(rows) == 2
            and rows[0]["config_snapshot"] == rows[1]["config_snapshot"]
            and (
                plan := rows[0]["config_snapshot"].get(
                    "agent_plan" if experiment == "agents" else "model_plan"
                )
            )
            and all(r["status"] in ("completed", "unverified") for r in rows)
        ):
            samples = [
                [
                    x["result"]
                    for x in conn.execute(
                        "SELECT result FROM case_results WHERE run_id=%s",
                        (r["run_id"],),
                    )
                ]
                for r in rows
            ]
            scorer = agent_eval if experiment == "agents" else model_eval
            stats = scorer.paired(*samples, plan)
            result.update(paired=stats, reason=stats["reason"])
        if experiment in {"retrieval", "rerank"} and all(
            r["status"] == "completed"
            and r["config_snapshot"] == rows[0]["config_snapshot"]
            for r in rows
        ):
            samples = [
                [
                    x["result"]
                    for x in conn.execute(
                        "SELECT result FROM case_results WHERE run_id=%s",
                        (r["run_id"],),
                    ).fetchall()
                ]
                for r in rows[-2:]
            ]
            stats = paired(*samples, rerank=experiment == "rerank")
            if rows[0]["config_snapshot"]["embedding_profile"].startswith("offline-"):
                stats["reason"] = "离线特征向量仅作本地基线，未验证语义向量模型效果。"
            result.update(paired=stats, reason=stats["reason"])
        return result


_CASES = """
    SELECT c.result,c.case_id,coalesce((SELECT max(review_revision) FROM case_reviews rv
       WHERE rv.run_id=c.run_id AND rv.case_id=c.case_id),0) AS review_revision
    FROM case_results c WHERE c.run_id=%s
"""


def _labels(conn, run):
    cases = conn.execute(
        "SELECT cases FROM dataset_versions WHERE dataset_revision=%s",
        (run["dataset_revision"],),
    ).fetchone()["cases"]
    return {c["case_id"]: c for c in cases}


@router.get("/evaluations/runs/{run_id}/cases")
def cases(
    run_id: str,
    actor: Actor,
    page: Paging,
    status: str | None = None,
    domain: str | None = None,
):
    with db() as conn:
        run = _run(conn, actor, run_id)
        labels = _labels(conn, run)
        rows = conn.execute(_CASES + " ORDER BY c.case_id", (run_id,)).fetchall()
        if plan := run["config_snapshot"].get("model_plan"):
            order = {key: i for i, key in enumerate(plan["case_ids"])}
            rows.sort(key=lambda row: order.get(row["case_id"], len(order)))
        items = []
        for row in rows:
            sample = labels[row["case_id"]]
            result = row["result"]
            if (status and result["status"] != status) or (
                domain and sample["domain"] != domain
            ):
                continue
            items.append(
                {
                    **{
                        k: sample[k]
                        for k in ("case_id", "domain", "primary_format", "question")
                    },
                    **{
                        k: result[k]
                        for k in ("status", "recall_at_5", "elapsed_ms", "reason")
                    },
                    "review_revision": row["review_revision"],
                }
            )
        return page(items)


@router.get("/evaluations/runs/{run_id}/cases/{case_id}")
def case_detail(run_id: str, case_id: str, actor: Actor):
    with db() as conn:
        run = _run(conn, actor, run_id)
        row = conn.execute(_CASES + " AND c.case_id=%s", (run_id, case_id)).fetchone()
        if not row:
            invisible()
        item = {
            **_labels(conn, run)[case_id],
            **row["result"],
            "review_revision": row["review_revision"],
        }
        hits = []
        for hit in item["hits"]:
            chunk = fetch_chunk(conn, actor, hit["chunk_id"])
            if (
                chunk is None
                or chunk["build_id"] != hit["build_id"]
                or (
                    hit.get("text_digest")
                    and (
                        chunk["requires_review"]
                        or digest(chunk["text"]) != hit["text_digest"]
                    )
                )
            ):
                hits.append(
                    {
                        "final_rank": hit["final_rank"],
                        "status": "unavailable",
                        "text": "该证据当前不可见。",
                        "locator": None,
                    }
                )
            else:
                hits.append({**chunk, **hit})
        item["hits"] = hits
        if item.get("agent") and any(r.get("status") == "unavailable" for r in hits):
            item.pop("agent")
            item.update(
                status="unverified", reason="原始证据已更改或不可见，隐藏历史候选。"
            )
        if item.get("generation") and any(
            r.get("status") == "unavailable" for r in hits
        ):
            item["generation"].update(generated_text=None, citation_ids=[])
            item.update(
                status="unverified", reason="原始证据已更改或不可见，隐藏历史生成内容。"
            )
        item["expected_mcp_calls"] = resolve_calls(
            item, run["config_snapshot"]["as_of"]
        )
        item.pop("candidate_ids", None)
        item.pop("source_groups", None)
        item["reviews"] = conn.execute(
            """
            SELECT review_revision,verdict,reason,created_at FROM case_reviews
            WHERE run_id=%s AND case_id=%s ORDER BY review_revision
        """,
            (run_id, case_id),
        ).fetchall()
        return item


@router.post("/evaluations/runs/{run_id}/cases/{case_id}/reviews", status_code=201)
def review(run_id: str, case_id: str, body: Review, actor: Actor):
    with db() as conn:
        _run(conn, actor, run_id)
        if replay := begin(conn, actor, "case_review", f"{run_id}/{case_id}", body):
            return replay
        if not conn.execute(
            "SELECT 1 FROM case_results WHERE run_id=%s AND case_id=%s FOR UPDATE",
            (run_id, case_id),
        ).fetchone():
            invisible()
        current = conn.execute(
            _CASES + " AND c.case_id=%s", (run_id, case_id)
        ).fetchone()
        if current["review_revision"] != body.expected_review_revision:
            raise HTTPException(
                409,
                {
                    "current_revision": current["review_revision"],
                    "message": "有新复核，请刷新。",
                },
            )
        result = {
            "review_revision": body.expected_review_revision + 1,
            "verdict": body.verdict,
        }
        conn.execute(
            """
            INSERT INTO case_reviews(run_id,case_id,review_revision,actor_id,verdict,reason)
            VALUES (%s,%s,%s,%s,%s,%s)
        """,
            (
                run_id,
                case_id,
                result["review_revision"],
                actor,
                body.verdict,
                _clean(body.reason),
            ),
        )
        return finish(conn, actor, "case_review", body, result)


@router.post("/messages/{message_id}/feedback", status_code=201)
def submit_feedback(message_id: str, body: Feedback, user: SessionUser):
    actor = user["user_id"]
    with db() as conn:
        if not feedback_visible(conn, actor, message_id):
            invisible()
        if replay := begin(conn, actor, "feedback", message_id, body):
            return replay
        if body.rating == "correction" and not body.correction:
            raise HTTPException(422, "请填写纠错说明。")
        result = {"feedback_id": uid(), "status": "pending"}
        conn.execute(
            """
            INSERT INTO feedback(feedback_id,actor_id,message_id,rating,correction)
            VALUES (%s,%s,%s,%s,%s)
        """,
            (
                result["feedback_id"],
                actor,
                message_id,
                body.rating,
                _clean(body.correction),
            ),
        )
        return finish(conn, actor, "feedback", body, result)


def _feedback(conn, actor, feedback_id=None, status=None):
    rows = conn.execute(
        """
        SELECT f.*,r.new_run_id AS run_id FROM feedback f LEFT JOIN LATERAL(
            SELECT new_run_id FROM retest_links l WHERE l.feedback_id=f.feedback_id
            ORDER BY created_at DESC LIMIT 1
        ) r ON true
        WHERE f.created_at>=now()-interval '30 days'
          AND (%s::text IS NULL OR f.feedback_id=%s)
          AND (%s::text IS NULL OR f.status=%s)
        ORDER BY f.created_at DESC,f.feedback_id
    """
        + (" FOR UPDATE OF f" if feedback_id else ""),
        (feedback_id, feedback_id, status, status),
    ).fetchall()
    items = []
    for row in rows:
        author = row.pop("actor_id")
        if not feedback_visible(conn, author, row["message_id"]):
            continue
        sources = conn.execute(
            """
            SELECT DISTINCT s.chunk_id FROM messages m
              JOIN publication_claims p USING(publication_id)
              JOIN claim_sources s USING(claim_id)
            WHERE m.message_id=%s AND s.chunk_id IS NOT NULL
        """,
            (row["message_id"],),
        ).fetchall()
        if all(fetch_chunk(conn, actor, s["chunk_id"]) is not None for s in sources):
            items.append(row)
    if feedback_id and not items:
        invisible()
    return items


@router.get("/feedback")
def feedback(actor: Actor, page: Paging, status: str | None = None):
    with db() as conn:
        return page(_feedback(conn, actor, status=status))


@router.post("/feedback/{feedback_id}/review")
def decide(feedback_id: str, body: Decision, actor: Actor):
    with db() as conn:
        current = _feedback(conn, actor, feedback_id)[0]
        if replay := begin(conn, actor, "feedback_review", feedback_id, body):
            return replay
        if current["status"] in {"adopted", "rejected"}:
            raise HTTPException(409, "此反馈已完成处理。")
        result = {"feedback_id": feedback_id, "status": body.decision}
        if body.decision == "adopted":
            if len(body.question or "") < 3 or len(body.evidence or "") < 2:
                raise HTTPException(422, "请填写脱敏合成问题和可核对的标准证据短语。")
            entries = [CaseInput(question=body.question, evidence=body.evidence)]
            # Serialize concurrent approvals of different corrections to one answer.
            conn.execute(
                "SELECT message_id FROM messages WHERE message_id=%s FOR UPDATE",
                (current["message_id"],),
            )
            if conn.execute(
                "SELECT 1 FROM feedback WHERE message_id=%s AND status='adopted'",
                (current["message_id"],),
            ).fetchone():
                raise HTTPException(409, "该回答已有采纳记录，请复核同一案例的反馈。")
            dataset_id = uid()
            conn.execute(
                """
                INSERT INTO datasets(dataset_id,name,purpose)
                VALUES (%s,%s,'feedback')
            """,
                (dataset_id, f"隔离复测 · {feedback_id[:8]}"),
            )
            result.update(_freeze(conn, dataset_id, _synthetic(entries)))
        conn.execute(
            """
            INSERT INTO feedback_reviews(review_id,feedback_id,actor_id,decision,reason)
            VALUES (%s,%s,%s,%s,%s)
        """,
            (uid(), feedback_id, actor, body.decision, _clean(body.reason)),
        )
        conn.execute(
            "UPDATE feedback SET status=%s,dataset_revision=%s WHERE feedback_id=%s",
            (body.decision, result.get("dataset_revision"), feedback_id),
        )
        return finish(conn, actor, "feedback_review", body, result)


@router.post("/feedback/{feedback_id}/retests", status_code=202)
def retest(feedback_id: str, body: RequestBody, actor: Actor, tasks: BackgroundTasks):
    with db() as conn:
        current = _feedback(conn, actor, feedback_id)[0]
        if replay := begin(conn, actor, "retest", feedback_id, body):
            return replay
        if current["status"] != "adopted" or not current["dataset_revision"]:
            raise HTTPException(409, "请先采纳反馈并冻结脱敏题目。")
        result = _launch(conn, actor, current["dataset_revision"], "single", tasks)
        conn.execute(
            """
            INSERT INTO retest_links(feedback_id,case_id,original_run_id,new_run_id)
            VALUES (%s,'REG001',%s,%s)
        """,
            (feedback_id, current["run_id"], result["run_id"]),
        )
        return finish(conn, actor, "retest", body, result)
