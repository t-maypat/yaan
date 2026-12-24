"""Connector core (17.2, D074): maps and personas, one sync round, write-back of approved
actions. Fake connectors and a faked live path: no network, no LLM. The two write-back
queries run on the real server (marked db)."""

import time

import httpx
import pytest

from app import db, forget
from app.connectors import base, runner
from app.connectors.base import Item, Maps
from app.ingest.normalize import Artifact
from app.sentinel import live

MAPS = Maps(
    product="Widget",
    default_person="eid_a1",
    sources={"slack": {"people": {"U1": "eid_b2"}, "channels": {"widget-bugs": "ch-bug"}}},
)


def msg(n: int, text: str = "[synthetic demo] Export is slow again.", ts: int = 1000) -> Artifact:
    return Artifact(
        id=base.synthetic_id("msg", "slack", f"C1-{n}"),
        kind="message",
        product_hint="Widget",
        channel_id="ch-bug",
        ts_ms=ts + n,
        ts_iso="2027-03-09T10:00:00Z",
        author_eid="eid_a1",
        text=text,
        raw_ref=f"test:{n}",
        meta={"channel_name": "bug-Widget"},
    )


class Fake:
    def __init__(self, name, items=(), takes=None, fails=False):
        self.name, self.items, self.takes, self.fails = name, list(items), takes, fails
        self.posted = []

    def fetch(self, since_ms):
        return [i for i in self.items if i.updated_ms > since_ms]

    def post(self, action, resolve=None):
        if self.fails:
            raise base.ConnectorError("token expired")
        if self.takes and action["target_id"].startswith(self.takes):
            self.posted.append(action["id"])
            return f"https://{self.name}.example/{action['id']}"
        return None


# --- no database -----------------------------------------------------------------------------
def test_who_an_item_is_by_label_then_map_then_default():
    labeled = "[synthetic demo · as Ann (eid_0123abcd)] hi"
    assert MAPS.person("slack", "U9", labeled) == "eid_0123abcd"
    assert MAPS.person("slack", "U1", "[synthetic demo] hi") == "eid_b2"
    assert MAPS.person("slack", "U9", "[synthetic demo] hi") == "eid_a1"
    assert MAPS.person("jira", None) == "eid_a1"


def test_who_a_ticket_is_for_is_what_connectors_yaml_says(monkeypatch):
    """D149: a pattern's first group is the name, tidied, each once. Without a pattern a team
    has no customers: nothing is guessed. The demo's are HERB's ids."""
    text = "Customer: Hooli Inc.\nCustomer: Acme, Ltd\nAlso: CUST-0003.\nCustomer: Hooli Inc."
    by_line = {"customer_pattern": r"Customer: ([^\n]+)"}
    maps = Maps(product="W", default_person=None, sources={"jira": by_line})
    assert maps.customers("jira", text) == ["Hooli Inc", "Acme, Ltd"]
    assert maps.customers("linear", text) == ["CUST-0003"]  # no pattern there: the demo's
    monkeypatch.setattr(base, "is_demo", lambda: False)
    assert maps.customers("linear", text) == []


def test_synthetic_ids_have_the_live_paths_rule5_shape():
    assert base.synthetic_id("pr", "github", "acme/demo#12") == "pr:synthetic-github-acme-demo-12"
    live.check_synthetic(base.synthetic_id("msg", "slack", "C1/170.5"))
    with pytest.raises(live.LiveError, match="rule 5"):
        live.check_synthetic("msg:20270309-0-abc")


def one_by_one(items, graph, workers=1):
    """live.ingest_batch as the tests fake it: each item through live.ingest_artifact (the
    test's fake), its exception kept in its place."""
    out = []
    for a, events, replace in items:
        try:
            out.append(live.ingest_artifact(a, graph, events=events, replace=replace))
        except Exception as e:
            out.append(e)
    return out


