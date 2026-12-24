"""FalkorDB access: the one place Yaan's Python code talks to the graph. Built in Phase 1.3.

Two clients (CONTEXT §9.11), each logged in as its own Redis ACL user (D018):
- the writer, for ingestion, sends GRAPH.QUERY; its user may run graph commands only;
- the reader, for agent tools and eval, sends GRAPH.RO_QUERY, which the server refuses to run
  if the query would write. Its user can't even send GRAPH.QUERY: two locks, not one.

Queries live in backend/queries/<name>.cypher, one parameterized statement each, and are sent
exactly as written (FalkorDB accepts // comments).

Limits (A17, D014):
- every read carries an explicit timeout: QUERY_TIMEOUT_MS (2 s) unless the caller asks for
  another, at most READ_TIMEOUT_MAX_MS;
- writes can't take one. The server gives each write statement TIMEOUT_DEFAULT (10 s) and rolls
  it back in full when it runs over, so `run` splits a write's `$rows` into batches.

Errors propagate as QueryError (QueryTimeout for a timeout), naming the query, graph and batch.
"""

import math
import os
import re
import threading
import time
from collections import deque
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Any

from falkordb import FalkorDB
from redis.exceptions import OutOfMemoryError, ResponseError

from app.config import get_settings

READ_TIMEOUT_MAX_MS = 120_000  # TIMEOUT_MAX in docker-compose.yml (D014)
WRITE_BATCH_ROWS = 500  # rows per write statement, well under the 10 s write budget
SOCKET_TIMEOUT_S = 130  # the server stops any query by 120 s; this only catches a dead connection
CONNECT_TIMEOUT_S = 5  # an unreachable host fails fast (e.g. /health) instead of hanging

# Change counters summed across a write's batches (falkordb QueryResult properties).
STAT_FIELDS = (
    "nodes_created",
    "nodes_deleted",
    "relationships_created",
    "relationships_deleted",
    "properties_set",
    "properties_removed",
    "labels_added",
    "indices_created",
    "indices_deleted",
)

QUERY_NAME = re.compile(r"^[a-z0-9_]+$")
# Latency of recent calls, newest last (4.7): feeds p50/p95 for the README and the eval.
LATENCY: deque[dict[str, Any]] = deque(maxlen=50_000)


class QueryError(RuntimeError):
    """A query failed on the server. Carries the query name, graph and (for writes) batch."""

    def __init__(self, name: str, graph: str, message: str, batch: str | None = None):
        where = f"{name} on graph {graph!r}" + (f", batch {batch}" if batch else "")
        super().__init__(f"{where}: {message}")
        self.name, self.graph, self.batch, self.server_message = name, graph, batch, message


class QueryTimeout(QueryError):
    """A read ran past its timeout, or a write past the 10 s write budget (rolled back)."""


@dataclass(frozen=True)
class Result:
    columns: list[str]
    rows: list[dict[str, Any]]
    stats: dict[str, int]  # change counters; all zero for reads
    run_time_ms: float  # server-side execution time, summed across batches
    batches: int = 1


def load_query(name: str) -> str:
    """The text of backend/queries/<name>.cypher, read once per process."""
    if not QUERY_NAME.match(name):
        raise ValueError(f"bad query name {name!r}: use the file name without .cypher")
    return _read(get_settings().queries_dir / f"{name}.cypher")


@lru_cache
def _read(path: Path) -> str:
    if not path.is_file():
        raise FileNotFoundError(f"no query file {path}")
    return path.read_text(encoding="utf-8")


@lru_cache
def client(readonly: bool) -> FalkorDB:
    """The shared reader or writer connection (a connection pool, safe across threads)."""
    s = get_settings()
    if readonly:
        user, password, key = s.falkordb_reader_user, s.falkordb_reader_password, "READER"
    else:
        user, password, key = s.falkordb_writer_user, s.falkordb_writer_password, "WRITER"
    if not password:
        raise RuntimeError(
            f"FALKORDB_{key}_PASSWORD is not set. Copy the FalkorDB user lines from .env.example "
            "into .env, then restart FalkorDB (docker compose up -d) so it creates the users."
        )
    return FalkorDB(
        host=s.falkordb_host,
        port=s.falkordb_port,
        username=user,
        password=password,
        socket_timeout=SOCKET_TIMEOUT_S,
        socket_connect_timeout=CONNECT_TIMEOUT_S,
    )


