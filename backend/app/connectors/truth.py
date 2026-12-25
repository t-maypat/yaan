"""Does Yaan say what the tools say (D154)? "Fixed" in an answer is worth what the last sync was
worth, and a missed change looks exactly like no change: nothing errors, the answer is just old.
So once a day the worker asks each tracker and code host for the state of everything that
changed lately (its lists only: a few calls) and compares it with the graph.

- `compared`: tickets and pull requests the tool changed in the window;
- `missing`: the ones the graph doesn't have (a dead letter, a gap in a sync);
- `differ`: the ones it has in another state: open here, done there.

An item changed within GRACE_MS is left out (the next round brings it), and so is one older than
the tool's retention. A tool that can't be asked is reported, never counted as agreeing. The
result is kept beside the worker's state: `yaan connectors check`, the Admin page, `/metrics` and
the heartbeat's warning read it. Ids only, no titles or words.
"""

import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from app import db, filestate, org, retention
from app.connectors.base import Connector
from app.sentinel import live

DAY_MS = 86_400_000
EVERY_MS = DAY_MS
AFTER_AN_ERROR_MS = 3_600_000  # a tool that couldn't be asked is asked again within the hour
DAYS = 7  # the window of the worker's daily check
GRACE_MS = 15 * 60_000
SHOWN = 50  # ids listed per source; the counts are of all of them
CAP = 200_000
RESULT = "check.json"


@dataclass(frozen=True)
class State:
    """One ticket or pull request as its tool lists it now."""

    ref: str  # as the graph names it: "jira:OPS-101", or a pull request's artifact id
    state: str  # open | done, or open | merged | closed
    created_ms: int
    updated_ms: int


def ours(refs: list[str], graph: str) -> dict[str, str]:
    """What the graph says of each: a ticket by what its tracker last said, a pull request by the
    end of its chain of states."""
    out: dict[str, str] = {}
    prs = [r for r in refs if r.startswith("pr:")]
    for lo in range(0, len(prs), 5000):
        some = prs[lo : lo + 5000]
        rows = db.run("pr_states", {"ids": some, "limit": len(some)}, graph=graph).rows
        out |= {r["id"]: r["status"] if r["status"] in ("merged", "closed") else "open"
                for r in rows}  # fmt: skip
    for tool in sorted({r.partition(":")[0] for r in refs if not r.startswith("pr:")}):
        params = {"prefix": f"{tool}:"}
        for r in db.run_all("tracker_states", params, cap=CAP, graph=graph, timeout_ms=30_000):
            out[r["ticket"]] = "open" if r["status"] == "open" else "done"
    return out


def compare(found: list[State], graph: str, source: str, now_ms: int) -> dict[str, Any]:
    cutoff = retention.cutoff_ms(source) or 0
    due = [s for s in found if s.updated_ms <= now_ms - GRACE_MS and s.created_ms >= cutoff]
    have = ours([s.ref for s in due], graph)
    missing = sorted(s.ref for s in due if s.ref not in have)
    differ = [
        {"id": s.ref, "tool": s.state, "yaan": have[s.ref]}
        for s in sorted(due, key=lambda s: s.ref)
        if s.ref in have and have[s.ref] != s.state
    ]
    return {
        "compared": len(due),
        "agree": len(due) - len(missing) - len(differ),
        "missing": len(missing),
        "differ": len(differ),
        "missing_ids": missing[:SHOWN],
        "differing": differ[:SHOWN],
    }


def check(
    connectors: list[Connector], graph: str, days: float = DAYS, now_ms: int | None = None
) -> dict[str, Any]:
    """Compare every connector that can list its states (`states`) with the graph, and keep the
    result. One that fails is reported with why; the others are still compared."""
    now_ms = now_ms or int(time.time() * 1000)
    since = now_ms - int(days * DAY_MS)
    sources: dict[str, Any] = {}
    for c in connectors:
        if not hasattr(c, "states"):
            continue
        key = getattr(c, "state_key", c.name)
        try:
            sources[key] = compare(c.states(since), graph, c.name, now_ms)
        except Exception as e:  # not asked is not "agrees"
            sources[key] = {"error": f"{type(e).__name__}: {e}"[:300]}
    result = {"at_ms": now_ms, "days": days, "sources": sources}
    filestate.write(path(graph), result)
    return result


def path(graph: str) -> Path:
    return live.live_dir(graph) / RESULT


def last(graph: str) -> dict[str, Any]:
    return filestate.cached(path(graph), {})


def warning(result: dict[str, Any]) -> str | None:
    """One line when something doesn't agree, for the heartbeat and the log."""
    wrong = {
        k: s["missing"] + s["differ"]
        for k, s in (result.get("sources") or {}).items()
        if not s.get("error") and s["missing"] + s["differ"]
    }
    if not wrong:
        return None
    each = ", ".join(f"{n} in {k}" for k, n in sorted(wrong.items()))
    return f"Yaan disagrees with its tools on {each}: `yaan connectors check` lists them"


def run_if_due(
    connectors: list[Connector], graph: str, now_ms: int | None = None
) -> dict[str, Any] | None:
    """The worker's daily turn, in org mode, after a round. Returns the result, or None."""
    if not org.active():
        return None
    now_ms = now_ms or int(time.time() * 1000)
    before = last(graph)
    failed = any(s.get("error") for s in (before.get("sources") or {}).values())
    if now_ms - (before.get("at_ms") or 0) < (AFTER_AN_ERROR_MS if failed else EVERY_MS):
        return None
    return check(connectors, graph, now_ms=now_ms)