@pytest.fixture
def offline(tmp_path, monkeypatch):
    """A sync round with no database: state in tmp_path, nothing present in the graph,
    nothing to deliver, dead letters collected in a list."""
    monkeypatch.setattr(live, "live_dir", lambda graph: tmp_path / graph)
    monkeypatch.setattr(live, "present_ids", lambda graph, ids: set())
    monkeypatch.setattr(forget, "blocked", lambda artifacts, graph: {})  # nothing forgotten
    monkeypatch.setattr(runner, "fold_times", lambda products, graph: {})
    monkeypatch.setattr(runner, "deliver", lambda connectors, graph: ([], []))
    monkeypatch.setattr(live, "derive_if_due", lambda graph: None)
    monkeypatch.setattr(live, "algorithms_if_due", lambda graph: None)
    monkeypatch.setattr(live, "ingest_batch", one_by_one)
    monkeypatch.setattr(runner, "first_cursor", lambda c, now_ms=None: 0)  # tiny test clocks
    dead = []

    def record_dead(graph, source, item, error, attempts):
        dead.append((item.artifact.id, type(error).__name__, attempts))

    monkeypatch.setattr(runner, "record_dead", record_dead)
    return dead


def answers(a, graph, events=None, replace=False):
    return {"alerts": [], "freshness_lag_ms": 1}


def test_a_sync_round_ingests_new_and_newer_items_once(offline, monkeypatch):
    calls = []

    def ingest(a, graph, events=None, replace=False):
        calls.append((a.id, replace, events))
        if "refuse" in a.text:
            raise live.LiveError("unknown author")
        return {"alerts": [{"id": "alert:1"}] if a.ts_ms == 1001 else [], "freshness_lag_ms": 5}

    monkeypatch.setattr(live, "ingest_artifact", ingest)
    events = [{"type": "issue_resolved", "quote": "Done"}]
    fake = Fake(
        "slack",
        [
            Item(msg(1), updated_ms=10, events=events),
            Item(msg(2, "no label here"), updated_ms=11),
            Item(msg(3, "[synthetic demo] refuse me"), updated_ms=12),
        ],
    )
    first = runner.sync([fake], "lore_demo")
    assert [r["id"] for r in first["ingested"]] == [msg(1).id]
    assert first["ingested"][0]["alerts"] == ["alert:1"]
    assert {r["id"]: r["why"] for r in first["refused"]} == {
        msg(2).id: "not labeled [synthetic demo]",
    }
    # refused by the live path: kept as a dead letter, with the item, not dropped (D107)
    assert [r["why"] for r in first["dead"]] == ["LiveError: unknown author"]
    assert offline == [(msg(3).id, "LiveError", 1)]
    assert calls == [(msg(1).id, False, events), (msg(3).id, False, None)]
    # the same versions again: nothing; a newer version of item 1: re-ingested as a replacement
    assert runner.sync([fake], "lore_demo")["ingested"] == []
    fake.items.append(Item(msg(1), updated_ms=20))
    assert [r["id"] for r in runner.sync([fake], "lore_demo")["ingested"]] == [msg(1).id]
    assert calls[-1] == (msg(1).id, True, None)
    assert runner.load_state("lore_demo")["slack"]["since_ms"] == 20


@pytest.mark.parametrize("cause", ["spend cap", "graph full"])
def test_an_item_that_may_still_go_in_waits_and_holds_the_cursor(offline, monkeypatch, cause):
    """The spend cap, FalkorDB down or at its memory cap, the lock busy: not the item's fault.
    It isn't counted, isn't marked seen, and the cursor stays below it, so the next round
    fetches it again."""
    from app import llm

    error = (
        llm.SpendCapReached("cap")
        if cause == "spend cap"
        else db.GraphFull("upsert", "g", "command not allowed when used memory > 'maxmemory'.")
    )
    outcome = {msg(2).id: error}

    def ingest(a, graph, events=None, replace=False):
        if a.id in outcome:
            raise outcome[a.id]
        return answers(a, graph)

    monkeypatch.setattr(live, "ingest_artifact", ingest)
    # item 3 went in at version 20, after item 2 (version 15) had to wait
    fake = Fake("slack", [Item(msg(1), updated_ms=10), Item(msg(2), 15), Item(msg(3), 20)])
    report = runner.sync([fake], "lore_demo")
    assert [r["id"] for r in report["ingested"]] == [msg(1).id, msg(3).id]
    assert [(r["id"], r["failures"]) for r in report["waiting"]] == [(msg(2).id, 0)]
    state = runner.load_state("lore_demo")["slack"]
    assert state["since_ms"] == 14  # below the waiting version, though item 3 (20) went in
    assert msg(2).id not in state["seen"]
    outcome.clear()  # the cap resets: the item goes in, the done ones aren't redone
    again = runner.sync([fake], "lore_demo")
    assert [r["id"] for r in again["ingested"]] == [msg(2).id]
    assert runner.load_state("lore_demo")["slack"]["since_ms"] == 20
    assert offline == []