def run(
    name: str,
    params: dict[str, Any] | None = None,
    *,
    graph: str | None = None,
    readonly: bool = True,
    timeout_ms: int | None = None,
    batch_rows: int = WRITE_BATCH_ROWS,
) -> Result:
    """Run queries/<name>.cypher with `params` and return its rows and change counters.

    Reads (the default) go through the reader with a timeout. Writes need `readonly=False`;
    a write whose params hold a `rows` list runs once per `batch_rows` slice of it. Each batch
    commits on its own, so a failure stops at that batch and earlier ones stay: write queries
    MERGE, so rerunning the whole call is safe.
    """
    return run_text(
        load_query(name),
        params,
        label=name,
        graph=graph,
        readonly=readonly,
        timeout_ms=timeout_ms,
        batch_rows=batch_rows,
    )


class TooManyRows(QueryError):
    """A lookup the code needs complete has more rows than its cap: fail, never cut (D098)."""


def exists(graph: str) -> bool:
    """Whether FalkorDB holds this graph at all: a read of a missing one is an error there."""
    return graph in client(readonly=False).list_graphs()


def run_all(
    name: str, params: dict[str, Any], *, cap: int, graph: str | None = None, **kw
) -> list[dict[str, Any]]:
    """Every row of a read, or TooManyRows. Asks for cap + 1 rows (`$limit`), so a full
    result is told apart from a cut one without a second query."""
    rows = run(name, {**params, "limit": cap + 1}, graph=graph, **kw).rows
    if len(rows) > cap:
        raise TooManyRows(
            name, graph or get_settings().yaan_graph, f"more than {cap} rows: raise the cap"
        )
    return rows


def run_capped(
    name: str, params: dict[str, Any], *, cap: int, graph: str | None = None, **kw
) -> tuple[list[dict[str, Any]], bool]:
    """At most `cap` rows of a read and whether there were more (`truncated`), for lists the
    model reads: it says "at least N" instead of taking a cut list for the whole (D098)."""
    rows = run(name, {**params, "limit": cap + 1}, graph=graph, **kw).rows
    return rows[:cap], len(rows) > cap


class LockBusy(RuntimeError):
    """Another writer held the graph's lock for longer than we wait."""


class LockLost(RuntimeError):
    """The lease ran out under a holder (its renewal failed): it must not write any more."""


@dataclass
class Lease:
    """A held writer lock: renewed in the background while the holder works (D110)."""

    graph: str
    holder: str
    lost: threading.Event = field(default_factory=threading.Event)


_LEASE: ContextVar[Lease | None] = ContextVar("writer_lease", default=None)


def check_lease(graph: str) -> None:
    """Refuse a write by a holder whose lease on `graph` was lost: another writer may have
    taken the lock, and two writers interleaving would leave a mixed derived layer."""
    lease = _LEASE.get()
    if lease is not None and lease.graph == graph and lease.lost.is_set():
        raise LockLost(f"graph {graph!r}: the writer lock's lease was lost; not writing")


@contextmanager
def writer_lock(
    graph: str | None = None, *, name: str = "derived", ttl_ms: int = 120_000, wait_s: float = 60
):
    """One writer of a graph's derived layer at a time, across processes (the API, the
    connector loop, a batch ingest): a `:Lock` node taken by compare-and-set in one statement
    (D101). A held lock is retried until `wait_s`, then LockBusy.

    The lease lasts `ttl_ms` and is renewed every third of that while the holder works, so a
    long write keeps it and a holder that dies frees it within `ttl_ms` (D110). If a renewal
    fails, the holder's next write raises LockLost instead of interleaving with a new holder."""
    holder = f"{os.getpid()}-{threading.get_ident()}-{time.time_ns()}"
    deadline = time.monotonic() + wait_s
    while True:
        params = {
            "name": name,
            "holder": holder,
            "now_ms": int(time.time() * 1000),
            "ttl_ms": ttl_ms,
        }
        if run("acquire_lock", params, graph=graph, readonly=False).rows:
            break
        if time.monotonic() > deadline:
            raise LockBusy(f"graph {graph!r}: the {name} lock stayed taken for {wait_s:g} s")
        time.sleep(0.1)
    lease = Lease(graph or get_settings().yaan_graph, holder)
    done = threading.Event()

    def renew() -> None:
        while not done.wait(ttl_ms / 3000):
            params = {"name": name, "holder": holder, "now_ms": int(time.time() * 1000)}
            try:
                kept = run("renew_lock", params | {"ttl_ms": ttl_ms}, graph=graph, readonly=False)
            except Exception:  # FalkorDB unreachable: the lease may run out, assume it did
                kept = None
            if not (kept and kept.rows):
                lease.lost.set()
                return

    renewer = threading.Thread(target=renew, name=f"lease-{holder}", daemon=True)
    renewer.start()
    token = _LEASE.set(lease)
    try:
        yield holder
    finally:
        done.set()
        renewer.join()
        _LEASE.reset(token)
        run("release_lock", {"name": name, "holder": holder}, graph=graph, readonly=False)


