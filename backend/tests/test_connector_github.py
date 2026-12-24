"""The GitHub connector (17.4) against httpx's mock transport: no network, no token. Payload
shapes follow GitHub's REST API (pulls, pull reviews, issue comments)."""

import json
from pathlib import Path

import httpx
import pytest

from app import db
from app.connectors import github, runner
from app.connectors.base import Maps

MAPS = Maps(
    product="VizForce",
    default_person="eid_bd791efc",
    sources={"github": {"people": {"hannah-gh": "eid_9e9883de"}}},
)
REPO = "acme/yaan-demo-sandbox"
PULLS = [
    {
        "number": 2,
        "title": "Revert PR# 1: Fix CSV export timeout",
        "body": "[synthetic demo] Reverting while we investigate.",
        "state": "open",
        "merged_at": None,
        "created_at": "2027-03-15T10:00:00Z",
        "updated_at": "2027-03-15T10:00:00Z",
        "html_url": f"https://github.com/{REPO}/pull/2",
        "user": {"login": "someone"},
    },
    {
        "number": 1,
        "title": "Fix CSV export timeout",
        "body": "[synthetic demo] Streams the export in chunks.",
        "state": "closed",
        "merged_at": "2027-03-13T02:00:00Z",
        "created_at": "2027-03-13T00:53:20Z",
        "updated_at": "2027-03-13T02:00:00Z",
        "html_url": f"https://github.com/{REPO}/pull/1",
        "user": {"login": "hannah-gh"},
    },
]
REVIEWS = {
    1: [
        {
            "state": "APPROVED",
            "body": "[synthetic demo · as Bob Johnson (eid_b7702c98)] LGTM",
            "submitted_at": "2027-03-13T01:00:00Z",
            "user": {"login": "hannah-gh"},
        },
        {"state": "PENDING", "body": "", "submitted_at": None, "user": {"login": "x"}},
    ],
    2: [],
}


