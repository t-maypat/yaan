"""What Yaan says about a ticket or a pull request is what its own tool says (D148).

The real Jira connector, sync round, matcher and fold run against a simulated Jira and clock;
only the graph writes are replaced (an item's events replace its old ones, as in the live path).
Then the same facts on the real server (marked db)."""

import datetime as dt
import random
import re
import time
from collections import Counter

import httpx
import pytest

from app import db, forget, org, retention
from app.agent import access, tools
from app.config import get_settings
from app.connectors import base, runner, truth
from app.connectors.base import Maps
from app.connectors.jira import JiraConnector
from app.ingest import fold, resolve, structural
from app.ingest.normalize import Artifact
from app.sentinel import live

PEOPLE = """
people:
  - {name: Alice Ng, email: alice@acme.example, role: Software Engineer, accounts: {jira: A1}}
  - {name: Bob Roy, email: bob@acme.example, role: Software Engineer, accounts: {jira: B1}}
  - {name: Priya Shah, email: priya@acme.example, role: Product Manager, accounts: {jira: P1}}
"""
SOURCES = {
    "slack": {"channels": {"support": "bug-support"}, "visibility": "everyone"},
    "jira": {
        "channel": "bug-tickets",
        "visibility": "everyone",
        "customer_pattern": r"Customer: ([^\n]+)",
    },
    "github": {"visibility": "everyone"},
}
CACHES = (
    get_settings,
    org.roster,
    org.accounts,
    org.source_audiences,
    org.unknown_speakers,
    org.emails,
    org.email_domains,
)
HOUR = 3600.0


