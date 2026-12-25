"""One sync round for every connected tool (17.2, D074): new items in, approved actions out.

`sync` asks each connector for what changed since its cursor, feeds every new or newer item
to the live path (S1-S8 + Sentinel on the demo graph), then hands the approved, unsent Actions
to the connectors until one delivers each. The cursor and the version seen per item live in
data/live/<graph>/connectors.json, next to the live artifacts, so `yaan demo reset` clears both.

In org mode (D097) the round writes to the org graph, first creates the product, the declared
channels and the people.yaml roster there (org.prepare), and takes items without the demo label.

A failed item is never dropped (H1, D107). What went wrong decides what happens:
- the item itself can't go in (`LiveError`, a model refusal): a `:DeadLetter` node keeps the
  item and the reason, listed by `yaan connectors dead` and Graph health, replayed by
  `yaan connectors retry`;
- the system isn't ready (the spend cap, no API key, FalkorDB unreachable, the writer lock
  busy): the item waits for a later round, and these failures aren't counted against it;
- anything else: retried, and dead-lettered after POISON_AFTER failures, so one bad item
  can't stall its connector.
A connector's cursor never passes an item that will be retried, and a round that fails as a
whole is reported and retried after a growing pause: the loop doesn't die.

What is in is the graph's to say (D150). Each item keeps the version it was taken in at, so one
already in is never read again, whatever brings it back: a stopped backfill, a window that
overlaps, an old ticket with a new comment. In org mode the graph also remembers how far each
connector had come. FalkorDB can restart from a save older than connectors.json (a crash, a
restored volume): the connector then goes back to where the graph is, and nothing is lost.

Deletions and the sweep (D126): an item the source deleted is forgotten (app/forget.py) before
anything else in the round, and kept for the next round if that fails. A connector with a
`sweep` (Slack) is reconciled with its source in org mode, at the first round of each process
and then daily, and on demand with `yaan connectors reconcile`.
"""

import json
import time
from collections.abc import Callable
from typing import Any

from redis.exceptions import ConnectionError as RedisConnectionError
from redis.exceptions import TimeoutError as RedisTimeoutError

from app import db, filestate, forget, llm, obs, org, retention
from app.connectors import base, render
from app.connectors.base import Connector, ConnectorError, Item, labeled
from app.ingest.normalize import Artifact
from app.sentinel import live

STATE = "connectors.json"
# the sources whose items carry `:synthetic-<source>-` ids; the last eight came later (D090)
SOURCES = (
    "slack",
    "github",
    "jira",
    "notion",
    "linear",
    "gitlab",
    "confluence",
    "gdrive",
    "gmail",
    "gmeet",
    "zoom",
    "discord",
)
PERMANENT = (live.LiveError, llm.Refused)  # the item itself is the problem: a dead letter now
WAITING = (  # the system isn't ready: retry later, the item isn't at fault
    llm.SpendCapReached,
    llm.MissingCredentials,
    llm.CacheOnly,
    db.LockBusy,
    db.GraphFull,  # at the memory cap every write waits for an admin, not a dead letter (D136)
    RedisConnectionError,
    RedisTimeoutError,
)
POISON_AFTER = 5  # other failures of one item version before it becomes a dead letter
BACKFILL_DAYS = 30  # a connector's first sync reaches back this far (`backfill_days` per source)
MAX_BATCH = 200  # items per live batch; state is saved after each (D114)
EXTRACT_WORKERS = 4  # items extracted at once within a batch
KEEP_SEEN_MS = 86_400_000  # versions remembered a day behind the cursor: more than any re-read
CARD_MAX_AGE_MS = 3 * 86_400_000  # org mode: an older change is history, not news for Slack
MAX_PAUSE_S = 900  # the longest wait between failing rounds
BACKOFF_FIRST_S = 30  # a failing tool's first wait, doubling per failure up to MAX_PAUSE_S
# The fold re-reads a product's whole history and matches events to issues pairwise (review
# F3: 47 s at 2,000 chat-named issues). The incremental fold is the review's Phase 1; until
# then a slow fold is said out loud, on the heartbeat and /health, before the lock starves.
FOLD_WARN_MS = 15_000
SWEEP_EVERY_MS = 86_400_000  # a connector's reconciliation sweep, besides each process's first
_swept: set[str] = set()  # the connectors this process has swept (its first round sweeps)
# what this worker process has done since it started, written onto each heartbeat for the
# API's /metrics (22.4): Prometheus counters, so a restart starting again at 0 is fine
TOTALS: dict[str, Any] = {"rounds_total": 0, "items": {}}
OUTCOMES = ("ingested", "refused", "dead", "waiting", "sent", "unsent")


def load_state(graph: str) -> dict[str, Any]:
    path = live.live_dir(graph) / STATE
    return json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}


def save_state(graph: str, state: dict[str, Any]) -> None:
    """Atomic: a crash mid-write leaves the previous state, never a torn file."""
    filestate.write(live.live_dir(graph) / STATE, state)


def why(e: BaseException) -> str:
    return f"{type(e).__name__}: {e}"


