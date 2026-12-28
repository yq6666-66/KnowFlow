"""Persistent turn queue, role leases and publication fence."""

import logging
import time
from datetime import date
from threading import Event

import psycopg
from psycopg.types.json import Jsonb

from . import (
    agents,
    claim_binding,
    deepseek,
    gateway,
    generation,
    lodging,
    planning,
    reviewed,
)
from .db import account, audit, db, digest, scope_revision, uid
from .retrieval import fetch_chunk

wake = Event()
ACTIVE = ("queued", "running", "reviewing")


class Stop(Exception):
    pass


def span(c, t, stage, status, start, detail):
    c.execute(
        "INSERT INTO spans(span_id,trace_id,stage,status,duration_ms,detail) VALUES(%s,%s,%s,%s,%s,%s)",
        (
            uid(),
            t["trace_id"],
            stage,
            status,
            int((time.monotonic() - start) * 1000),
            detail,
        ),
    )


def terminal(c, tid, state):
    c.execute(
        "UPDATE turns SET state=%s,stage=%s WHERE turn_id=%s", (state, state, tid)
    )
    c.execute(
        """UPDATE traces SET status=%s,duration_ms=greatest(0,extract(epoch from (clock_timestamp()-t.created_at))*1000)::int
    FROM turns t WHERE traces.turn_id=t.turn_id AND t.turn_id=%s""",
        (state, tid),
    )
    c.execute(
        "UPDATE agent_tasks SET status=%s WHERE turn_id=%s AND status IN ('queued','running')",
        (state, tid),
    )


def guard(c, t):
    c.execute("SELECT version FROM policy_state WHERE id=1 FOR SHARE")
    row = c.execute(
        "SELECT state,revision,deadline>clock_timestamp() valid FROM turns WHERE turn_id=%s FOR UPDATE",
        (t["turn_id"],),
    ).fetchone()
    if (
        row["state"] not in ACTIVE
        or row["revision"] != t["revision"]
        or not row["valid"]
        or t["scope_revision"] != scope_revision(c)
    ):
        raise Stop


def take():
    with db() as c:
        for old in c.execute(
            """SELECT turn_id FROM turns WHERE state=ANY(%s) AND deadline<=clock_timestamp()
               FOR UPDATE SKIP LOCKED""",
            (list(ACTIVE),),
        ).fetchall():
            terminal(c, old["turn_id"], "failed")
        t = c.execute("""SELECT t.*,s.owner_id,r.params,tr.trace_id FROM turns t JOIN sessions s USING(session_id)
        JOIN turn_revisions r USING(turn_id,revision) JOIN traces tr USING(turn_id)
        WHERE t.state='queued' ORDER BY t.created_at LIMIT 1 FOR UPDATE OF t SKIP LOCKED""").fetchone()
        if t:
            c.execute(
                "UPDATE turns SET state='running',stage='dispatch' WHERE turn_id=%s",
                (t["turn_id"],),
            )
        return t


def start_task(t, role):
    with db() as c:
        guard(c, t)
        tid = t["turn_id"]
        task = uid()
        c.execute(
            "UPDATE turns SET stage=%s,state=%s WHERE turn_id=%s",
            (role, "reviewing" if role == "review" else "running", tid),
        )
        c.execute(
            """INSERT INTO agent_tasks VALUES(%s,%s,%s,%s,'main','running',%s,now()+interval '100 seconds')""",
            (task, tid, t["revision"], role, uid()),
        )
        return task


def complete(c, t, task, role, start, detail, status="completed"):
    guard(c, t)
    if not c.execute(
        """UPDATE agent_tasks SET status=%s WHERE task_id=%s AND turn_id=%s AND status='running'
       AND lease_until>clock_timestamp() RETURNING task_id""",
        (status, task, t["turn_id"]),
    ).fetchone():
        raise Stop
    span(c, t, role, status, start, detail)