def test_an_item_that_keeps_failing_becomes_a_dead_letter(offline, monkeypatch):
    def ingest(a, graph, events=None, replace=False):
        raise KeyError("a bug in a stage")

    monkeypatch.setattr(live, "ingest_artifact", ingest)
    fake = Fake("slack", [Item(msg(1), updated_ms=10)])
    for n in range(1, runner.POISON_AFTER):
        report = runner.sync([fake], "lore_demo")
        assert [r["failures"] for r in report["waiting"]] == [n]
    report = runner.sync([fake], "lore_demo")
    assert report["waiting"] == [] and [r["id"] for r in report["dead"]] == [msg(1).id]
    assert offline == [(msg(1).id, "KeyError", runner.POISON_AFTER)]
    state = runner.load_state("lore_demo")["slack"]
    assert state["since_ms"] == 10 and state["failures"] == {}  # the connector moves on


def test_a_tool_that_fails_to_answer_waits_and_the_others_go_on(offline, monkeypatch):
    monkeypatch.setattr(live, "ingest_artifact", answers)

    calls = []

    class Down(Fake):
        def fetch(self, since_ms):
            calls.append(since_ms)
            raise self.error

    down = Down("jira")
    down.error = base.ConnectorError("Jira GET /search: 503")
    report = runner.sync([down, Fake("slack", [Item(msg(1), 10)])], "lore_demo")
    (waiting,) = report["waiting"]
    assert (waiting["source"], waiting["why"]) == ("jira", "ConnectorError: Jira GET /search: 503")
    assert [r["id"] for r in report["ingested"]] == [msg(1).id]
    # D132: it backs off on its own (30 s, doubling), without one call meanwhile
    again = runner.sync([down], "lore_demo")
    assert len(calls) == 1 and again["waiting"][0]["retry_at"] == waiting["retry_at"]
    mine = runner.load_state("lore_demo")["jira"]
    mine["retry_ms"] = 0  # the wait is over
    runner.save_state("lore_demo", {**runner.load_state("lore_demo"), "jira": mine})
    down.error = base.RateLimited("Jira GET /search: 429", retry_after_s=600)
    runner.sync([down], "lore_demo")
    mine = runner.load_state("lore_demo")["jira"]
    assert mine["fails"] == 2 and mine["retry_ms"] - time.time() * 1000 > 590_000  # as asked
    mine["retry_ms"] = 0
    runner.save_state("lore_demo", {**runner.load_state("lore_demo"), "jira": mine})
    runner.sync([Fake("jira")], "lore_demo")  # it answers: the backoff is forgotten
    assert "fails" not in runner.load_state("lore_demo")["jira"]


def test_a_rate_limit_says_when_to_come_back():
    def response(status, **headers):
        return httpx.Response(status, headers=headers, text="slow down")

    late = base.http_error("Jira", "GET", "/x", response(429, **{"Retry-After": "120"}))
    assert isinstance(late, base.RateLimited) and late.retry_after_s == 120
    reset = str(int(time.time()) + 300)
    spent = response(403, **{"x-ratelimit-remaining": "0", "x-ratelimit-reset": reset})
    assert 290 < base.http_error("GitHub", "GET", "/x", spent).retry_after_s <= 300
    assert type(base.http_error("GitHub", "GET", "/x", response(403))) is base.ConnectorError


def test_seen_versions_are_kept_a_day_behind_the_cursor_and_state_writes_are_atomic(
    offline, monkeypatch, tmp_path
):
    monkeypatch.setattr(live, "ingest_artifact", answers)
    day = runner.KEEP_SEEN_MS
    fake = Fake("slack", [Item(msg(1), updated_ms=10), Item(msg(2), updated_ms=10 + 2 * day)])
    runner.sync([fake], "lore_demo")
    assert set(runner.load_state("lore_demo")["slack"]["seen"]) == {msg(2).id}
    assert [p.name for p in (tmp_path / "lore_demo").iterdir()] == [runner.STATE]