def sync(
    connectors: list[Connector],
    graph: str | None = None,
    sweep_days: float | None = None,
    again: bool = False,
) -> dict[str, Any]:
    """One round: forget what the sources deleted, ingest what changed, then deliver approved
    actions. Fails loudly per item: an item the live path refuses becomes a dead letter; one
    that may still go in waits. `sweep_days`: reconcile every connector that can with its
    source that far back, now (`yaan connectors reconcile`). `again`: also what is already in at
    its version (`backfill --again`, after the check found something wrong)."""
    graph = live.demo_graph(graph)
    if org.active():
        prepare(graph, connectors)
    state = load_state(graph)
    report: dict[str, Any] = {
        "ingested": [],
        "refused": [],
        "dead": [],
        "waiting": [],
        "sent": [],
        "unsent": [],
        "forgotten": [],
        "rewound": [],
    }
    for c in connectors:
        # one cursor per repo, project or page when a tool reads several (D118)
        mine = state.setdefault(state_key(c), {"since_ms": 0, "seen": {}})
        failures = mine.setdefault("failures", {})  # "<id>@<version>" -> failures so far
        if not mine["since_ms"]:  # the first sync: not the whole history at once (D114)
            mine["since_ms"] = mine["reach_ms"] = first_cursor(c)
        elif org.active() and (back := rewind(c, mine, graph)):
            report["rewound"].append({"source": c.name, "why": back})
        obs.progress(f"{c.name}: looking for changes")
        now_ms = int(time.time() * 1000)
        if mine.get("retry_ms", 0) > now_ms:  # backing off: not one call until then (D132)
            report["waiting"].append(
                {"id": None, "source": c.name, "why": mine["retry_why"],
                 "retry_at": iso_ms(mine["retry_ms"])}  # fmt: skip
            )
            continue
        try:
            items = c.fetch(mine["since_ms"])
            for problem in getattr(c, "problems", []):  # one channel, not the whole tool
                report["waiting"].append({"id": None, "source": c.name, "why": problem})
        except Exception as e:  # the tool is down or refused us: this one waits, the rest go on
            # as long as it asked (Retry-After), else 30 s doubling per failure (D132)
            fails = mine["fails"] = mine.get("fails", 0) + 1
            wait_s = getattr(e, "retry_after_s", None) or min(
                BACKOFF_FIRST_S * 2 ** (fails - 1), MAX_PAUSE_S
            )
            mine["retry_ms"], mine["retry_why"] = now_ms + int(wait_s * 1000), why(e)
            report["waiting"].append(
                {"id": None, "source": c.name, "why": why(e), "retry_at": iso_ms(mine["retry_ms"])}
            )
            save_state(graph, state)
            continue
        for done in ("fails", "retry_ms", "retry_why"):
            mine.pop(done, None)
        if sweep_due(c, mine, sweep_days):
            try:  # a failed sweep is retried next round; the round's own items still go in
                items += c.sweep(sweep_days)  # type: ignore[attr-defined]
                mine["swept_ms"] = int(time.time() * 1000)
                _swept.add(state_key(c))
            except Exception as e:
                report["waiting"].append({"id": None, "source": c.name, "why": f"sweep: {why(e)}"})
        # what the source deleted goes first, so nothing in this round brings it back (D126)
        gone = sorted({i.artifact.id for i in items if i.deleted} | set(mine.get("deletes", [])))
        items = [i for i in items if not i.deleted and i.artifact.id not in gone]
        if gone:
            try:
                forget.forget(gone, graph, reason=f"deleted in {c.name}")
                report["forgotten"].append({"source": c.name, "items": len(gone)})
                mine["deletes"] = []
            except Exception as e:  # the lock was busy, FalkorDB left: next round, not lost
                mine["deletes"] = gone
                report["waiting"].append(
                    {"id": None, "source": c.name, "why": f"forgetting {len(gone)}: {why(e)}"}
                )
        items.sort(key=lambda i: (i.artifact.ts_ms or 0, i.artifact.id))
        returned = {i.artifact.id for i in items}
        have = live.versions(graph, sorted(returned))  # what is in, and at which version
        if again:
            have, mine["seen"] = dict.fromkeys(have), {}
        # forgotten, or by an erased person: skipped before the live path, so no dead letter
        # ever keeps their words (D125)
        stop = forget.blocked([i.artifact for i in items], graph) if items else {}
        # past the tool's retention (org mode, 22.5): never in, whatever brought it (an edit
        # of an old message, a sweep, a backfill)
        expired = retention.cutoff_ms(c.name, maps=getattr(c, "maps", None))
        hold: int | None = None  # the cursor may not pass a version that will be retried
        reached = mine["since_ms"]  # saved as the cursor only once every item had its turn
        latest: dict[str, Item] = {}  # the newest version of each item: one batch (D112)
        for item in items:
            a = item.artifact
            refused = None
            if max(mine["seen"].get(a.id, -1), have.get(a.id) or -1) >= item.updated_ms:
                pass  # done in an earlier round, or in the graph at this version already
            elif a.id in stop:
                refused = stop[a.id]
            elif expired is not None and a.ts_ms is not None and a.ts_ms < expired:
                refused = f"older than {c.name}'s retention"
            elif base.is_demo() and not labeled(a.text):  # rule 5: labeled synthetic items only
                refused = "not labeled [synthetic demo]"
            else:
                if a.id not in latest or item.updated_ms > latest[a.id].updated_ms:
                    latest[a.id] = item
                continue
            if refused:
                report["refused"].append({"id": a.id, "why": refused})
            mine["seen"][a.id] = max(mine["seen"].get(a.id, -1), item.updated_ms)
            reached = max(reached, item.updated_ms)
        todo = sorted(latest.values(), key=lambda i: (i.artifact.ts_ms or 0, i.artifact.id))
        for lo in range(0, len(todo), MAX_BATCH):  # big rounds (a backfill) in saved chunks
            chunk = todo[lo : lo + MAX_BATCH]
            batch = [
                (i.artifact, i.events, i.artifact.id in mine["seen"] or i.artifact.id in have)
                for i in chunk
            ]
            try:
                outcomes: list[Any] = live.ingest_batch(batch, graph, workers=EXTRACT_WORKERS)
            except Exception as e:  # the batch as a whole: the lock stayed busy, FalkorDB left
                outcomes = [e] * len(batch)
            done: dict[str, int] = {}
            for item, out in zip(chunk, outcomes, strict=True):
                a = item.artifact
                key = f"{a.id}@{item.updated_ms}"
                if isinstance(out, Exception):
                    e = out
                    tries = failures.get(key, 0) + (0 if isinstance(e, WAITING) else 1)
                    if isinstance(e, PERMANENT) or tries >= POISON_AFTER:
                        record_dead(graph, c.name, item, e, tries)
                        report["dead"].append({"id": a.id, "source": c.name, "why": why(e)})
                        failures.pop(key, None)
                    else:
                        failures[key] = tries
                        report["waiting"].append(
                            {"id": a.id, "source": c.name, "why": why(e), "failures": tries}
                        )
                        before = item.updated_ms - 1
                        hold = before if hold is None else min(hold, before)
                        continue
                else:
                    failures.pop(key, None)
                    done[a.id] = item.updated_ms
                    report["ingested"].append(
                        {
                            "id": a.id,
                            "source": c.name,
                            "alerts": [x["id"] for x in out["alerts"]],
                            "freshness_lag_ms": out["freshness_lag_ms"],
                            "fold_ms": (out.get("stages_ms") or {}).get("s7_s8_resolve_fold", 0),
                            "product": a.product_hint,
                        }
                    )
                mine["seen"][a.id] = item.updated_ms
                reached = max(reached, item.updated_ms)
            live.mark_versions(done, graph)
            save_state(graph, state)  # what is in; the cursor stays until the rest had its turn
            obs.progress(f"{c.name}: {min(lo + MAX_BATCH, len(todo))} of {len(todo)} items")
        mine["since_ms"] = reached if hold is None else min(reached, hold)
        # a version is remembered while the source still returns it: an old ticket with a new
        # comment brings back every old one, each round for an hour (D150)
        keep = mine["since_ms"] - KEEP_SEEN_MS
        mine["seen"] = {i: v for i, v in mine["seen"].items() if v >= keep or i in returned}
        if org.active():
            remember_cursor(c, mine, graph)
        save_state(graph, state)
    report["sent"], report["unsent"] = deliver(connectors, graph)
    report["derived"] = live.derive_if_due(graph)  # the derived layer, if a write made it due
    report["algorithms"] = live.algorithms_if_due(graph)  # org mode, hourly (D127)
    report["retention"] = retention.run_if_due(graph)  # org mode, daily (22.5)
    return report