@pytest.fixture
def org_mode(tmp_path, monkeypatch):
    people = tmp_path / "people.yaml"
    people.write_text(PEOPLE, encoding="utf-8")
    monkeypatch.setenv("YAAN_DATA_MODE", "org")
    monkeypatch.setenv("DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setattr(org, "PEOPLE_FILE", people)
    for cached in CACHES:
        cached.cache_clear()
    org._hints.clear()
    yield tmp_path
    for cached in CACHES:
        cached.cache_clear()
    org._hints.clear()


def user(account: str) -> dict:
    return {"accountId": account, "displayName": account}


class FakeJira:
    """A Jira Cloud project, on a clock of its own: tickets are filed, renamed, moved and
    commented on, and the REST calls the connector makes read them."""

    def __init__(self) -> None:
        self.now = dt.datetime(2026, 11, 2, 9, tzinfo=dt.UTC).timestamp()
        self.tickets: dict[str, dict] = {}
        self.calls: Counter = Counter()

    def stamp(self, at: float | None = None) -> str:
        when = dt.datetime.fromtimestamp(self.now if at is None else at, dt.UTC)
        return when.strftime("%Y-%m-%dT%H:%M:%S.000+0000")

    def file(self, key: str, title: str, assignee: str | None = None, text: str = "") -> None:
        self.tickets[key] = {
            "title": title,
            "text": text,
            "status": "To Do",
            "created": self.now,
            "updated": self.now,
            "assignee": assignee,
            "log": [],
            "comments": [],
        }

    def edit(self, key: str, **fields) -> None:
        self.tickets[key].update(fields, updated=self.now)

    def move(self, key: str, by: str, old: str = "To Do", new: str = "Done") -> None:
        t = self.tickets[key]
        t["status"] = new
        ids = {"To Do": "1", "Done": "3"}
        change = {"field": "status", "fromString": old, "toString": new}
        change |= {"from": ids[old], "to": ids[new]}
        row = {"id": f"{key}{len(t['log'])}", "created": self.stamp(), "author": user(by)}
        t["log"].append(row | {"items": [change]})
        t["updated"] = self.now

    def comment(self, key: str, by: str, text: str) -> None:
        t = self.tickets[key]
        body = {"type": "paragraph", "content": [{"type": "text", "text": text}]}
        row = {"id": f"c{len(t['comments'])}", "author": user(by), "body": body}
        t["comments"].append(row | {"created": self.stamp(), "updated": self.stamp()})
        t["updated"] = self.now

    def handle(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        self.calls[path.rsplit("/", 1)[-1]] += 1
        if path.endswith("/status"):
            kinds = {"1": "new", "3": "done"}
            rows = [{"id": i, "statusCategory": {"key": k}} for i, k in kinds.items()]
            return httpx.Response(200, json=rows)
        if path.endswith("/search/jql"):
            minutes = re.search(r'updated >= "-(\d+)m"', request.url.params["jql"])
            floor = self.now - int(minutes[1]) * 60
            found = [(k, t) for k, t in self.tickets.items() if t["updated"] >= floor]
            issues = [{"key": k, "fields": self.fields(t)} for k, t in found]
            return httpx.Response(200, json={"isLast": True, "issues": issues})
        ticket = self.tickets[path.split("/")[-2]]
        if path.endswith("/changelog"):
            return httpx.Response(200, json={"values": ticket["log"], "total": len(ticket["log"])})
        rows = ticket["comments"]
        return httpx.Response(200, json={"comments": rows, "total": len(rows)})

    def fields(self, t: dict) -> dict:
        return {
            "summary": t["title"],
            "description": t["text"] or None,
            "created": self.stamp(t["created"]),
            "updated": self.stamp(t["updated"]),
            "reporter": user("P1"),
            "assignee": user(t["assignee"]) if t["assignee"] else None,
            "components": [],
            "issuetype": {"name": "Bug"},
            "status": {
                "name": t["status"],
                "statusCategory": {"key": "done" if t["status"] == "Done" else "new"},
            },
        }


class World:
    """Jira, the worker's rounds over it, and what Yaan makes of the events they bring."""

    def __init__(self, monkeypatch) -> None:
        self.jira = FakeJira()
        self.events: dict[str, list[dict]] = {}  # artifact id -> its events now
        self.writes: Counter = Counter()
        self.chat: list[dict] = []
        maps = Maps(product="Acme", default_person=None, sources=SOURCES)
        client = httpx.Client(
            base_url="https://acme.atlassian.net", transport=httpx.MockTransport(self.jira.handle)
        )
        self.connector = JiraConnector("", "", "", "OPS", "yaan_org", maps=maps, client=client)
        monkeypatch.setattr(time, "time", lambda: self.jira.now)
        monkeypatch.setattr(live, "ingest_batch", self.ingest)
        self.versions: dict[str, int] = {}  # what the graph says is in, and at which version
        monkeypatch.setattr(
            live,
            "versions",
            lambda graph, ids: {i: self.versions[i] for i in ids if i in self.versions},
        )
        monkeypatch.setattr(live, "mark_versions", lambda found, graph: self.versions.update(found))
        monkeypatch.setattr(runner, "remember_cursor", lambda c, mine, graph: None)
        monkeypatch.setattr(forget, "blocked", lambda artifacts, graph: {})
        monkeypatch.setattr(runner, "prepare", lambda graph, connectors=None: {})
        monkeypatch.setattr(runner, "deliver", lambda connectors, graph: ([], []))
        monkeypatch.setattr(live, "derive_if_due", lambda graph: None)
        monkeypatch.setattr(live, "algorithms_if_due", lambda graph: None)
        monkeypatch.setattr(retention, "run_if_due", lambda graph: None)
        channel = {"id": "bug-tickets", "name": "bug-tickets", "kind": "bug"}
        found = type("R", (), {"rows": [channel]})
        monkeypatch.setattr(db, "run", lambda name, params=None, **k: found)

    def ingest(self, items, graph=None, workers=1):
        for a, events, _ in items:
            self.writes[a.id] += 1
            self.events[a.id] = events or []
        return [{"alerts": [], "freshness_lag_ms": 1, "stages_ms": {}} for _ in items]

    def rounds(self, seconds: float = 60, every: float = 30) -> None:
        for _ in range(max(1, int(seconds // every))):
            self.jira.now += every
            report = runner.sync([self.connector], "yaan_org")
            assert not report["waiting"] and not report["dead"], report

    def wait(self, hours: float) -> None:
        self.jira.now += hours * HOUR

    def say(self, kind: str, issue: str, words: str, by: str = "alice@acme.example") -> None:
        """Someone says it in chat; the event is what extraction makes of the message."""
        n = len(self.chat)
        self.chat.append(
            {
                "type": kind,
                "issue": issue,
                "quote": words,
                "speaker": org.eid_for(by),
                "artifact_id": f"msg:slack-{n}",
                "id": f"evt:chat-{n}",
                "ts_ms": int(self.jira.now * 1000),
                "product": "Acme",
                "channel": "bug-support",
                "confidence": 0.9,
            }
        )

    def yaan(self) -> dict[str, dict]:
        """Every issue as the fold writes it, by its id."""
        ticketed = [
            {**e, "id": f"{aid}#{n}"} for aid, es in self.events.items() for n, e in enumerate(es)
        ]
        res = resolve.resolve([*ticketed, *self.chat], {}, strict=True)
        people = org.roster()
        ctx = fold.Context(
            roles={eid: p["role"] for eid, p in people.items()},
            customers={c["id"] for c in org.customers_named(ticketed)},
            active={"Acme": set(people)},
            prs={},
        )
        self.rows, _ = fold.rebuild(res, ctx)
        return {i["id"]: i for i in self.rows["upsert_issues"]}


@pytest.fixture
def world(org_mode, monkeypatch):
    return World(monkeypatch)


OPS_1 = "iss:Acme:jira-OPS-1"


def test_whoever_closes_a_ticket_in_jira_closes_it(world):
    """A teammate who is not the assignee moved it to Done. Jira allowed it, so it is done: no
    policy refuses it, and nobody gets a conflict alert."""
    world.jira.file("OPS-1", "Export drops rows", assignee="A1")
    world.rounds()
    world.wait(72)
    world.jira.move("OPS-1", by="B1")
    world.rounds()
    issue = world.yaan()[OPS_1]
    assert (issue["current_status"], issue["tracker_status"]) == ("resolved", "done")
    assert world.rows["link_conflicts_with"] == []
    [done] = [c for c in world.rows["upsert_claims"] if c["value"] == "resolved"]
    assert (done["authority"], done["authority_rule"]) == ("authorized", "tracker")


def test_a_renamed_or_reassigned_ticket_is_still_itself(world):
    world.jira.file("OPS-1", "Timeouts", assignee="A1")
    world.rounds()
    world.wait(1)
    world.jira.edit("OPS-1", title="Search p99 above 8 s for large tenants", assignee="B1")
    world.rounds()
    world.wait(3)
    world.jira.move("OPS-1", by="B1")
    world.rounds()
    [issue] = world.yaan().values()  # one issue, not one per title
    assert issue["title"] == "Search p99 above 8 s for large tenants"
    assert issue["current_status"] == "resolved"
    assert issue["current_assignee"] == org.eid_for("bob@acme.example")


def test_tickets_that_share_a_title_are_separate(world):
    world.jira.file("OPS-1", "Login fails", assignee="A1")
    world.wait(1)
    world.jira.file("OPS-2", "Login fails", assignee="B1")
    world.jira.move("OPS-1", by="A1")
    world.rounds()
    found = world.yaan()
    assert found[OPS_1]["current_status"] == "resolved"
    assert found["iss:Acme:jira-OPS-2"]["current_status"] == "reported"
    assert all(i["reopen_count"] == 0 for i in found.values())  # filed, not "back again"


def test_a_reopened_ticket_is_open_again(world):
    world.jira.file("OPS-1", "Export drops rows")
    world.wait(1)
    world.jira.move("OPS-1", by="A1")
    world.wait(1)
    world.jira.move("OPS-1", by="P1", old="Done", new="To Do")
    world.rounds()
    issue = world.yaan()[OPS_1]
    assert (issue["current_status"], issue["tracker_status"]) == ("reopened", "open")


def test_chat_about_a_ticket_finds_it_by_key_and_both_states_show(world):
    world.jira.file("OPS-1", "Export drops rows", assignee="A1")
    world.jira.file("OPS-7", "Import drops rows", assignee="A1")
    world.rounds()
    world.wait(1)
    world.say("issue_resolved", "OPS-1", "OPS-1 is fixed on main")
    found = world.yaan()
    assert set(found) == {OPS_1, "iss:Acme:jira-OPS-7"}  # no issue called "OPS-1"
    assert found[OPS_1]["current_status"] == "resolved"  # what the team says
    assert found[OPS_1]["tracker_status"] == "open"  # what Jira says: nobody moved it yet
    assert found["iss:Acme:jira-OPS-7"]["current_status"] == "reported"


def test_a_bug_reported_in_chat_then_filed_is_one_issue(world):
    world.say("issue_reported", "Slow export", "We have a 'Slow export' bug", "bob@acme.example")
    [before] = world.yaan()
    world.wait(1)
    world.jira.file("OPS-1", "Slow export", assignee="A1")
    world.wait(1)
    world.jira.move("OPS-1", by="A1")
    world.rounds()
    world.say("issue_reported", "slow export", "customers hit the slow export bug")
    [issue] = world.yaan().values()
    assert issue["id"] == before  # links and alerts about it still point at it
    assert issue["ticket"] == "jira:OPS-1" and issue["tracker_status"] == "done"
    assert issue["current_status"] == "reopened"  # settled, then reported by name again


def test_customers_are_the_ones_the_tracker_names(world):
    """D149: `customer_pattern` was read and then led nowhere: a team had no customers at all.
    A ticket makes one, chat finds it by name, and a name only chat gives makes none."""
    world.jira.file("OPS-1", "Export drops rows", text="Seen since Monday.\nCustomer: Hooli, Inc.")
    world.rounds()
    world.say("issue_reported", "Login loops", "'Login loops' for hooli inc and Initech")
    world.chat[-1]["customer"] = "hooli inc and Initech"
    titles = {i["id"]: i["title"] for i in world.yaan().values()}
    linked = {titles[r["issue_id"]]: r["customer_id"] for r in world.rows["link_reported_by"]}
    hooli = org.customer_id("Hooli Inc")
    assert linked == {"Export drops rows": hooli, "Login loops": hooli}
    assert len(world.rows["link_reported_by"]) == 2  # nothing for Initech
    assert "hooli" not in hooli  # ids go to logs and tombstones: no words in them


def test_after_any_history_yaan_says_what_jira_says(world):
    """D154: the daily check, on random days in a tracker: tickets filed (some of them as done
    already, or sharing a title), renamed, reassigned, commented on, closed and reopened by
    anyone, and chat about them in between."""
    rnd = random.Random(7)
    keys = [f"OPS-{n}" for n in range(1, 13)]
    world.jira.file("OPS-99", "Imported as done")  # and never touched: no change says so
    world.jira.tickets["OPS-99"]["status"] = "Done"
    for step in range(160):
        jira, key = world.jira, rnd.choice(keys)
        world.wait(rnd.random() * 3)
        if key not in jira.tickets:
            jira.file(key, rnd.choice(["Login fails", "Slow export", f"Bug {step}"]), "A1")
            jira.tickets[key]["status"] = rnd.choice(["To Do", "To Do", "Done"])
            continue
        status, by = jira.tickets[key]["status"], rnd.choice(["A1", "B1", "P1"])
        roll = rnd.random()
        if roll < 0.4:
            jira.move(key, by, old=status, new="To Do" if status == "Done" else "Done")
        elif roll < 0.6:
            jira.edit(key, title=rnd.choice(["Login fails", f"Renamed {step}"]), assignee=by)
        elif roll < 0.8:
            jira.comment(key, by, "any news?")
        else:
            kind = rnd.choice(["issue_resolved", "issue_reopened", "issue_reported"])
            world.say(kind, rnd.choice([key, "Login fails"]), f"{key} or the login one")
        if step % 5 == 0:
            world.rounds(30)
    world.rounds()
    world.wait(1)
    says = {i["ticket"]: i["tracker_status"] for i in world.yaan().values() if i.get("ticket")}
    jira = {f"jira:{k}": "done" if t["status"] == "Done" else "open"
            for k, t in world.jira.tickets.items()}  # fmt: skip
    assert {k: "open" if v == "open" else "done" for k, v in says.items()} == jira
    assert {s.ref: s.state for s in world.connector.states(0)} == jira


def test_the_check_tells_a_gap_from_a_difference_and_from_silence(world, monkeypatch):
    now, day = 100 * truth.DAY_MS, truth.DAY_MS
    row = lambda ref, state, age: truth.State(ref, state, 1, now - age)  # noqa: E731
    found = [
        row("jira:OPS-1", "done", day),
        row("jira:OPS-2", "done", day),  # Yaan still has it open
        row("jira:OPS-3", "open", day),  # Yaan never heard of it
        row("jira:OPS-4", "open", 60_000),  # a minute ago: the next round brings it
    ]
    have = {"jira:OPS-1": "done", "jira:OPS-2": "open"}
    monkeypatch.setattr(truth, "ours", lambda refs, graph: have)

    class Down:
        name = "github"

        def states(self, since_ms):
            raise base.ConnectorError("GitHub GET /pulls: 401")

    tool = type("T", (), {"name": "jira", "states": lambda self, since_ms: found})()
    silent = type("T", (), {"name": "slack"})()  # nothing to compare
    out = truth.check([tool, Down(), silent], "yaan_org", now_ms=now)
    jira = out["sources"]["jira"]
    assert (jira["compared"], jira["agree"], jira["missing"], jira["differ"]) == (3, 1, 1, 1)
    assert jira["differing"] == [{"id": "jira:OPS-2", "tool": "done", "yaan": "open"}]
    assert jira["missing_ids"] == ["jira:OPS-3"]
    assert "401" in out["sources"]["github"]["error"] and set(out["sources"]) == {"jira", "github"}
    assert truth.last("yaan_org") == out and "2 in jira" in truth.warning(out)
    assert truth.run_if_due([tool], "yaan_org", now_ms=now + 1000) is None
    soon = now + truth.AFTER_AN_ERROR_MS  # GitHub couldn't be asked: not a day until the next try
    assert truth.run_if_due([tool], "yaan_org", now_ms=soon) is not None
    assert truth.run_if_due([tool], "yaan_org", now_ms=2 * soon - now) is None  # once a day
    have |= {"jira:OPS-2": "done", "jira:OPS-3": "open", "jira:OPS-4": "open"}
    fine = truth.run_if_due([tool], "yaan_org", now_ms=now + 2 * day)
    assert truth.warning(fine) is None and fine["sources"]["jira"]["agree"] == 4


def test_an_unchanged_ticket_costs_no_more_calls(world):
    """The window overlaps by an hour, so each round's list holds what the last ones held: its
    comments and history are read once, not every 30 seconds."""
    world.jira.file("OPS-1", "Slow dashboard", assignee="A1")
    for n in range(20):
        world.wait(0.1)
        world.jira.comment("OPS-1", "A1", f"note {n}")
    world.rounds()
    world.jira.calls.clear()
    world.rounds(30 * 60)
    assert world.jira.calls == {"jql": 60}


def test_a_new_comment_on_an_old_ticket_does_not_bring_the_old_ones_back(world):
    """D150: a version was forgotten a day after the cursor passed it, so the old comments a
    ticket's window returned were written (and read by the model) again every round."""
    world.jira.file("OPS-1", "Slow dashboard", assignee="A1")
    for n in range(20):
        world.wait(0.1)
        world.jira.comment("OPS-1", "A1", f"note {n}")
    world.rounds()
    world.wait(24 * 7)
    world.rounds()
    world.writes.clear()
    world.jira.comment("OPS-1", "B1", "any news?")
    world.rounds(90 * 60)
    ticket, comment = "msg:jira-OPS-1-created", "msg:jira-OPS-1-comment-c20"
    assert world.writes == {ticket: 1, comment: 1}  # the ticket changed too: its last update


# --- pull requests ---------------------------------------------------------------------------
DAY = 86_400_000


def pull(history, *, merged=False, state="open", reviews=()) -> Artifact:
    return Artifact(
        id="pr:github-acme-app-7",
        kind="pr",
        product_hint="Acme",
        ts_ms=DAY,
        ts_iso="1970-01-02T00:00:00Z",
        author_eid=org.eid_for("alice@acme.example"),
        title="Retry failed webhooks",
        text="Adds a retry with backoff.",
        url="https://github.com/acme/app/pull/7",
        raw_ref="github:acme/app#7",
        meta={
            "repo": "acme/app",
            "number": 7,
            "state": state,
            "merged": merged,
            "history": history,
            "reviews": [
                {
                    "state": s,
                    "login": "bob",
                    "reviewer_eid": org.eid_for("bob@acme.example"),
                    "comment": "",
                    "ts_ms": at,
                    "ts_iso": "x",
                }
                for s, at in reviews
            ],
        },
    )


def steps(pr: Artifact) -> list[tuple]:
    return [(d["value"], d["valid_from_ms"] // DAY, d["ts_inferred"]) for d in
            structural.pr_status_chain(pr)]  # fmt: skip


def test_a_pull_request_is_merged_when_it_was_merged(org_mode):
    """Approved on day 3, merged on day 20: it was not merged on day 3."""
    merge = {"value": "merged", "ts_ms": 20 * DAY, "by": "eid_x"}
    approved = [("APPROVED", 3 * DAY)]
    known = pull([merge], merged=True, state="closed", reviews=approved)
    assert steps(known) == [("open", 1, False), ("approved", 3, False), ("merged", 20, False)]
    assert structural.pr_status_chain(known)[-1]["_who"] == "eid_x"
    guessed = pull(None, merged=True, state="closed", reviews=approved)  # HERB says no time
    assert steps(guessed)[-1] == ("merged", 3, True)


def test_a_pull_request_closed_and_reopened_keeps_both_and_a_late_review_changes_nothing(org_mode):
    history = [
        {"value": "closed", "ts_ms": 4 * DAY, "by": None},
        {"value": "open", "ts_ms": 6 * DAY, "by": None},
        {"value": "merged", "ts_ms": 9 * DAY, "by": None},
    ]
    late = [("APPROVED", 8 * DAY), ("CHANGES_REQUESTED", 12 * DAY)]
    assert [s[:2] for s in steps(pull(history, merged=True, state="closed", reviews=late))] == [
        ("open", 1),
        ("closed", 4),
        ("open", 6),
        ("approved", 8),
        ("merged", 9),
    ]


# --- on the real server ----------------------------------------------------------------------
@pytest.mark.db
@pytest.mark.model
def test_a_pull_request_read_again_keeps_only_the_states_its_record_gives(org_mode, empty_graph):
    org.prepare(empty_graph, "Acme", SOURCES)
    approved = [("APPROVED", 3 * DAY)]
    live.ingest_artifact(pull(None, merged=True, state="closed", reviews=approved), empty_graph)

    def states():
        return db.run_text(
            "MATCH (d:Decision {topic: 'pr:github-acme-app-7/status'}) RETURN d.value AS value,"
            " d.valid_from_ms AS since, d.valid_to_ms AS until ORDER BY since LIMIT 10",
            label="states",
            graph=empty_graph,
        ).rows

    assert [(s["value"], s["since"]) for s in states()][-1] == ("merged", 3 * DAY + 1)  # a guess
    merge = {"value": "merged", "ts_ms": 20 * DAY, "by": org.eid_for("bob@acme.example")}
    again = pull([merge], merged=True, state="closed", reviews=approved)
    live.ingest_artifact(again, empty_graph, replace=True)
    assert states() == [
        {"value": "open", "since": DAY, "until": 3 * DAY},
        {"value": "approved", "since": 3 * DAY, "until": 20 * DAY},
        {"value": "merged", "since": 20 * DAY, "until": None},
    ]
    assert truth.ours([again.id, "pr:x"], empty_graph) == {again.id: "merged"}


@pytest.mark.db
@pytest.mark.model
def test_a_meeting_is_taken_in_and_read_by_who_was_there(org_mode, empty_graph):
    """D152: the live path refused every transcript Meet and Zoom brought."""
    org.prepare(empty_graph, "Acme", SOURCES)
    alice, bob = org.eid_for("alice@acme.example"), org.eid_for("bob@acme.example")
    a = Artifact(
        id="mtg:zoom-1",
        kind="meeting",
        product_hint="Acme",
        ts_ms=DAY,
        ts_iso="1970-01-02T00:00:00Z",
        participants=[alice],
        title="Export triage",
        text="Alice Ng: The CSV export times out again.",
        raw_ref="zoom:1",
        meta={"document_type": "Zoom transcript"},
    )
    out = live.ingest_artifact(a, empty_graph)
    assert out["events"] == [] and out["llm_cost_usd"] == 0  # searched and quoted, not extracted
    assert live.versions(empty_graph, [a.id, "mtg:zoom-9"]) == {a.id: None}
    live.mark_versions({a.id: 7}, empty_graph)  # taken in whole, at its source's version (D150)
    assert live.versions(empty_graph, [a.id]) == {a.id: 7}
    assert access.Access(alice, empty_graph).allowed({a.id}) == {a.id}
    assert access.Access(bob, empty_graph).allowed({a.id}) == set()
    found = tools.search_artifacts("export times out", product_id="Acme", graph=empty_graph)
    assert found["evidence_ids"] == [a.id]
    unknown = a.model_copy(update={"id": "mtg:zoom-2", "participants": []})
    with pytest.raises(live.LiveError, match="nobody in this meeting"):
        live.ingest_artifact(unknown, empty_graph)


@pytest.mark.db
@pytest.mark.model
def test_a_ticket_keeps_its_key_and_what_the_tracker_says_in_the_graph(org_mode, empty_graph):
    org.prepare(empty_graph, "Acme", SOURCES)
    alice, bob = org.eid_for("alice@acme.example"), org.eid_for("bob@acme.example")

    def message(part: str, ts: int, by: str, text: str) -> Artifact:
        return Artifact(
            id=base.synthetic_id("msg", "jira", f"OPS-1-{part}"),
            kind="message",
            product_hint="Acme",
            channel_id="bug-tickets",
            ts_ms=ts,
            ts_iso="1970-01-02T00:00:00Z",
            author_eid=by,
            text=text,
            raw_ref=f"jira:OPS-1:{part}",
            meta={"channel_name": "bug-tickets"},
        )

    def tell(kind: str, a: Artifact, title: str, replace: bool = False) -> None:
        about = {"issue": title, "person": alice, "ticket": "jira:OPS-1", "customer": "Hooli"}
        event = base.structured_event(kind, a, a.text, a.author_eid, **about)
        out = live.ingest_artifact(a, empty_graph, events=[event], replace=replace)
        assert not out["dropped"]

    tell("issue_reported", message("created", DAY, alice, "Jira OPS-1 'Timeouts'"), "Timeouts")
    renamed = message("created", DAY, alice, "Jira OPS-1 'Search is slow'")
    tell("issue_reported", renamed, "Search is slow", replace=True)
    moved = message("change-1", 2 * DAY, bob, "Jira OPS-1 'Search is slow' moved to Done")
    tell("issue_resolved", moved, "Search is slow")
    rows = db.run_text(
        "MATCH (i:Issue) RETURN i.id AS id, i.title AS title, i.ticket AS ticket,"
        " i.current_status AS status, i.tracker_status AS tracker ORDER BY id LIMIT 5",
        label="issues",
        graph=empty_graph,
    ).rows
    assert rows == [
        {
            "id": OPS_1,
            "title": "Search is slow",
            "ticket": "jira:OPS-1",
            "status": "resolved",
            "tracker": "done",
        }
    ]
    assert truth.ours(["jira:OPS-1", "jira:OPS-9", "pr:x"], empty_graph) == {"jira:OPS-1": "done"}
    # the customer it names counts in a ranking, for whoever may read the ticket (D149)
    hooli = org.customer_id("Hooli")
    [top] = tools.rank("issues_reported", "Acme", graph=empty_graph)["ranking"]
    assert (top["id"], top["name"], top["n"]) == (hooli, "Hooli", 1)
    [issue] = tools.list_issues("Acme", company="hooli", graph=empty_graph)["issues"]
    assert (issue["ticket"], issue["tracker_status"]) == ("jira:OPS-1", "done")
    assert access.Access(bob, empty_graph).allowed({hooli}) == {hooli}
    assert access.Access(bob, empty_graph).allowed({org.customer_id("Initech")}) == set()
    # and goes with the last ticket that named it
    forget.forget([message("created", 0, alice, "").id, moved.id], empty_graph)
    left = db.run_text("MATCH (c:Customer) RETURN count(c) AS n LIMIT 1", graph=empty_graph,
                       label="customers").rows  # fmt: skip
    assert left == [{"n": 0}]
