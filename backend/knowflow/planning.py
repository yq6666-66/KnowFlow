"""Constrained proposals. The server derives every capability and binds every receipt."""

from datetime import date

from psycopg.types.json import Jsonb

from . import agents, passages
from .db import account, db, digest
from .export_policy import eligible
from .retrieval import fetch_chunk

VERSION = "flow-plan-v1"
QUESTION = "合成任务规划。按依赖关系排列待办，选择每项所需的证据和动作。"
SYSTEM = (
    '只输出 JSON {"steps":[{"goal":"limit","action":"grade","source":"E1"}]}。'
    "按依赖排序，每个目标恰好一次，只引用同目标的来源编号，不得添加参数。"
    "limit 按本人等级查表，动作 grade。notice、policy、ticket 动作 read。"
    "balance 动作 leave，引用对应的制度依据。不能确定的目标用 clarify。禁止添加写操作。"
)
LABELS = {
    "limit": "核对本人住宿限额",
    "notice": "核对出差申请时限",
    "policy": "核对年假制度",
    "balance": "查询本人年假余额",
    "ticket": "查询匹配版本历史工单",
    "grade": "查询本人等级",
    "grade_rule": "核对本人等级适用条款",
    "report": "按期间汇总本人差旅",
    "excerpt": "检索可见资料",
}
ACTIONS = {
    "grade_rule": "grade",
    "limit": "grade",
    "grade": "grade",
    "balance": "leave",
    "report": "report",
}


def goals(p):
    active = [key for key in ("notice", "limit", "policy", "grade", "report") if p[key]]
    if p.get("grade_rule"):
        active.append("grade_rule")
    if p["leave"]:
        active.append("balance")
    if p.get("ticket"):
        active.append("ticket")
    return active or ["excerpt"]


def _matches(field, p, hit):
    if hit["requires_review"] or hit["kb_id"] == "eval":
        return False
    if field == "limit":
        return agents.table(hit, p["city"]) is not None
    if field in ("policy", "notice", "balance"):
        return bool(agents._clause("policy" if field == "balance" else field, hit))
    return field == "ticket" and agents._ticket_matches(p["question"], hit)


def local(p, hits, perms):
    result = []
    for key in goals(p):
        action = ACTIONS.get(key, "read")
        if key == "limit" and not agents.limit_needs_grade(p, hits):
            action = "clarify"
        if key == "grade_rule" and not any(passages.graded(p, r) for r in hits):
            action = "clarify"
        if action in ACTIONS.values():
            if (
                p["other"]
                or "tools" not in perms
                or (key == "report" and "report" not in perms)
            ):
                action = "deny"
            elif key == "report" and not p["quarter"]:
                action = "clarify"
        result.append({"goal": key, "action": action})
    return result


def options(p, steps, hits):
    if (
        p["other"]
        or len(steps) > 5
        or any(s["action"] in ("deny", "clarify") for s in steps)
    ):
        return []
    rows = []
    for step in steps:
        field = step["goal"]
        hit = next((h for h in hits if _matches(field, p, h)), None)
        if not hit:
            return []
        rows.append(
            {
                "id": f"E{len(rows) + 1}",
                "text": field + " · " + LABELS[field],
                "chunk_id": hit["chunk_id"],
                "hash": digest(hit["text"]),
            }
        )
    return rows


def authorized(c, actor, model, task, request, evidence):
    row = c.execute(
        """SELECT t.turn_id,r.params FROM agent_tasks a JOIN turns t USING(turn_id,revision)
        JOIN turn_revisions r USING(turn_id,revision) JOIN sessions s USING(session_id)
        WHERE a.task_id=%s AND a.role='retrieval' AND a.status='completed' AND s.owner_id=%s
        AND t.revision=1 AND t.state='running' AND a.lease_until>clock_timestamp()
        AND t.deadline>clock_timestamp() AND t.scope_revision=(SELECT version FROM policy_state WHERE id=1)""",
        (task, actor),
    ).fetchone()
    if not row or request != row["turn_id"] + ":plan":
        return False
    params = row["params"]
    if not (
        params.get("model_planning")
        and params.get("reviewed_only")
        and params.get("generation_model") == model
    ):
        return False
    p = params["plan"]
    day = date.fromisoformat(p["as_of"])
    matches = []
    for e in evidence:
        cid = e.get("chunk_id")
        if (
            not cid
            or not c.execute(
                "SELECT 1 FROM retrieval_hits WHERE task_id=%s AND chunk_id=%s",
                (task, cid),
            ).fetchone()
        ):
            return False
        live = fetch_chunk(c, actor, cid, day)
        if not live or not eligible(c, cid, model, day) or not eligible(c, cid, model):
            return False
        matches.append(live)
    steps = local(p, matches, account(c, actor)["permissions"])
    return options(p, steps, matches) == evidence


def validate(steps, proposed):
    if not isinstance(proposed, list) or len(proposed) != len(steps):
        return None
    allowed = {s["goal"]: (s["action"], f"E{i}") for i, s in enumerate(steps, 1)}
    result = []
    for item in proposed:
        if not isinstance(item, dict) or set(item) != {"goal", "action", "source"}:
            return None
        if not all(isinstance(v, str) for v in item.values()):
            return None
        goal, action = item["goal"], item["action"]
        expected = allowed.pop(goal, None)
        if (
            not expected
            or item["source"] != expected[1]
            or action not in (expected[0], "clarify")
        ):
            return None
        result.append({"goal": goal, "action": action})
    return result


def decide(t, task, hits):
    from . import deepseek

    params = t["params"]
    p = params["plan"]
    model = params.get("generation_model")
    with db() as c:
        steps = local(p, hits, account(c, t["owner_id"])["permissions"])
    result = {"mode": "local", "steps": steps}
    if not (
        params.get("model_planning")
        and t["revision"] == 1
        and model
        and params.get("reviewed_only")
    ):
        return result
    evidence = options(p, steps, hits)
    if not evidence:
        return dict(result, reason="local_only")
    reply = deepseek.generate(
        actor=t["owner_id"],
        model=model,
        purpose="chat",
        task_id=task,
        scope_revision=t["scope_revision"],
        request_id=t["turn_id"] + ":plan",
        question=QUESTION,
        evidence=evidence,
    )
    accepted = validate(steps, reply.get("steps")) if reply["status"] == "ok" else None
    if not accepted:
        return dict(
            result,
            reason=reply["status"] if reply["status"] != "ok" else "invalid_plan",
        )
    return {"mode": "model", "steps": accepted}


def save(c, t, decision):
    c.execute(
        """INSERT INTO field_plans(turn_id,revision,decision) VALUES (%s,%s,%s)""",
        (t["turn_id"], t["revision"], Jsonb(decision)),
    )