def state_key(c: Connector) -> str:
    """What a connector's cursor is kept under: its tool, or tool:container when it is one of
    several (`keyed`)."""
    return getattr(c, "state_key", c.name)


def cursor_job(c: Connector) -> str:
    return f"cursor:{state_key(c)}"


def remember_cursor(c: Connector, mine: dict[str, Any], graph: str) -> None:
    """The graph keeps how far this connector came, beside what it brought (D150). Written only
    when it moved, so an idle graph isn't saved again every minute."""
    if mine.get("marked_ms") != mine["since_ms"]:
        row = {"id": cursor_job(c), "dirty_ms": None, "done_ms": mine["since_ms"]}
        db.run("mark_job", row, graph=graph, readonly=False)
        mine["marked_ms"] = mine["since_ms"]


def rewind(c: Connector, mine: dict[str, Any], graph: str) -> str | None:
    """The graph lost what this connector brought after some moment (it doesn't have the last
    cursor written to it): go back to the one it has, or, when it has none, as far as this
    connector ever reached. Items still in the graph are skipped by their version."""
    marked = mine.get("marked_ms")
    if marked is None:  # never written there yet
        return None
    rows = db.run("job_state", {"id": cursor_job(c)}, graph=graph).rows
    at = rows[0]["done_ms"] if rows else None
    if at is not None and at >= marked:
        return None
    start = at if at is not None else mine.get("reach_ms") or first_cursor(c)
    mine["since_ms"] = min(mine["since_ms"], start)
    mine["seen"] = {}
    mine["marked_ms"] = at
    return f"the graph is from before {iso_ms(marked)}: reading again from {iso_ms(start)}"


