"""Lists longer than an answer can hold (D149): the newest that match the question, every match
counted, and only over what the asker may see. A complete list is as it always was."""

import json

import pytest

from app import db, org
from app.agent import access, loop, tools


@pytest.fixture
def org_mode(monkeypatch):
    monkeypatch.setattr(org, "active", lambda: True)


def rows(n: int, status=lambda k: "reported" if k % 3 else "resolved") -> list[dict]:
    """A light index of n issues, newest first, as issue_index.cypher returns them."""
    found = [{"id": f"iss:W:{k}", "status": status(k), "companies": []} for k in range(1, n + 1)]
    return found[::-1]


def test_the_newest_matches_are_picked_and_all_of_them_counted(monkeypatch):
    monkeypatch.setattr(db, "run_all", lambda name, params, **k: rows(900))
    unresolved = lambda r: (r["status"] == "reported", r["status"])  # noqa: E731
    p = tools.pick("issue_index", "W", unresolved, None, None)
    assert p.ids[:3] == ["iss:W:899", "iss:W:898", "iss:W:896"] and len(p.ids) == tools.LIST_CAP
    assert (p.total, p.counts, p.whole) == (600, {"reported": 600}, True)
    assert "the newest 200 of 600 are listed" in tools.newest_note(200, p, 200)["truncated"]


def test_a_signed_in_askers_list_is_picked_and_counted_over_theirs(monkeypatch):
    """Hidden issues neither take a visible one's place nor show up in a count."""
    monkeypatch.setattr(db, "run_all", lambda name, params, **k: rows(900))
    asked = []

    def allowed(ids: set[str]) -> set[str]:
        asked.append(len(ids))
        return {i for i in ids if int(i.rpartition(":")[2]) <= 30}  # the old ones only

    p = tools.pick("issue_index", "W", lambda r: (True, r["status"]), allowed, None)
    assert p.ids[0] == "iss:W:30" and p.total == 30 and sum(p.counts.values()) == 30
    assert max(asked) <= tools.CHECK_STEP
    monkeypatch.setattr(tools, "CHECK_MAX", 500)
    some = tools.pick("issue_index", "W", lambda r: (True, r["status"]), lambda ids: ids, None)
    assert not some.whole and "at least" in tools.newest_note(200, some, 200)["truncated"]


def test_a_complete_list_says_nothing_new():
    assert tools.newest_note(12, None, 12) == {}
    assert tools.newest_note(3, tools.Picked(["a", "b", "c"], 3, {}, True), 3) == {}


def test_a_list_too_big_for_one_result_keeps_its_newest_rows(org_mode):
    """The loop used to cut the JSON at 60,000 characters: the end of it, the newest rows."""
    said = [{"quote": f"claim {n}", "ts": n} for n in range(40)]
    found = [{"id": n, "text": "x" * 1500, "history": list(said)} for n in range(60)]
    kept = tools.fit(found, lambda r: r["id"], "history")
    assert len(json.dumps(kept)) < loop.MAX_RESULT_CHARS
    assert 20 < len(kept) < 60 and [r["id"] for r in kept] == list(range(60 - len(kept), 60))
    [first, *rest] = kept[0]["history"]
    assert first == said[0] and rest == said[-11:] and kept[0]["history_left_out"] == 28


def test_the_demos_lists_are_never_reshaped():
    """Its cached answers are keyed on them, byte for byte."""
    found = [{"id": n, "text": "x" * 1500, "history": []} for n in range(60)]
    assert tools.fit(found, lambda r: r["id"], "history") is found