def receipt(c, actor, tid, ref):
    r = c.execute(
        """SELECT r.tool,r.receipt_ref,r.created_at,r.result_digest,x.tool_call_id,x.args_digest,
                  x.expires_at>clock_timestamp() fresh
           FROM tool_receipts r JOIN tool_calls x USING(tool_call_id)
           JOIN agent_tasks a ON a.task_id=x.task_id AND a.turn_id=x.turn_id AND a.revision=x.revision
           JOIN turns t ON t.turn_id=x.turn_id AND t.scope_revision=x.scope_revision
           JOIN sessions s ON s.session_id=t.session_id AND s.owner_id=r.subject_id
           WHERE x.turn_id=%s AND r.subject_id=%s AND x.tool_call_id=%s
             AND x.tool=r.tool AND x.status='ok' AND x.receipt_ref=r.receipt_ref
             AND a.role='business' AND a.status='completed'
             AND (x.revision=t.revision OR (t.revision=2 AND x.revision=1 AND EXISTS (
                SELECT 1 FROM reviews WHERE turn_id=t.turn_id AND revision=1 AND status='returned'
             )))""",
        (tid, actor, ref),
    ).fetchone()
    perms = account(c, actor)["permissions"]
    if (
        r
        and r["result_digest"]
        and r["args_digest"]
        and "tools" in perms
        and (r["tool"] != "summarize_travel" or "report" in perms)
    ):
        return r


def _retrieved(c, tid, rev, key, source):
    """A repair may keep a passed field from the first review, never an arbitrary row."""
    return c.execute(
        """SELECT 1 FROM retrieval_hits h JOIN agent_tasks a USING(task_id)
        WHERE a.turn_id=%s AND a.revision=%s AND a.role='retrieval'
          AND a.status='completed' AND h.chunk_id=%s
          AND (%s <> 'limit' OR NOT EXISTS (
              SELECT 1 FROM retrieval_hits r WHERE r.task_id=h.task_id AND r.ranks ? 'conflict'
          ))
        UNION ALL
        SELECT 1 FROM claims cl JOIN review_items i USING(claim_id)
        JOIN reviews v USING(review_id) JOIN claim_sources s USING(claim_id)
        WHERE %s=2 AND cl.turn_id=%s AND cl.revision=1 AND cl.claim_key=%s
          AND v.status='returned' AND i.verdict='pass' AND s.chunk_id=%s LIMIT 1""",
        (tid, rev, source, key, rev, tid, key, source),
    ).fetchone()