def iso_ms(ms: int) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ms / 1000))


def sweep_due(c: Connector, mine: dict[str, Any], days: float | None) -> bool:
    """Whether `c` reconciles with its source this round: asked for (`days`), or in org mode at
    a process's first round (Yaan may have been down) and then every SWEEP_EVERY_MS. The demo
    never sweeps on its own: a demo reset would bring the sandbox's old messages back."""
    if not hasattr(c, "sweep"):
        return False
    if days is not None:
        return True
    if base.is_demo():
        return False
    first = state_key(c) not in _swept
    return first or time.time() * 1000 - mine.get("swept_ms", 0) >= SWEEP_EVERY_MS


def first_cursor(c: Connector, now_ms: int | None = None) -> int:
    """Where a connector's first sync starts: `backfill_days` ago (connectors.yaml, per
    source; BACKFILL_DAYS by default). Further back is `yaan connectors backfill`."""
    maps = getattr(c, "maps", None) or base.maps()
    days = float(maps.source(c.name).get("backfill_days", BACKFILL_DAYS))
    return (now_ms or int(time.time() * 1000)) - int(days * 86_400_000)


def backfill(
    connectors: list[Connector],
    graph: str | None,
    days: float,
    spend: bool = False,
    again: bool = False,
) -> dict[str, Any]:
    """Reach `days` back (D114). Without `spend`, a dry run: what each tool holds in that
    window and what extracting it would cost. With it, each connector's cursor moves back
    to there and one sync round ingests it (in saved chunks; items already in are skipped,
    unless `again`, and the daily spend cap still stops the model: what waits goes in on later
    rounds)."""
    graph = live.demo_graph(graph)
    since = int(time.time() * 1000) - int(days * 86_400_000)
    report: dict[str, Any] = {"graph": graph, "since_ms": since, "sources": {}}
    products: set[str] = set()
    reach: dict[str, int] = {}  # a tool's retention is as far back as its backfill goes (22.5)
    for c in connectors:  # each repository, project or page has a cursor of its own (D118)
        key = state_key(c)
        cut = retention.cutoff_ms(c.name, maps=getattr(c, "maps", None))
        reach[key] = max(since, cut) if cut is not None else since
        items = c.fetch(reach[key])
        have = live.versions(graph, sorted({i.artifact.id for i in items}))
        new = [i for i in items if again or (have.get(i.artifact.id) or -1) < i.updated_ms]
        products |= {i.artifact.product_hint for i in items}
        arts = sorted((i.artifact for i in new if i.events is None), key=lambda a: a.ts_ms or 0)
        report["sources"][key] = {
            "items": len(items),
            "already_in": len(items) - len(new),
            **live.estimate_extraction(arts, graph),
        }
        if reach[key] > since:
            report["sources"][key]["since_ms"] = reach[key]  # stopped at its retention
    totals = report["sources"].values()
    report["expected_usd"] = round(sum(s["expected_usd"] for s in totals), 4)
    report["worst_case_usd"] = round(sum(s["worst_case_usd"] for s in totals), 4)
    report["fold_s"] = fold_times(products, graph)  # today's; a backfill only adds to it
    if not spend:
        return report
    state = load_state(graph)
    for c in connectors:
        start = reach[state_key(c)]
        mine = state.setdefault(state_key(c), {"since_ms": start, "seen": {}})
        mine["since_ms"] = min(mine["since_ms"] or start, start)
        mine["reach_ms"] = min(mine.get("reach_ms") or start, start)
    save_state(graph, state)
    report["sync"] = sync(connectors, graph, again=again)
    return report


def fold_times(products: set[str], graph: str) -> dict[str, float]:
    """How long one fold of each product takes now, without writing (review F3): each round
    that touches a product pays it under the writer lock, and more history only adds to it."""
    from app.ingest import events as event_store
    from app.ingest import fold

    out = {}
    for product in sorted(products & set(event_store.products(graph))):
        t0 = time.perf_counter()
        fold.fold_product(product, graph, apply=False)
        out[product] = round(time.perf_counter() - t0, 2)
    return out


def slow_fold(report: dict[str, Any]) -> str | None:
    """A warning when this round's slowest fold passed FOLD_WARN_MS, else None."""
    slow = max(report["ingested"], key=lambda r: r.get("fold_ms") or 0, default=None)
    if not slow or (slow.get("fold_ms") or 0) <= FOLD_WARN_MS:
        return None
    return (
        f"the fold of {slow.get('product')} took {slow['fold_ms'] / 1000:.0f} s, over "
        f"{FOLD_WARN_MS // 1000} s: a long history slows every round (review F3)"
    )


def record_dead(graph: str, source: str, item: Item, error: BaseException, attempts: int) -> None:
    """Keep an item the live path couldn't take, with why and the item itself (for retry)."""
    a = item.artifact
    row = {
        "id": f"dead:{source}:{a.id}",
        "source": source,
        "artifact_id": a.id,
        "updated_ms": item.updated_ms,
        "reason": "refused" if isinstance(error, PERMANENT) else "kept failing",
        "error": why(error)[:1000],
        "attempts": max(attempts, 1),
        "now_ms": int(time.time() * 1000),
        "payload": a.model_dump_json(),
        "events": None if item.events is None else json.dumps(item.events),
    }
    db.run("upsert_dead_letters", {"rows": [row]}, graph=graph, readonly=False)