def run_text(
    text: str,
    params: dict[str, Any] | None = None,
    *,
    label: str,
    graph: str | None = None,
    readonly: bool = True,
    timeout_ms: int | None = None,
    batch_rows: int = WRITE_BATCH_ROWS,
) -> Result:
    """`run` for a statement that isn't a query file; `label` names it in errors.

    For the schema's DDL lines (1.5) and, later, the agent's checked Cypher (Phase 9).
    Everything else uses `run`, so the queries the product depends on stay in files.
    Every call's latency is recorded in LATENCY (4.7).
    """
    started = time.perf_counter()
    result = _run_text(text, params, label, graph, readonly, timeout_ms, batch_rows)
    LATENCY.append(
        {
            "query": label,
            "readonly": readonly,
            "ms": round((time.perf_counter() - started) * 1000, 3),  # as the caller sees it
            "server_ms": round(result.run_time_ms, 3),  # FalkorDB's own execution time
            "rows": len(result.rows),
        }
    )
    return result


def latency_stats(prefix: str = "") -> dict[str, dict[str, float]]:
    """p50 / p95 of recorded calls per query name (names starting with `prefix`)."""
    by_name: dict[str, list[dict[str, Any]]] = {}
    for entry in LATENCY:
        if entry["query"].startswith(prefix):
            by_name.setdefault(entry["query"], []).append(entry)
    return {
        name: {
            "n": len(entries),
            "p50_ms": percentile([e["ms"] for e in entries], 50),
            "p95_ms": percentile([e["ms"] for e in entries], 95),
            "server_p50_ms": percentile([e["server_ms"] for e in entries], 50),
            "server_p95_ms": percentile([e["server_ms"] for e in entries], 95),
        }
        for name, entries in sorted(by_name.items())
    }


def percentile(values: list[float], pct: float) -> float:
    """Nearest-rank percentile; 0.0 for no values."""
    if not values:
        return 0.0
    ordered = sorted(values)
    rank = max(1, math.ceil(pct / 100 * len(ordered)))
    return round(ordered[rank - 1], 3)


def _run_text(text, params, label, graph, readonly, timeout_ms, batch_rows) -> Result:
    graph = graph or get_settings().yaan_graph
    params = params or {}
    name = label

    if readonly:
        timeout = get_settings().query_timeout_ms if timeout_ms is None else timeout_ms
        if not 0 < timeout <= READ_TIMEOUT_MAX_MS:
            raise ValueError(f"read timeout must be 1..{READ_TIMEOUT_MAX_MS} ms, got {timeout}")
        g = client(readonly=True).select_graph(graph)
        result = _execute(name, graph, None, lambda: g.ro_query(text, params, timeout=timeout))
        return _collect([result])

    if timeout_ms is not None:
        raise ValueError(
            "writes can't take a per-query timeout: the server caps each write statement at "
            "TIMEOUT_DEFAULT (10 s) and rolls it back (A17). Use smaller batches instead."
        )
    check_lease(graph)
    if batch_rows < 1:
        raise ValueError(f"batch_rows must be at least 1, got {batch_rows}")
    g = client(readonly=False).select_graph(graph)
    rows = params.get("rows")
    if rows is None:
        return _collect([_execute(name, graph, None, lambda: g.query(text, params))])

    results = []
    for start in range(0, len(rows), batch_rows):
        batch_params = {**params, "rows": rows[start : start + batch_rows]}
        end = min(start + batch_rows, len(rows))
        label = f"rows {start}-{end - 1} of {len(rows)}"
        results.append(_execute(name, graph, label, lambda p=batch_params: g.query(text, p)))
    return _collect(results)