def test_the_heartbeat_says_whether_the_loop_is_alive(offline):
    assert runner.worker_health("lore_demo") == {"status": "absent"}
    runner.beat("lore_demo", healthy=True, pause_s=30)
    assert runner.worker_health("lore_demo")["status"] == "ok"
    runner.beat("lore_demo", healthy=False, pause_s=60)
    beat = runner.worker_health("lore_demo")
    assert beat["status"] == "waiting"
    late = beat["next_by_ms"] + runner.HEARTBEAT_GRACE_MS + 1
    assert runner.worker_health("lore_demo", now_ms=late)["status"] == "stale"
    # why it waits is part of the beat, so a paused extraction isn't silent (D124)
    runner.beat("lore_demo", healthy=False, pause_s=60, waiting="slack: SpendCapReached: cap")
    assert runner.worker_health("lore_demo")["why"] == "slack: SpendCapReached: cap"


def test_deliver_hands_each_action_to_the_tool_that_holds_its_target(monkeypatch):
    actions = [
        {"id": "act:1", "kind": "ticket_comment", "target_id": "pr:synthetic-github-7"},
        {"id": "act:2", "kind": "notify_owner", "target_id": "eid_b2"},
        {"id": "act:3", "kind": "doc_fix", "target_id": "doc:synthetic-notion-x"},
    ]
    marked = []

    def run(name, params=None, **k):
        if name == "actions_to_send":
            return type("R", (), {"rows": actions})
        marked.extend(params["rows"])
        return type("R", (), {"rows": []})

    monkeypatch.setattr(db, "run", run)
    github, slack = Fake("github", takes="pr:"), Fake("slack", takes="eid_")
    notion = Fake("notion", fails=True)
    sent, unsent = runner.deliver([notion, github, slack], "lore_demo")
    assert [(s["id"], s["via"]) for s in sent] == [("act:2", "slack")]
    assert [m["id"] for m in marked] == ["act:2"]
    # the ticket comment reached GitHub but Notion failed: not marked sent, so the next round
    # sends it again (GitHub's copy is found by its marker, D110)
    why = "notion: ConnectorError: token expired"
    assert unsent == [
        {"id": "act:1", "kind": "ticket_comment", "why": why},
        {"id": "act:3", "kind": "doc_fix", "why": why},
    ]


def test_the_repo_maps_parse():
    base.maps.cache_clear()
    m = base.maps()
    assert m.product == "VizForce" and m.default_person.startswith("eid_")
    assert m.source("slack")["channels"]["vizforce-bugs"].startswith("ch-")


# --- on the real server ----------------------------------------------------------------------
@pytest.mark.db
def test_actions_to_send_lists_approved_unsent_and_marking_removes_them(empty_graph):
    db.run_text(
        "CREATE (done:Alert {id: 'alert:1', status: 'approved'}),"
        " (busy:Alert {id: 'alert:2', status: 'responding'}),"
        " (:Action {id: 'act:1', kind: 'ticket_comment', status: 'approved', decided_ms: 2,"
        " target_kind: 'issue', target_id: 'iss:W:1', target_name: 'Slow export', draft: 'Hi'})"
        "-[:FOR]->(done),"
        " (:Action {id: 'act:2', kind: 'notify_owner', status: 'proposed', target_id: 'eid_1'})"
        "-[:FOR]->(done),"
        " (:Action {id: 'act:3', kind: 'doc_fix', status: 'approved', decided_ms: 1,"
        " target_id: 'msg:synthetic-slack-1'})-[:FOR]->(done),"
        # approved, but its response is still being written (D110): not sent yet
        " (:Action {id: 'act:4', kind: 'doc_fix', status: 'approved', decided_ms: 0,"
        " target_id: 'msg:synthetic-slack-2'})-[:FOR]->(busy)",
        label="actions",
        graph=empty_graph,
        readonly=False,
    )
    rows = db.run("actions_to_send", {"limit": 10}, graph=empty_graph).rows
    assert [r["id"] for r in rows] == ["act:3", "act:1"]  # oldest decision first
    db.run(
        "mark_action_sent",
        {"rows": [{"id": "act:3", "ref": "https://x/1", "ms": 5, "via": "slack"}]},
        graph=empty_graph,
        readonly=False,
    )
    assert [r["id"] for r in db.run("actions_to_send", {"limit": 10}, graph=empty_graph).rows] == [
        "act:1"
    ]