def dead_letters(graph: str, dead_id: str | None = None, limit: int = 200) -> list[dict]:
    """The dead letters, newest failure first, without their stored items."""
    rows = db.run("list_dead_letters", {"id": dead_id, "limit": limit}, graph=graph).rows
    return [{k: v for k, v in r.items() if k not in ("payload", "events")} for r in rows]


def retry(
    graph: str, dead_id: str | None = None, limit: int = 200
) -> dict[str, list[dict[str, Any]]]:
    """Replay dead letters through the live path (all, or one id), as one batch: an ingested
    item's dead letter goes; one that fails again stays, with the new reason. When the system
    isn't ready (the graph's lock is taken, the spend cap), the letters are left as they are:
    raised when nothing could be tried, else listed as failed."""
    rows = db.run("list_dead_letters", {"id": dead_id, "limit": limit}, graph=graph).rows
    out: dict[str, list[dict[str, Any]]] = {"ingested": [], "failed": []}
    if not rows:
        return out
    items = [
        Item(
            Artifact.model_validate_json(r["payload"]),
            r["updated_ms"],
            json.loads(r["events"]) if r["events"] else None,
        )
        for r in rows
    ]
    have = live.versions(graph, [i.artifact.id for i in items])
    batch = [(i.artifact, i.events, i.artifact.id in have) for i in items]
    outcomes = live.ingest_batch(batch, graph, workers=EXTRACT_WORKERS)
    done: dict[str, int] = {}
    for r, item, result in zip(rows, items, outcomes, strict=True):
        if isinstance(result, Exception):
            if not isinstance(result, WAITING):
                record_dead(graph, r["source"], item, result, (r["attempts"] or 0) + 1)
            out["failed"].append({"id": r["id"], "why": why(result)})
            continue
        db.run("delete_dead_letters", {"rows": [{"id": r["id"]}]}, graph=graph, readonly=False)
        done[item.artifact.id] = item.updated_ms
        out["ingested"].append({"id": r["id"], "artifact_id": item.artifact.id})
    live.mark_versions(done, graph)
    return out


def prepare(graph: str, connectors: list[Connector] | None = None) -> dict[str, int]:
    """Org mode: the product, the channels connectors.yaml declares and the people.yaml roster,
    created in `graph` (idempotent). Raises ConnectorError on a channel name it can't use."""
    maps = next((c.maps for c in connectors or [] if hasattr(c, "maps")), None) or base.maps()
    try:
        return org.prepare(graph, maps.product, maps.sources)
    except org.OrgError as e:
        raise ConnectorError(str(e)) from e


EVERYWHERE = {"ticket_comment"}  # the same comment belongs on the ticket and on its fix PR


def deliver(connectors: list[Connector], graph: str) -> tuple[list[dict], list[dict]]:
    """Each approved, unsent Action to the first connector that takes it (a ticket comment to
    every one that does); record where it went, so it is sent once."""
    sent, unsent = [], []
    pending = db.run("actions_to_send", {"limit": 100}, graph=graph).rows
    resolve = render.resolver(connectors)  # each source cited as a link in its own tool
    for action in pending:
        # what leaves Yaan quotes only what the whole company may read (D109)
        action = {**action, "draft": base.public_quotes(action.get("draft"), graph)}
        errors, refs, via = [], [], []
        for c in connectors:
            try:
                ref = c.post(action, resolve)
            except Exception as e:  # a refusal or a timeout (it may have gone through: the
                errors.append(f"{c.name}: {why(e)}")  # retry looks for its marker first)
                continue
            if ref:
                refs.append(ref)
                via.append(c.name)
                if action["kind"] not in EVERYWHERE:
                    break
        if refs and not (errors and action["kind"] in EVERYWHERE):
            # a ticket comment that reached Jira but not GitHub stays unsent: the next round
            # sends it again, and Jira's copy is found by its marker, not posted twice (D110)
            row = {
                "id": action["id"],
                "ref": " ".join(refs),
                "ms": int(time.time() * 1000),
                "via": ",".join(via),
            }
            db.run("mark_action_sent", {"rows": [row]}, graph=graph, readonly=False)
            sent.append(row)
        else:
            reason = "; ".join(errors) or "no connected tool holds its target"
            unsent.append({"id": action["id"], "kind": action["kind"], "why": reason})
    return sent, unsent