def explain(
    name: str, params: dict[str, Any] | None = None, *, graph: str | None = None
) -> list[str]:
    """The execution plan of queries/<name>.cypher, one operation per line (nothing runs).

    An indexed lookup shows as `Node By Index Scan`; a full scan as `Node By Label Scan`.
    """
    return explain_text(load_query(name), params, label=name, graph=graph)


def explain_text(
    text: str, params: dict[str, Any] | None = None, *, label: str, graph: str | None = None
) -> list[str]:
    """`explain` for a statement that isn't a query file (see `run_text`)."""
    graph = graph or get_settings().yaan_graph
    g = client(readonly=True).select_graph(graph)
    plan = _execute(label, graph, None, lambda: g.explain(text, params or {}))
    return list(plan.plan)


def _execute(name: str, graph: str, batch: str | None, call):
    try:
        return call()
    except ResponseError as e:
        message = str(e)
        error = QueryTimeout if message == "Query timed out" else QueryError
        if isinstance(e, OutOfMemoryError):
            error = GraphFull
        raise error(name, graph, message, batch) from e


class GraphFull(QueryError):
    """FalkorDB is at its memory cap (maxmemory, noeviction): it refuses every write, deletes
    included, until the cap is raised; reads still work (verified on 6.0.1, D136)."""


MEMORY_WARN_PCT = 80  # FalkorDB refuses all writes at 100%: warn while there is room to act


def storage() -> dict[str, Any]:
    """The server's memory against its cap and how it persists (22.3), from INFO as the
    reader. The cap is the server's, for every graph on it."""
    conn = client(readonly=True).connection
    mem, disk = conn.info("memory"), conn.info("persistence")
    used, cap = mem["used_memory"], mem["maxmemory"]
    return {
        "used_bytes": used,
        "cap_bytes": cap or None,
        "last_save_ts": disk["rdb_last_save_time"],
        "used_mb": round(used / 2**20),
        "cap_mb": round(cap / 2**20) if cap else None,
        "used_pct": round(100 * used / cap, 1) if cap else None,
        "aof": bool(disk["aof_enabled"]),
        "last_save_utc": time.strftime(
            "%Y-%m-%dT%H:%M:%SZ", time.gmtime(disk["rdb_last_save_time"])
        ),
        "last_save_ok": disk["rdb_last_bgsave_status"] == "ok"
        and disk.get("aof_last_bgrewrite_status", "ok") == "ok"
        and disk.get("aof_last_write_status", "ok") == "ok",
    }


def memory_warning(found: dict[str, Any] | None = None) -> str | None:
    """A warning from MEMORY_WARN_PCT of the cap, or with no cap at all, else None."""
    found = found or storage()
    if found["cap_mb"] is None:
        return "FalkorDB has no memory cap: set FALKORDB_MAXMEMORY (review F16)"
    if found["used_pct"] >= MEMORY_WARN_PCT:
        return (
            f"graph memory at {found['used_pct']:.0f}% of its {found['cap_mb']} MB cap: at 100% "
            "FalkorDB refuses every write, forget included: raise FALKORDB_MAXMEMORY"
        )
    return None


def _collect(results: list) -> Result:
    if not results:
        return Result(
            columns=[], rows=[], stats=dict.fromkeys(STAT_FIELDS, 0), run_time_ms=0.0, batches=0
        )
    # In the client's compact mode each header entry is [column type, column name].
    columns = [col[1] if isinstance(col, list | tuple) else col for col in results[-1].header]
    rows = [dict(zip(columns, row, strict=True)) for r in results for row in r.result_set]
    stats = {f: sum(int(getattr(r, f)) for r in results) for f in STAT_FIELDS}
    run_time_ms = sum(r.run_time_ms for r in results)
    return Result(columns, rows, stats, run_time_ms, batches=len(results))