def handler(posted):
    def handle(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.method == "GET" and path == f"/repos/{REPO}/pulls":
            return httpx.Response(200, json=PULLS)
        if request.method == "GET" and path.endswith("/reviews"):
            return httpx.Response(200, json=REVIEWS[int(path.split("/")[-2])])
        if request.method == "POST" and path.endswith("/comments"):
            n = int(path.split("/")[-2])
            posted.append((n, json.loads(request.content)["body"]))
            url = f"https://github.com/{REPO}/pull/{n}#c{len(posted)}"
            return httpx.Response(201, json={"html_url": url})
        if request.method == "GET" and path.endswith("/comments"):
            n = int(path.split("/")[-2])
            mine = [(i, body) for i, (m, body) in enumerate(posted, 1) if m == n]
            url = f"https://github.com/{REPO}/pull/{n}#c"
            return httpx.Response(200, json=[{"html_url": f"{url}{i}", "body": b} for i, b in mine])
        return httpx.Response(404, json={"message": "Not Found"})

    return handle


@pytest.fixture
def conn():
    posted: list = []
    client = httpx.Client(base_url=github.API, transport=httpx.MockTransport(handler(posted)))
    c = github.GitHubConnector("t", REPO, "lore_demo", MAPS, client=client)
    c.posted = posted
    return c


def test_prs_come_in_with_herbs_shape_and_reviews(conn):
    items = {i.artifact.meta["number"]: i for i in conn.fetch(0)}
    pr = items[1].artifact
    assert pr.id == "pr:synthetic-github-acme-yaan-demo-sandbox-1" and pr.kind == "pr"
    assert pr.author_eid == "eid_9e9883de" and pr.url.endswith("/pull/1")
    assert (pr.meta["state"], pr.meta["merged"]) == ("closed", True)
    assert pr.meta["reviews"] == [
        {
            "state": "APPROVED",
            "login": "hannah-gh",
            "reviewer_eid": "eid_b7702c98",  # the persona in the review's label
            "comment": "[synthetic demo · as Bob Johnson (eid_b7702c98)] LGTM",
            "ts_ms": github.ms("2027-03-13T01:00:00Z"),
            "ts_iso": "2027-03-13T01:00:00Z",
        }
    ]
    assert items[1].updated_ms == github.ms("2027-03-13T02:00:00Z")
    assert items[2].artifact.title.startswith("Revert PR# 1")  # the linker's REVERTS pattern
    assert [i.artifact.meta["number"] for i in conn.fetch(github.ms("2027-03-14T00:00:00Z"))] == [
        2
    ]  # since cursor


def test_a_prs_history_is_githubs_own_events_and_a_read_goes_on_after_a_rate_limit():
    """D148: who merged, closed or reopened it, and when. A read stopped by a rate limit keeps
    what it has: starting over, a big first read would meet the same limit for ever."""
    event = lambda kind, at, login: {  # noqa: E731
        "event": kind,
        "created_at": f"2027-03-{at}Z",
        "actor": {"login": login} if login else None,
    }
    events = [
        event("closed", "13T01:00:00", "hannah-gh"),
        event("reopened", "13T01:20:00", "hannah-gh"),
        event("labeled", "13T01:30:00", "hannah-gh"),
        event("merged", "13T02:00:00", "merge-bot"),
        event("closed", "13T02:00:00", "merge-bot"),  # GitHub closes it as it merges it
    ]
    calls, limited = [], [True]

    def handle(request):
        path = request.url.path
        calls.append(path.removeprefix(f"/repos/{REPO}"))
        if path.endswith("/pulls"):
            return httpx.Response(200, json=PULLS)
        if path.endswith("/issues/1/events"):
            if limited.pop() if limited else False:
                return httpx.Response(429, headers={"retry-after": "60"}, json={"message": "wait"})
            return httpx.Response(200, json=events)
        if path.endswith("/events"):  # a token that may not read them
            return httpx.Response(403, json={"message": "Resource not accessible"})
        if path.endswith("/files"):
            changed = ["src/billing/api/pay.py", "src/billing/api/tax.py", "tests/billing/t.py"]
            return httpx.Response(200, json=[{"filename": f} for f in changed])
        return httpx.Response(200, json=[])

    client = httpx.Client(base_url=github.API, transport=httpx.MockTransport(handle))
    c = github.GitHubConnector("t", REPO, "lore_demo", MAPS, client=client)
    with pytest.raises(github.base.RateLimited):
        c.fetch(0)
    assert calls.count("/pulls/2/reviews") == 1
    pr = {i.artifact.meta["number"]: i.artifact for i in c.fetch(0)}
    assert calls.count("/pulls/2/reviews") == 1  # read before the limit: not again
    assert [(h["value"], h["ts_ms"], h["by"]) for h in pr[1].meta["history"]] == [
        ("closed", github.ms("2027-03-13T01:00:00Z"), "eid_9e9883de"),
        ("open", github.ms("2027-03-13T01:20:00Z"), "eid_9e9883de"),
        ("merged", github.ms("2027-03-13T02:00:00Z"), "eid_bd791efc"),
    ]
    assert pr[2].meta["history"] == []  # open, and no events to read: nothing happened to it
    assert pr[1].meta["paths"] == ["src/billing/api"]  # the part of the code it changed (D152)


def test_the_daily_check_reads_the_list_only(conn):
    """D154: how every changed pull request stands, in one call."""
    states = {s.ref: s.state for s in conn.states(0)}
    assert states == {conn.pr_id(1): "merged", conn.pr_id(2): "open"}
    assert [s.ref for s in conn.states(github.ms("2027-03-14T00:00:00Z"))] == [conn.pr_id(2)]


def test_a_merge_time_needs_no_events(conn):
    """A token that can't read a PR's events still gets the merge from the PR itself."""
    [merged] = [i.artifact for i in conn.fetch(0) if i.artifact.meta["number"] == 1]
    at = github.ms("2027-03-13T02:00:00Z")
    assert merged.meta["history"] == [{"value": "merged", "ts_ms": at, "by": None}]


def test_comments_go_on_the_targeted_pr_or_the_issues_fix_pr(conn, monkeypatch):
    rows = [{"id": conn.pr_id(1), "url": "u"}, {"id": "pr:github_com_salesforce_x_pull_3"}]
    monkeypatch.setattr(github.db, "run", lambda name, params, **k: type("R", (), {"rows": rows}))
    ref = conn.post(
        {"id": "a1", "kind": "ticket_comment", "target_id": "iss:VizForce:1", "draft": "Regressed."}
    )
    assert ref == f"https://github.com/{REPO}/pull/1#c1" and conn.posted[0][0] == 1
    assert (
        conn.posted[0][1].startswith("### Yaan Sentinel · Follow-up")
        and "- Regressed." in (conn.posted[0][1])
    )
    conn.post({"id": "a2", "kind": "doc_fix", "target_id": conn.pr_id(2), "draft": "Note."})
    assert conn.posted[-1][0] == 2 and "Correction" in conn.posted[-1][1]
    # the same action again (a retry): its comment is found by its marker, not posted twice
    again = conn.post({"id": "a2", "kind": "doc_fix", "target_id": conn.pr_id(2), "draft": "Note."})
    assert again == f"https://github.com/{REPO}/pull/2#c2" and len(conn.posted) == 2
    assert conn.link(conn.pr_id(7)) == ("PR #7", f"https://github.com/{REPO}/pull/7")
    assert conn.link("pr:github_com_salesforce_x_pull_3") is None  # HERB's: no sandbox url
    assert (
        conn.post({"id": "a3", "kind": "notify_owner", "target_id": "eid_1", "draft": "x"}) is None
    )


def test_a_ticket_comment_goes_to_every_tool_that_holds_it(monkeypatch):
    class Tool:
        def __init__(self, name):
            self.name = name

        def post(self, action, resolve=None):
            return f"https://{self.name}/{action['id']}"

    marked = []

    def run(name, params=None, **k):
        if name == "actions_to_send":
            return type(
                "R",
                (),
                {
                    "rows": [
                        {"id": "a1", "kind": "ticket_comment", "target_id": "iss:1"},
                        {"id": "a2", "kind": "notify_owner", "target_id": "eid_1"},
                    ]
                },
            )
        marked.extend(params["rows"])
        return type("R", (), {"rows": []})

    monkeypatch.setattr(db, "run", run)
    sent, _ = runner.deliver([Tool("jira"), Tool("github")], "lore_demo")
    assert [(s["id"], s["via"]) for s in sent] == [("a1", "jira,github"), ("a2", "jira")]
    assert sent[0]["ref"] == "https://jira/a1 https://github/a1"


@pytest.mark.db
def test_issue_fix_prs_finds_the_fixing_pr(empty_graph):
    text = (Path(__file__).parent / "fixtures" / "agent_company.cypher").read_text(encoding="utf-8")
    db.run_text(text, label="agent_company", graph=empty_graph, readonly=False)
    rows = db.run(
        "issue_fix_prs", {"issue_id": "iss:Widget:abc", "limit": 5}, graph=empty_graph
    ).rows
    assert [r["id"] for r in rows] == ["pr:w1"]


@pytest.mark.db
def test_issue_report_ids_lists_the_reporting_messages(empty_graph):
    text = (Path(__file__).parent / "fixtures" / "agent_company.cypher").read_text(encoding="utf-8")
    db.run_text(text, label="agent_company", graph=empty_graph, readonly=False)
    rows = db.run(
        "issue_report_ids", {"issue_id": "iss:Widget:abc", "limit": 5}, graph=empty_graph
    ).rows
    assert [r["id"] for r in rows] == ["msg:r1"]


def test_an_unchanged_list_costs_a_304_and_reviews_are_all_read():
    """D132: conditional requests (a 304 doesn't count against GitHub's rate limit), and
    reviews past the first 100 (they were cut there)."""
    calls = []
    many = [{"id": n, "user": {"login": "hannah-gh"}, "state": "COMMENTED", "body": "ok",
             "submitted_at": "2027-03-15T11:00:00Z"} for n in range(130)]  # fmt: skip

    def handle(request: httpx.Request) -> httpx.Response:
        calls.append((request.url.path, request.headers.get("if-none-match")))
        if request.url.path.endswith("/pulls"):
            if request.headers.get("if-none-match") == '"v1"':
                return httpx.Response(304)
            return httpx.Response(200, json=PULLS[:1], headers={"etag": '"v1"'})
        page = int(request.url.params.get("page", 1))
        return httpx.Response(200, json=many[(page - 1) * 100 : page * 100])

    client = httpx.Client(transport=httpx.MockTransport(handle), base_url="https://api.github.com")
    c = github.GitHubConnector("t", REPO, "lore_demo", MAPS, client=client)
    first = c.fetch(0)
    assert len(first[0].artifact.meta["reviews"]) == 130
    again = c.fetch(0)
    assert [i.artifact.id for i in again] == [i.artifact.id for i in first]
    pulls = [h for path, h in calls if path.endswith("/pulls")]
    assert pulls == [None, '"v1"']  # the second list was a 304, answered from the cache