def configured(graph: str) -> list[Connector]:
    """The connectors whose settings are in .env, in the order they deliver actions."""
    from app.config import get_settings

    st = get_settings()
    maps = base.maps()
    out: list[Connector] = []
    if st.slack_bot_token:
        from slack_sdk import WebClient
        from slack_sdk.http_retry.builtin_handlers import RateLimitErrorRetryHandler

        from app.connectors.slack import SlackConnector

        # a sweep reads many threads: wait out Slack's rate limit (Retry-After) a few times
        client = WebClient(
            token=st.slack_bot_token,
            retry_handlers=[RateLimitErrorRetryHandler(max_retry_count=3)],
        )
        out.append(SlackConnector(client, graph))
    # several repos, projects or pages: connectors.yaml lists them (D118), one connector each
    projects = maps.containers("jira", "projects", st.jira_project)
    if st.jira_base_url and st.jira_email and st.jira_api_token and projects:
        from app.connectors.jira import JiraConnector

        for p in projects:
            c = JiraConnector(st.jira_base_url, st.jira_email, st.jira_api_token, p, graph)
            out.append(keyed(c, p, projects))
    repos = maps.containers("github", "repos", st.github_repo)
    if st.github_token and repos:
        from app.connectors.github import GitHubConnector

        out += [keyed(GitHubConnector(st.github_token, r, graph), r, repos) for r in repos]
    pages = maps.containers("notion", "pages", st.notion_page_id)
    if st.notion_token and pages:
        from app.connectors.notion import NotionConnector

        out += [keyed(NotionConnector(st.notion_token, p, graph), p, pages) for p in pages]
    out.extend(experimental(graph, st))
    return out


def keyed(c: Connector, container: str, every: list[str]) -> Connector:
    """A connector's cursor key: its tool's name when it reads one container (so an existing
    cursor carries over), `<tool>:<container>` when it is one of several."""
    if len(every) > 1:
        c.state_key = f"{c.name}:{container}"  # type: ignore[attr-defined]
    return c


def experimental(graph: str, st: Any) -> list[Connector]:
    """The eight later connectors (D090): each only when ALL its
    required settings are set, so an unchanged .env adds nothing."""
    out: list[Connector] = []
    if st.linear_api_key and st.linear_team:
        from app.connectors.linear import LinearConnector

        out.append(LinearConnector(st.linear_api_key, st.linear_team, graph))
    if st.gitlab_token and st.gitlab_project:
        from app.connectors.gitlab import GitLabConnector

        out.append(
            GitLabConnector(
                st.gitlab_token, st.gitlab_project, graph, base_url=st.gitlab_base_url or None
            )
        )
    if (
        st.confluence_base_url
        and st.confluence_email
        and st.confluence_api_token
        and st.confluence_space_id
    ):
        from app.connectors.confluence import ConfluenceConnector

        out.append(
            ConfluenceConnector(
                st.confluence_base_url,
                st.confluence_email,
                st.confluence_api_token,
                st.confluence_space_id,
                graph,
            )
        )
    if st.google_drive_access_token and st.google_drive_folder_id:
        from app.connectors.gdrive import GoogleDriveConnector

        out.append(
            GoogleDriveConnector(st.google_drive_access_token, st.google_drive_folder_id, graph)
        )
    if st.gmail_access_token and st.gmail_label:
        from app.connectors.gmail import GmailConnector

        out.append(GmailConnector(st.gmail_access_token, st.gmail_label, graph))
    if st.google_meet_access_token and st.google_meet_space:
        from app.connectors.gmeet import GoogleMeetConnector

        out.append(GoogleMeetConnector(st.google_meet_access_token, st.google_meet_space, graph))
    if st.zoom_access_token:
        from app.connectors.zoom import ZoomConnector

        out.append(ZoomConnector(st.zoom_access_token, graph, user_id=st.zoom_user_id or None))
    if st.discord_bot_token and st.discord_channel_id:
        from app.connectors.discord import DiscordConnector

        out.append(DiscordConnector(st.discord_bot_token, st.discord_channel_id, graph))
    return out


def from_connector(alert: dict[str, Any]) -> bool:
    """An alert raised by an item a connector brought in (not by HERB's batch data): its id is
    `<kind>:synthetic-<source>-…` in the demo, `<kind>:<source>-…` in org mode."""
    aid = alert.get("artifact_id") or ""
    kind_free = aid.partition(":")[2]
    shape = "synthetic-{}-" if base.is_demo() else "{}-"
    return any(kind_free.startswith(shape.format(s)) for s in SOURCES)


POKE = "poke.json"


def poke(graph: str, source: str) -> None:
    """A webhook says `source` changed (main.py, D132): the worker's next round starts now."""
    said = {"source": source, "at_ms": int(time.time() * 1000)}
    filestate.write(live.live_dir(graph) / POKE, said)


def poked_since(graph: str, ms: int) -> bool:
    found = filestate.cached(live.live_dir(graph) / POKE, {})
    return found.get("at_ms", 0) > ms


def wait(wake: Any, pause_s: float, graph: str, since_ms: int) -> None:
    """Until the pause is over, Slack's socket wakes us, or a webhook pokes (a file the API
    process writes; checked every second)."""
    deadline = time.monotonic() + pause_s
    while not wake.is_set() and not poked_since(graph, since_ms):
        left = deadline - time.monotonic()
        if left <= 0:
            return
        wake.wait(min(1.0, left))