def test_a_dead_letter_keeps_its_item_and_retry_replays_it(empty_graph, monkeypatch):
    """The DeadLetter round trip on the real server: stored with the item and the reason,
    listed (without the item), counted in Graph health, replayed by retry and then gone."""
    from app.ingest import health

    events = [{"type": "issue_resolved", "quote": "Export is slow"}]
    item = Item(msg(1), updated_ms=10, events=events)
    runner.record_dead(empty_graph, "slack", item, live.LiveError("unknown author"), 1)
    runner.record_dead(empty_graph, "jira", Item(msg(2), 11), KeyError("bug"), 5)
    rows = runner.dead_letters(empty_graph)
    assert sorted((r["source"], r["reason"], r["attempts"]) for r in rows) == [
        ("jira", "kept failing", 5),
        ("slack", "refused", 1),
    ]
    assert "payload" not in rows[0]
    found = health.report(empty_graph)["dead_letters"]
    assert {(r["source"], r["reason"]): r["n"] for r in found} == {
        ("jira", "kept failing"): 1,
        ("slack", "refused"): 1,
    }

    replayed = []

    def ingest(a, graph, events=None, replace=False):
        if a.id == msg(2).id:
            raise live.LiveError("still unknown")
        replayed.append((a, events, replace))
        return answers(a, graph)

    monkeypatch.setattr(live, "ingest_artifact", ingest)
    out = runner.retry(empty_graph)
    assert [r["artifact_id"] for r in out["ingested"]] == [msg(1).id]
    assert out["failed"] == [{"id": f"dead:jira:{msg(2).id}", "why": "LiveError: still unknown"}]
    assert replayed == [(msg(1), events, False)]
    left = runner.dead_letters(empty_graph)
    assert [(r["source"], r["attempts"], r["error"]) for r in left] == [
        ("jira", 6, "LiveError: still unknown")
    ]


def test_a_first_sync_reaches_back_backfill_days_not_the_whole_history():
    """D114: a connector's first cursor is `backfill_days` ago (30 by default, per source)."""
    day = 86_400_000
    plain = Fake("slack")
    plain.maps = Maps(product="Widget", default_person=None, sources={})
    assert runner.first_cursor(plain, now_ms=100 * day) == 70 * day
    seven = {"slack": {"backfill_days": 7}}
    plain.maps = Maps(product="Widget", default_person=None, sources=seven)
    assert runner.first_cursor(plain, now_ms=100 * day) == 93 * day


def test_a_backfill_is_a_dry_run_with_its_cost_until_told_to_spend(offline, monkeypatch):
    monkeypatch.setattr(
        live,
        "estimate_extraction",
        lambda arts, graph: {
            "need_the_model": len(arts),
            "expected_usd": 0.01 * len(arts),
            "worst_case_usd": 0.1 * len(arts),
        },
    )
    import time

    monkeypatch.setattr(live, "ingest_artifact", answers)
    recent = int(time.time() * 1000) - 86_400_000  # a day ago: inside the 90 days
    fake = Fake("slack", [Item(msg(1), updated_ms=recent), Item(msg(2), updated_ms=recent + 1)])
    dry = runner.backfill([fake], "lore_demo", days=90)
    assert dry["sources"]["slack"]["items"] == 2 and dry["worst_case_usd"] == 0.2
    assert "sync" not in dry and runner.load_state("lore_demo") == {}  # nothing touched
    spent = runner.backfill([fake], "lore_demo", days=90, spend=True)
    assert [r["id"] for r in spent["sync"]["ingested"]] == [msg(1).id, msg(2).id]


def test_estimating_an_extraction_calls_no_model(empty_graph, monkeypatch):
    from app import llm

    def no(*a, **k):
        raise AssertionError("the estimate called the model")

    monkeypatch.setattr(llm, "complete", no)
    pr = msg(3).model_copy(update={"kind": "pr", "channel_id": None, "meta": {}})
    out = live.estimate_extraction([msg(1), msg(2), pr], empty_graph)
    assert out["items"] == 3 and out["need_the_model"] == 2  # a PR isn't read by the model
    assert 0 < out["expected_usd"] < out["worst_case_usd"]