def publish(t, p, candidates, pending, task, start, external=None):
    tid, actor, rev = t["turn_id"], t["owner_id"], t["revision"]
    with db() as c:
        c.execute(
            "SELECT session_id FROM sessions WHERE session_id=%s FOR UPDATE",
            (t["session_id"],),
        )
        guard(c, t)
        rid = uid()
        c.execute(
            "INSERT INTO reviews VALUES(%s,%s,%s,%s,'checking')",
            (rid, tid, rev, digest(candidates)),
        )
        passed = {}
        rejected = set()
        original_pending = list(pending)
        for candidate in candidates:
            cid = uid()
            key = candidate["key"]
            source, tool = candidate.get("chunk"), candidate.get("tool")
            live = (
                fetch_chunk(c, actor, source, date.fromisoformat(p["as_of"]))
                if source and _retrieved(c, tid, rev, key, source)
                else None
            )
            record = receipt(c, actor, tid, tool) if tool else None
            selected = t["params"].get("knowledge_base_ids")
            ok = (
                (not live or not selected or live["kb_id"] in selected)
                and (
                    not key.startswith("passage_")
                    or t["params"].get("reviewed_only") is True
                )
                and reviewed.verified(p, candidate, live, record) is True
            )
            value = claim_binding.approved_value(candidate, live, record) if ok else {}
            c.execute(
                "INSERT INTO claims VALUES(%s,%s,%s,%s,%s)",
                (
                    cid,
                    tid,
                    rev,
                    key,
                    Jsonb(value),
                ),
            )
            if live:
                c.execute(
                    "INSERT INTO claim_sources VALUES(%s,%s,%s,NULL,%s)",
                    (uid(), cid, source, live["locator"]),
                )
            if record:
                c.execute(
                    "INSERT INTO claim_sources VALUES(%s,%s,NULL,%s,%s)",
                    (uid(), cid, tool, record["receipt_ref"]),
                )
            c.execute(
                "INSERT INTO review_items VALUES(%s,%s,%s,%s)",
                (
                    rid,
                    cid,
                    "pass" if ok else "reject",
                    "verified" if ok else "unverified",
                ),
            )
            if ok:
                passed[key] = (cid, candidate["text"])
            else:
                rejected.add(key)
                pending.append("部分证据无法复核。")
        if rejected and external:
            # Retain only independently verified claims. Never attach the rejected summary.
            external = None
            pending = ["部分字段未通过审核，已撤下整份模型概述。"]
        if rejected and rev == 1 and not t["params"].get("generation_model"):
            c.execute("UPDATE reviews SET status='returned' WHERE review_id=%s", (rid,))
            complete(
                c, t, task, "review", start, "初审核对未通过，退回一次", "returned"
            )
            c.execute(
                """INSERT INTO turn_revisions SELECT turn_id,2,config_snapshot,params
                FROM turn_revisions WHERE turn_id=%s AND revision=1""",
                (tid,),
            )
            c.execute(
                "UPDATE turns SET revision=2,state='running',stage='revision' WHERE turn_id=%s",
                (tid,),
            )
            return {
                "keys": rejected,
                "retained": [i for i in candidates if i["key"] not in rejected],
                "pending": original_pending,
            }
        c.execute(
            "UPDATE reviews SET status=%s WHERE review_id=%s",
            ("approved" if passed else "withheld", rid),
        )
        complete(c, t, task, "review", start, "逐项核对原文、回执和当前权限")
        pid = None
        if passed:
            pid = uid()
            c.execute(
                "INSERT INTO publications(publication_id,turn_id,revision,review_id) VALUES(%s,%s,%s,%s)",
                (pid, tid, rev, rid),
            )
            for cid, _ in passed.values():
                c.execute("INSERT INTO publication_claims VALUES(%s,%s)", (pid, cid))
            if external:
                c.execute(
                    "INSERT INTO generated_summaries VALUES(%s,%s,%s)",
                    (pid, external["attempt_id"], external["generated_text"]),
                )
            if p["draft"] and passed.keys() & {"notice", "limit"}:
                did = uid()
                c.execute(
                    "INSERT INTO drafts(draft_id,session_id,publication_id) VALUES(%s,%s,%s)",
                    (did, t["session_id"], pid),
                )
                for key in ("city", "departure_date", "purpose", "limit", "notice"):
                    ref, value = passed.get(
                        key, (None, None if key in ("notice", "limit") else p.get(key))
                    )
                    c.execute(
                        "INSERT INTO draft_fields VALUES(%s,%s,%s,%s)",
                        (did, key, value, ref),
                    )
            if p["city"] and ("notice" in passed or "limit" in passed):
                facts = {
                    k: p.get(k)
                    for k in ("city", "departure_date", "draft", "next_week", "nights")
                }
                c.execute(
                    """INSERT INTO summaries VALUES(%s,%s,%s) ON CONFLICT(session_id) DO UPDATE
                    SET turn_id=excluded.turn_id,facts=excluded.facts""",
                    (t["session_id"], tid, Jsonb(facts)),
                )
            elif p["policy"] or p["leave"] or "ticket" in passed:
                c.execute(
                    "DELETE FROM summaries WHERE session_id=%s", (t["session_id"],)
                )
        state = ("partial" if pending else "published") if passed else "sources_only"
        notice = " ".join(pending) or (
            "" if passed else "缺少可核实的结论，请查阅相关原文或补充条件。"
        )
        c.execute(
            """INSERT INTO messages(message_id,session_id,turn_id,origin,text,publication_id)
                    VALUES(%s,%s,%s,'assistant',%s,%s)""",
            (uid(), t["session_id"], tid, notice, pid),
        )
        guard(c, t)
        audit(c, actor, "publication", tid, state)
        terminal(c, tid, state)