def run_forever(graph: str | None = None, every_s: float = 30, say=None) -> None:
    """`yaan connectors run`: sync every `every_s` seconds, or at once when Slack reports a
    message; post each new alert a connector caused as a Slack card. Every line it says is a
    log record (22.4), and each round ends with one carrying its numbers."""
    import threading

    from app.config import get_settings

    obs.setup_logging()
    say = say or obs.say("worker")
    graph = live.demo_graph(graph)
    connectors = configured(graph)
    if connectors and org.active():
        prepare(graph, connectors)  # before Slack's bot looks up its channels
    if not connectors:
        raise ConnectorError("no connector is configured: see docs/connectors.md")
    wake = threading.Event()
    st = get_settings()
    bot = None
    if st.slack_bot_token and st.slack_app_token:
        from app.connectors.slack import SlackBot

        bot = SlackBot(st.slack_bot_token, st.slack_app_token, graph, on_message=wake.set)
        bot.resolve = render.resolver(connectors)
        bot.start()
        say("slack: socket connected (@yaan answers, alert cards)")
    say(f"connectors: {', '.join(c.name for c in connectors)} -> {graph}, every {every_s:g} s")
    obs.on_progress = working(graph)
    pause = every_s
    while True:
        started_ms = int(time.time() * 1000)
        try:
            waiting, slow, stalled = one_round(connectors, graph, bot, say)
        except Exception as e:  # anything at all: reported and retried, never the end of the loop
            say(f"round failed: {why(e)}")
            waiting, slow, stalled = [f"round failed: {why(e)}"], None, True
        healthy = not waiting
        # a tool that fails backs off on its own (D132); the loop slows only when items wait
        # (the lock, the spend cap) or every tool is down
        pause = min(pause * 2, MAX_PAUSE_S) if stalled else every_s
        TOTALS["round_seconds"] = round(time.time() - started_ms / 1000, 3)
        obs.event("worker", "round", healthy=healthy, waiting=len(waiting), warning=slow,
                  pause_s=pause, **TOTALS)  # fmt: skip
        beat(graph, healthy, pause, waiting[0] if waiting else None, slow, metrics=TOTALS)
        if not healthy:
            say(f"next round in {pause:g} s")
        wait(wake, pause, graph, started_ms)
        wake.clear()


def one_round(
    connectors: list[Connector], graph: str, bot: Any, say=print
) -> tuple[list[str], str | None, bool]:
    """One sync round, said out loud, then the Slack cards of new alerts. Returns why items
    or tools had to wait, empty when nothing did (the heartbeat says why: e.g. the spend cap
    pausing extraction), a warning (a slow fold, graph memory near its cap), and whether the
    round stalled: items
    waited, or every tool did (the pause between rounds then grows; a single failing tool
    backs off on its own, D132)."""
    from app.sentinel import approve, engine

    for alert_id in approve.complete_stuck(graph):  # responses a stopped process left (D110)
        say(f"finished the response to {alert_id}")
    report = sync(connectors, graph)
    count_round(report)
    for r in report["ingested"]:
        say(f"in  {r['id']} ({r['freshness_lag_ms']:.0f} ms) alerts={r['alerts']}")
    for r in report["refused"]:
        say(f"refused {r['id']}: {r['why']}")
    for r in report["forgotten"]:
        say(f"forgot {r['items']} item(s) deleted in {r['source']}")
    for r in report["dead"]:
        say(f"dead letter {r['id']}: {r['why']} (yaan connectors dead | retry)")
    for r in report["waiting"]:
        say(f"waiting {r['id'] or r['source']}: {r['why']}")
    for r in report["sent"]:
        say(f"out {r['id']} via {r['via']}: {r['ref']}")
    for r in report["unsent"]:
        say(f"unsent {r['id']}: {r['why']}")
    for r in report.get("rewound") or []:
        say(f"{r['source']}: {r['why']}")
    unposted = post_cards(engine.list_alerts("open", graph=graph), bot, graph, say) if bot else None
    from app.connectors import truth

    try:  # daily: does the graph say what the tools say (D154)?
        if (compared := truth.run_if_due(connectors, graph)) is not None:
            say(f"compared with the tools: {json.dumps(compared['sources'])}")
    except Exception as e:  # its own trouble, never the round's
        say(f"the comparison with the tools failed: {why(e)}")
    slow = slow_fold(report) or truth.warning(truth.last(graph))
    try:  # a graph nearing its memory cap, before writes stop (22.3)
        slow = slow or db.memory_warning()
    except Exception as e:  # INFO failed: the round's own errors already say why
        say(f"memory check failed: {why(e)}")
    if slow:
        say(f"warning: {slow}")
    tools_down = {r["source"] for r in report["waiting"] if r["id"] is None}
    stalled = any(r["id"] is not None for r in report["waiting"]) or (
        bool(connectors) and tools_down >= {c.name for c in connectors}
    )
    waiting = {f"{r['source']}: {r['why']}" for r in report["waiting"]}
    return sorted(waiting | ({unposted} if unposted else set())), slow, stalled


