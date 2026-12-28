"""Local failure drills. No network adapter or credential is registered."""

from collections.abc import Callable
from dataclasses import dataclass

from .agents import propose


class Throttled(Exception):
    pass


@dataclass(frozen=True)
class Route:
    name: str
    allowed_fields: frozenset[str]
    call: Callable
    max_cost: int


def select(routes, inputs, limit, record):
    """At most two attempts. A timed-out request keeps its reservation."""
    remaining = limit
    for route in routes[:2]:
        if (
            route.max_cost < 0
            or not inputs.keys() <= route.allowed_fields
            or route.max_cost > remaining
        ):
            record(route.name, "blocked")
            continue
        remaining -= route.max_cost
        try:
            value = route.call(**inputs)
        except (Throttled, TimeoutError) as error:
            record(
                route.name,
                "timeout" if isinstance(error, TimeoutError) else "rate_limited",
            )
            continue
        record(route.name, "completed")
        return value
    return [], ["没有满足授权与预算要求的生成路径，请核对原文。"]


def generate(params, hits, tools, record):
    if not params["demo"]:
        return [], ["生成已关闭，仅展示获准来源。"]
    failure = params.get("drill")
    if failure not in ("timeout", "rate_limit", "restricted_backup", "budget"):
        return propose(
            params["plan"], hits, tools, local_quotes=not params.get("generation_model")
        )

    def primary(**_):
        if failure == "timeout":
            raise TimeoutError
        raise Throttled

    inputs = {"p": params["plan"], "rows": hits, "tools": tools}
    full = frozenset(inputs)
    backup = full - {"tools"} if failure == "restricted_backup" else full
    return select(
        [Route("primary", full, primary, 1), Route("backup", backup, propose, 1)],
        inputs,
        1 if failure == "budget" else 2,
        record,
    )