# --- on the real server ----------------------------------------------------------------------
@pytest.fixture
def busy(empty_graph, monkeypatch):
    """Twelve issues and pull requests, one a second, every third settled, in a graph whose
    lists hold five; the first report of each is a message, odd ones in a private channel."""
    monkeypatch.setattr(tools, "LIST_CAP", 5)
    db.run_text(
        "CREATE (w:Product:Entity {id: 'W', name: 'W'}),"
        " (c:Customer:Entity {id: 'cust:hooli', name: 'Hooli'}),"
        " (open:Channel {id: 'ch-open', name: 'support'}),"
        " (shut:Channel {id: 'ch-shut', name: 'secret'})"
        " WITH w, c, open, shut UNWIND range(1, 12) AS n"
        " CREATE (i:Issue:Entity {id: 'iss:W:' + toString(n), title: 'Bug ' + toString(n),"
        "   reported_ms: n * 1000,"
        "   current_status: CASE WHEN n % 3 = 0 THEN 'resolved' ELSE 'reported' END})"
        "   -[:IN_PRODUCT]->(w),"
        " (m:Message:Artifact {id: 'msg:' + toString(n), kind: 'message', ts_ms: n * 1000,"
        "   channel_id: CASE WHEN n % 2 = 0 THEN 'ch-open' ELSE 'ch-shut' END}),"
        " (i)-[:REPORTED_IN]->(m),"
        " (d:Decision {id: 'dec:' + toString(n), kind: 'issue_status', value: 'reported',"
        "   valid_from_ms: n * 1000})-[:AFFECTS]->(i),"
        " (pr:PR:Artifact {id: 'pr:' + toString(n), kind: 'pr', number: n,"
        "   title: 'Change ' + toString(n), ts_ms: n * 1000, external: false,"
        "   current_status: CASE WHEN n % 3 = 0 THEN 'merged' ELSE 'open' END})"
        "   -[:IN_PRODUCT]->(w),"
        " (l:Link:Artifact {id: 'url:' + toString(n), kind: 'link', ts_ms: n * 1000,"
        "   url: 'https://x/' + toString(n)})"
        "   -[:IN_PRODUCT]->(w)",
        label="busy",
        graph=empty_graph,
        readonly=False,
    )
    db.run_text(
        "MATCH (m:Message), (c:Channel) WHERE m.channel_id = c.id CREATE (m)-[:IN_CHANNEL]->(c)",
        label="busy channels",
        graph=empty_graph,
        readonly=False,
    )
    db.run_text(
        "MATCH (i:Issue), (c:Customer) WHERE i.reported_ms IN [2000, 11000]"
        " CREATE (i)-[:REPORTED_BY]->(c)",
        label="busy customers",
        graph=empty_graph,
        readonly=False,
    )
    return empty_graph


def numbers(found: list[dict]) -> list[int]:
    return [int(r["id"].rpartition(":")[2]) for r in found]


@pytest.mark.db
def test_what_is_still_open_is_answered_from_the_newest(busy):
    out = tools.list_issues("W", "unresolved", graph=busy)
    assert numbers(out["issues"]) == [5, 7, 8, 10, 11]  # in time order, as a short list is
    assert out["counts_by_status"] == {"reported": 8}
    assert "the newest 5 of 8 are listed" in out["truncated"]
    assert out["cypher"] == ["product_issues.cypher", "issue_index.cypher"]
    all_ = tools.list_issues("W", graph=busy)
    assert all_["counts_by_status"] == {"reported": 8, "resolved": 4}
    settled = tools.list_issues("W", "resolved", graph=busy)  # four: they fit, nothing to say
    assert numbers(settled["issues"]) == [3, 6, 9, 12] and "truncated" not in settled


@pytest.mark.db
def test_a_long_list_filters_by_customer_and_by_date(busy):
    hooli = tools.list_issues("W", company="hooli", graph=busy)
    assert numbers(hooli["issues"]) == [2, 11] and hooli["counts_by_status"] == {"reported": 2}
    assert "truncated" not in hooli  # both that match are listed
    then = tools.list_issues("W", as_of_ms=7500, graph=busy)
    assert numbers(then["issues"]) == [3, 4, 5, 6, 7]
    assert then["counts_by_status"] == {"reported": 7}


@pytest.mark.db
def test_a_long_list_of_pull_requests(busy):
    out = tools.list_prs("W", "open", graph=busy)
    assert numbers(out["prs"]) == [5, 7, 8, 10, 11] and out["counts_by_status"] == {"open": 8}
    assert tools.list_prs("W", "merged", graph=busy)["prs"][0]["number"] == 3
    assert "counts_by_status" not in tools.list_prs("W", "merged", graph=busy)


@pytest.mark.db
def test_an_askers_long_list_holds_only_what_they_may_see(busy, monkeypatch):
    seen = access.Access("eid_1", busy, access.Policy(("secret",)))
    scope = tools.Scope("W", None, busy, seen.reach(), seen.allowed)
    out, hidden = seen.redact(loop.call_tool("list_issues", {"product_id": "W"}, scope))
    assert numbers(out["issues"]) == [4, 6, 8, 10, 12] and hidden == set()
    assert out["counts_by_status"] == {"reported": 4, "resolved": 2}  # of the six in the open


@pytest.mark.db
def test_links_past_the_cap_are_the_newest(busy, monkeypatch):
    real = db.run_capped
    monkeypatch.setattr(
        db, "run_capped", lambda name, params, *, cap, **k: real(name, params, cap=5, **k)
    )
    out = tools.links_shared("W", graph=busy)
    assert numbers(out["links"]) == list(range(1, 13)) and "newest" in out["truncated"]