def test_a_tool_reads_several_repos_projects_or_pages_each_with_its_own_cursor(monkeypatch):
    """D118: connectors.yaml lists them; each is its own connector and cursor. A single one
    keeps the tool's name as its cursor key, so an existing cursor carries over."""
    from types import SimpleNamespace

    from app.config import get_settings
    from app.connectors.jira import JiraConnector

    maps = Maps(
        product="Widget",
        default_person="eid_a1",
        sources={"github": {"repos": ["acme/app", "acme/web"]}, "jira": {"channel": "ch-bug"}},
    )
    assert maps.containers("github", "repos", "acme/env") == ["acme/app", "acme/web"]
    assert maps.containers("jira", "projects", "KAN") == ["KAN"]
    assert maps.containers("notion", "pages", None) == []
    monkeypatch.setattr(base, "maps", lambda: maps)
    st = SimpleNamespace(
        **{k: None for k in get_settings().model_dump()},
    )
    st.github_token, st.jira_base_url, st.jira_email = "t", "https://x.atlassian.net", "e"
    st.jira_api_token, st.jira_project = "t", "KAN"
    monkeypatch.setattr("app.config.get_settings", lambda: st)
    made = runner.configured("lore_demo")
    keys = [(c.name, getattr(c, "state_key", c.name)) for c in made]
    assert keys == [
        ("jira", "jira"),
        ("github", "github:acme/app"),
        ("github", "github:acme/web"),
    ]
    jira = next(c for c in made if isinstance(c, JiraConnector))
    assert jira.key_of(base.synthetic_id("msg", "jira", "KAN-7-created")) == "KAN-7"
    assert jira.key_of(base.synthetic_id("msg", "jira", "OPS-7-created")) is None


def test_a_slow_fold_is_said_out_loud_and_on_the_heartbeat(offline):
    """Review F3: the fold re-reads a product's whole history every round. Until the
    incremental fold (the review's Phase 1), a fold over FOLD_WARN_MS is a warning on the
    heartbeat and /health, before the writer lock starves (D128)."""
    quick = {"ingested": [{"product": "Widget", "fold_ms": 900}]}
    slow = {"ingested": [*quick["ingested"], {"product": "Acme", "fold_ms": 31_000}]}
    assert runner.slow_fold(quick) is None and runner.slow_fold({"ingested": []}) is None
    said = runner.slow_fold(slow)
    assert "Acme took 31 s" in said and "F3" in said
    runner.beat("lore_demo", healthy=True, pause_s=30, warning=said)
    beat = runner.worker_health("lore_demo")
    assert beat["status"] == "ok" and beat["warning"] == said


def test_a_signed_webhook_wakes_the_worker_and_a_forged_one_doesnt(tmp_path, monkeypatch):
    """D132: GitHub or Jira can wake the worker now instead of at the next poll. The payload
    is never trusted (the worker reads the tool's API), but its signature is checked."""
    import hashlib
    import hmac
    import threading

    from fastapi.testclient import TestClient

    from app import main
    from app.config import get_settings

    monkeypatch.setattr(live, "live_dir", lambda graph: tmp_path / graph)
    monkeypatch.setenv("GITHUB_WEBHOOK_SECRET", "s3cret")
    get_settings.cache_clear()
    try:
        api = TestClient(main.app)
        body = b'{"action": "opened"}'
        good = "sha256=" + hmac.new(b"s3cret", body, hashlib.sha256).hexdigest()
        graph = live.demo_graph(None)
        assert api.post("/hooks/jira", content=body).status_code == 404  # no secret: off
        forged = {"X-Hub-Signature-256": "sha256=" + "0" * 64}
        assert api.post("/hooks/github", content=body, headers=forged).status_code == 401
        assert not runner.poked_since(graph, 0)
        before = int(time.time() * 1000) - 1
        signed = api.post("/hooks/github", content=body, headers={"X-Hub-Signature-256": good})
        assert signed.status_code == 202 and runner.poked_since(graph, before)
        started = time.monotonic()
        runner.wait(threading.Event(), 30, graph, before)  # returns at once: poked
        assert time.monotonic() - started < 1
    finally:
        get_settings.cache_clear()