def external_candidate(t, task, candidates):
    """Bind each approved document and receipt to this question, without session context."""
    question = t["params"]["plan"]["question"]
    by_key = {x["key"]: x for x in candidates}
    evidence = []
    with db() as c:
        guard(c, t)
        for key, _, text in deepseek.CHAT[question]:
            candidate = by_key.get(key)
            if not candidate or not candidate["chunk"]:
                return {"status": "missing_evidence"}
            evidence.append(
                {
                    "id": f"E{len(evidence) + 1}",
                    "chunk_id": candidate["chunk"],
                    "text": text,
                }
            )
        if question in deepseek.TOOLS:
            key, _, text = deepseek.TOOLS[question]
            item = by_key.get(key)
            if not item or not item["tool"]:
                return {"status": "missing_receipt"}
            proof = item["proof"]
            if question == deepseek.TRAVEL and proof.get("grade") != "B":
                return {"status": "grade_changed"}
            if question == deepseek.LEAVE and (
                proof.get("balance") != 3 or proof.get("unit") != "天"
            ):
                return {"status": "balance_changed"}
            evidence.append(
                {
                    "id": f"E{len(evidence) + 1}",
                    "tool_call_id": item["tool"],
                    "proof_digest": digest(proof),
                    "text": text,
                }
            )
    answer = deepseek.generate(
        actor=t["owner_id"],
        model=t["params"]["generation_model"],
        purpose="chat",
        request_id=t["turn_id"],
        question=question,
        evidence=evidence,
        scope_revision=t["scope_revision"],
        task_id=task,
    )
    if answer["status"] == "ok" and (
        reason := deepseek.rejection_reason(question, answer, evidence)
    ):
        return {"status": reason}
    return answer