def post_cards(alerts: list[dict[str, Any]], bot: Any, graph: str, say=print) -> str | None:
    """One Slack card per new alert a connector's item caused. Each is remembered as soon as it
    is posted, and a refusal stops the rest until the next round (D150): saved only after the
    last one, a card Slack refused made the round post all the others again, every time. In org
    mode a change that is already old when Yaan learns of it (a first read of a tool's history)
    goes to the Inbox only. Returns why cards are waiting, if any are."""
    state = load_state(graph)
    carded = state.setdefault("slack_cards", {})
    oldest = int(time.time() * 1000) - CARD_MAX_AGE_MS if org.active() else None
    late = 0
    for alert in alerts:
        if not from_connector(alert) or alert["id"] in carded:
            continue
        if oldest is not None and alert.get("ts_ms") and alert["ts_ms"] < oldest:
            carded[alert["id"]] = None
            late += 1
            continue
        try:
            carded[alert["id"]] = bot.post_card(base.public_alert(alert, graph))
        except Exception as e:  # Slack said no, or not now
            save_state(graph, state)
            return f"slack: the card for {alert['id']} wasn't posted: {why(e)}"
        save_state(graph, state)
        say(f"card {alert['id']}")
    if late:
        save_state(graph, state)
        say(f"{late} alert(s) about earlier changes are in the Inbox, not posted")
    return None


def count_round(report: dict[str, Any]) -> None:
    """Add one round's outcomes to TOTALS (items by outcome; deletions forgotten), and keep
    the round's slowest fold."""
    TOTALS["rounds_total"] += 1
    items = TOTALS["items"]
    for outcome in OUTCOMES:
        items[outcome] = items.get(outcome, 0) + len(report.get(outcome) or [])
    gone = sum(r["items"] for r in report.get("forgotten") or [])
    items["forgotten"] = items.get("forgotten", 0) + gone
    folds = [r.get("fold_ms") or 0 for r in report.get("ingested") or []]
    TOTALS["fold_seconds_max"] = round(max(folds, default=0) / 1000, 3)


HEARTBEAT = "heartbeat.json"
HEARTBEAT_GRACE_MS = 120_000  # a round may run this long past its announced time


WORKING_EVERY_S = 15  # a long round's heartbeats are at least this far apart
WORKING_FOR_S = 600  # and the next piece of its work is due within this


def working(graph: str) -> Callable[[str], None]:
    """What a round reports its progress to (obs.progress): a heartbeat that says the worker is
    alive and on what, so a first read of an hour isn't taken for a worker that died (D150)."""
    last = [0.0]

    def tell(what: str) -> None:
        if time.monotonic() - last[0] < WORKING_EVERY_S:
            return
        last[0] = time.monotonic()
        try:
            beat(graph, True, WORKING_FOR_S, metrics=TOTALS, working=what)
        except OSError:  # a sign of life, never a reason to fail the work
            pass

    return tell


def beat(
    graph: str,
    healthy: bool,
    pause_s: float,
    waiting: str | None = None,
    warning: str | None = None,
    metrics: dict[str, Any] | None = None,
    working: str | None = None,
) -> None:
    """After every round: when it ended, whether it was clean (else why something waited),
    and when the next one is due. `yaan connectors health` (the worker's healthcheck) and the
    API's /health read it; /metrics reads the worker's counters from it (22.4)."""
    now = int(time.time() * 1000)
    next_ms = now + int(pause_s * 1000)
    body: dict[str, Any] = {"at_ms": now, "healthy": healthy, "next_by_ms": next_ms}
    if waiting:
        body["waiting"] = waiting[:300]
    if warning:  # healthy, but heading for trouble (a slow fold, memory near its cap)
        body["warning"] = warning[:300]
    if working:  # in the middle of a round
        body["working"] = working[:300]
    if metrics:
        body["metrics"] = metrics
    filestate.write(live.live_dir(graph) / HEARTBEAT, body)


def heartbeat_metrics(graph: str) -> dict[str, Any]:
    """The worker's counters from its last heartbeat ({} before it wrote any)."""
    path = live.live_dir(graph) / HEARTBEAT
    found = filestate.read(path, {}) if path.is_file() else {}
    return found.get("metrics") or {}


def worker_health(graph: str, now_ms: int | None = None) -> dict[str, Any]:
    """`absent` (no connector loop has run here), `ok`, `waiting` (rounds run, something
    waits) or `stale` (the next round is overdue: the loop is stuck or gone)."""
    path = live.live_dir(graph) / HEARTBEAT
    if not path.is_file():
        return {"status": "absent"}
    beat_ = json.loads(path.read_text(encoding="utf-8"))
    now_ms = now_ms or int(time.time() * 1000)
    if now_ms > beat_["next_by_ms"] + HEARTBEAT_GRACE_MS:
        status = "stale"
    else:
        status = "ok" if beat_["healthy"] else "waiting"
    out = {"status": status, "last_round_ms": beat_["at_ms"], "next_by_ms": beat_["next_by_ms"]}
    if status == "waiting" and beat_.get("waiting"):
        out["why"] = beat_["waiting"]  # e.g. "slack: SpendCapReached: ...": extraction paused
    if status != "stale" and beat_.get("warning"):
        out["warning"] = beat_["warning"]
    if status != "stale" and beat_.get("working"):
        out["working"] = beat_["working"]  # a long round, e.g. a first read of a tool
    return out