def dispatch(t, repair=None):
    p = t["params"]["plan"]
    if repair:
        # Rebuild only rejected fields. All retained claims still undergo live review.
        p = dict(p)
        for k in (
            "notice",
            "limit",
            "grade",
            "grade_rule",
            "policy",
            "leave",
            "report",
            "ticket",
        ):
            if ("balance" if k == "leave" else k) not in repair["keys"]:
                p[k] = False
    task = start_task(t, "retrieval")
    start = time.monotonic()
    hits = agents.retrieve(t, p)
    with db() as c:
        complete(
            c,
            t,
            task,
            "retrieval",
            start,
            "关键词与向量融合 · " + (hits[0]["reranker"] if hits else "无适用片段"),
            "completed" if p["branches"] else "skipped",
        )
        for hit in hits:
            ranks = {
                k: hit[k]
                for k in ("keyword_rank", "vector_rank", "fusion_rank", "final_rank")
            }
            c.execute(
                "INSERT INTO retrieval_hits VALUES(%s,1,%s,%s)",
                (task, hit["chunk_id"], Jsonb(ranks)),
            )
    params = dict(t["params"], plan=p)
    decision = planning.decide({**t, "params": params}, task, hits)
    if repair:
        decision["repair"] = sorted(repair["keys"])
    t["_actions"] = [step["action"] for step in decision["steps"]]
    retrieval_task = task
    with db() as c:
        guard(c, t)
        planning.save(c, t, decision)
        gateway.record_denial(c, t, decision)
    task = start_task(t, "business")
    start = time.monotonic()
    if repair:
        tools = repair["tools"]
        business_detail = "仅复核原有回执，未再次调用工具"
    else:
        tools = agents.execute(t, task, p, hits) if params["demo"] else {}
        business_detail = "无需工具或不在授权范围"
        if tools:
            business_detail = "只读 MCP · " + (
                "回执待核" if any(not v for v in tools.values()) else "已核实回执"
            )
    with db() as c:
        # Retain references to conflicting rows, never publish either amount
        # as the answer. Reading a reference still checks current source ACLs.
        if p.get("limit") and (grade := tools.get("grade")) and grade.get("grade"):
            matches = {}
            for value, _, hit in lodging.quotes(p, hits, grade["grade"]):
                matches.setdefault(value, hit["chunk_id"])
            if len(matches) > 1:
                c.execute(
                    """UPDATE retrieval_hits SET ranks=ranks || '{"conflict":true}'::jsonb
                    WHERE task_id=%s AND chunk_id=ANY(%s)""",
                    (retrieval_task, list(matches.values())),
                )
        complete(
            c,
            t,
            task,
            "business",
            start,
            business_detail,
            "completed" if tools or p["draft"] else "skipped",
        )

    def record(name, status):
        with db() as c:
            guard(c, t)
            span(
                c,
                t,
                "generation",
                status,
                time.monotonic(),
                "本地故障演练 · " + name + " · " + status,
            )

    candidates, pending = generation.generate(params, hits, tools, record)
    if repair:
        candidates = repair["retained"] + [
            item for item in candidates if item["key"] in repair["keys"]
        ]
        if repair["keys"] - {item["key"] for item in candidates}:
            pending.append("部分字段补查后仍缺少依据，已留空。")
        pending = list(dict.fromkeys(repair["pending"] + pending))
        p = t["params"]["plan"]
    order = {s["goal"]: i for i, s in enumerate(decision["steps"])}
    candidates.sort(key=lambda item: order.get(item["key"], len(order)))
    if decision["mode"] == "model":
        clarify = {s["goal"] for s in decision["steps"] if s["action"] == "clarify"}
        if clarify:
            candidates = [item for item in candidates if item["key"] not in clarify]
            pending.extend(
                "请补充条件以便" + planning.LABELS[g] + "。" for g in sorted(clarify)
            )
    external = None
    model = t["params"].get("generation_model")
    local_only = (
        t["params"].get("reviewed_only")
        and candidates
        and all(reviewed.local_only(p, item, hits) for item in candidates)
    )
    if model and local_only:
        with db() as c:
            guard(c, t)
            span(
                c,
                t,
                "generation",
                "skipped",
                time.monotonic(),
                "仅在本机核实所需原文和回执，未外发",
            )
    elif model:
        started = time.monotonic()
        if t["params"].get("reviewed_only") and (candidates or not pending):
            candidates, external = reviewed.compose(t, task, candidates, hits, receipt)
            model = external.get("model", model)
            if external.get("partial"):
                pending.append("部分内容缺少外发许可，仅保留已核准且可核实的结论。")
        else:
            external = (
                external_candidate(t, task, candidates)
                if not pending
                else {"status": "missing_evidence"}
            )
        with db() as c:
            guard(c, t)
            span(
                c,
                t,
                "generation",
                external["status"],
                started,
                "DeepSeek · " + model + " · " + external["status"],
            )
        if external["status"] != "ok":
            candidates = []
            if external["status"] in ("not_approved", "denied"):
                pending = [
                    "当前证据未获该模型的外发许可，或授权已变化。仅展示可查阅的原文。"
                ]
            elif external["status"] in ("conflicting_evidence", "abstained"):
                pending = ["证据不足或条文存在冲突，请对照原文核实。"]
            elif external["status"] == "insufficient_time":
                pending = ["剩余时间不足以核验结果，本次未继续调用模型。请查看原文。"]
            elif not pending:
                pending = ["外部生成未通过核验或服务不可用，仅展示当前获准来源。"]
    task = start_task(t, "review")
    drill = t["params"].get("drill")
    if drill == "review_timeout":
        candidates, pending = [], ["审核不可用，仅展示授权范围内的原文。"]
    if drill == "wrong_row" and t["revision"] == 1:
        for candidate in candidates:
            if candidate["key"] == "limit":
                candidate["chunk"] = next(
                    (
                        r["chunk_id"]
                        for r in hits
                        if agents.table(r, p["city"], "A") is not None
                    ),
                    candidate["chunk"],
                )
    retry = publish(t, p, candidates, pending, task, time.monotonic(), external)
    if retry:
        dispatch({**t, "revision": 2}, {**retry, "tools": tools})


def loop(stop):
    from .gateway import worker_transport

    with worker_transport():
        _consume(stop)


def _consume(stop):
    while not stop.is_set():
        wake.clear()
        t = None
        try:
            t = take()
            if t:
                dispatch(t)
            else:
                wake.wait(0.4)
        except Exception as exc:  # noqa: BLE001 - isolate a failed turn without exposing request text
            if not isinstance(exc, Stop):
                logging.getLogger(__name__).error(
                    "Turn runner: %s at %s", type(exc).__name__, failure_location(exc)
                )
            if t:
                try:
                    with db() as c:
                        state = c.execute(
                            "SELECT state FROM turns WHERE turn_id=%s FOR UPDATE",
                            (t["turn_id"],),
                        ).fetchone()["state"]
                        if state in ACTIVE:
                            terminal(
                                c,
                                t["turn_id"],
                                "blocked" if isinstance(exc, Stop) else "failed",
                            )
                except psycopg.Error:
                    stop.wait(1)
            else:
                stop.wait(2)


def failure_location(exc):
    import traceback

    return [(r.name, r.lineno) for r in traceback.extract_tb(exc.__traceback__)[-4:]]
