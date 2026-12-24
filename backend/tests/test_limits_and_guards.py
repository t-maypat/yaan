"""The limits and guards the December review asked for (D153): what one answer may read, one
budget for every door, a statement whose strings hold comments, and the demo's policy file."""

import json
import threading
from types import SimpleNamespace

import pytest

from app import backup, limits, mcp_server, org
from app.agent import access, graph_query, loop, tools
from app.config import REPO_ROOT


# --- what one answer may read ---
def run_tool(state: dict, size: int, monkeypatch) -> dict:
    monkeypatch.setattr(loop, "call_tool", lambda *a: {"text": "x" * size})
    turn = SimpleNamespace(tool_uses=[{"id": "t", "name": "list_prs", "input": {}}])
    return loop.run_tools(turn, state, tools.Scope("W", None, "g"))[0]


def test_an_answers_tool_results_fit_its_model_together(monkeypatch):
    """Each result was bounded and their sum was not: eight long ones filled the context, and
    the question ended in an error instead of an answer."""
    names = ("seen", "texts", "urls", "related", "facts", "hidden", "trace")
    state = {n: [] if n == "trace" else {} for n in names}
    state |= {"seen": set(), "hidden": set(), "calls": 0, "chars": 0, "graph_query_errors": 0}
    state["access"] = None
    used = 0
    for _ in range(6):
        out = run_tool(state, 80_000, monkeypatch)
        assert not out["is_error"]
        used += len(out["content"])
    assert state["chars"] == used <= loop.MAX_ANSWER_CHARS + 6 * 50  # the note on each cut one
    last = run_tool(state, 10, monkeypatch)
    assert last["is_error"] and "answer now" in last["content"]


def test_the_evaluations_longest_prompt_is_far_below_the_limit():
    """78,099 tokens (dev and held-out runs): no published answer was cut by this."""
    assert loop.MAX_ANSWER_CHARS > 78_099 * 4


# --- one budget for every door ---
def test_mcp_questions_take_the_apis_answer_slots(monkeypatch):
    slots = threading.BoundedSemaphore(1)
    monkeypatch.setattr(limits, "_shared", (slots, limits.RateLimiter(1)))
    monkeypatch.setattr(mcp_server, "ask_limiter", limits.RateLimiter(10))
    asked = []

    def answer(question, *a, **k):
        asked.append(slots.acquire(blocking=False))  # its slot is taken while it answers
        return {"answer_markdown": "x", "abstain": False, "hidden_sources": 0, "citations": [],
                "trace": []}  # fmt: skip

    monkeypatch.setattr(loop, "answer", answer)
    mcp_server.run("ask", {"question": "Who fixed it?"}, "g")
    assert asked == [False]
    with pytest.raises(loop.ToolError, match="many questions"):  # everyone's limit, one a minute
        mcp_server.run("ask", {"question": "Who fixed it?"}, "g")
    assert slots.acquire(blocking=False)  # given back both times; now the API holds it
    with pytest.raises(loop.ToolError, match="busy"):
        mcp_server.run("ask", {"question": "Who fixed it?"}, "g")
    assert len(asked) == 1
    monkeypatch.setattr(limits, "_shared", None)  # stdio: the user's own process
    mcp_server.run("ask", {"question": "Who fixed it?"}, "g")
    assert len(asked) == 2


# --- generated Cypher ---
def test_a_link_in_a_string_is_not_a_comment():
    link = "MATCH (l:Link) WHERE l.url = 'https://acme.example/a' RETURN l.id // the shared one"
    out = graph_query.check(link)
    assert "'https://acme.example/a' RETURN l.id" in out and "shared one" not in out
    assert out.endswith("LIMIT 200")
    kept = 'MATCH (n) WHERE n.t = "/* no */ \\" // no" /* yes */ RETURN n.id LIMIT 5'
    assert graph_query.check(kept) == kept.replace("/* yes */", " ")
    with pytest.raises(graph_query.Refused, match="DELETE"):  # hidden behind a string's slashes
        graph_query.check("MATCH (n) WHERE n.u = 'http://x' DELETE n")


# --- who may read what in the demo ---
def test_a_missing_policy_is_an_error_in_the_demo_not_an_open_door(monkeypatch, tmp_path):
    """The image didn't hold permissions.yaml, so in Docker its private channels were open."""
    monkeypatch.setattr(access, "POLICY", tmp_path / "permissions.yaml")
    access.policy.cache_clear()
    try:
        with pytest.raises(FileNotFoundError, match="who may read what"):
            access.policy()
        monkeypatch.setattr(org, "active", lambda: True)  # a team's comes from its own tools
        assert access.policy() == access.Policy((), "attendees")
    finally:
        access.policy.cache_clear()


def test_the_image_holds_every_config_file_the_app_reads():
    copied = [x for x in (REPO_ROOT / "Dockerfile").read_text().splitlines() if x[:4] == "COPY"]
    for name in backup.CONFIG:
        assert any(name in line.split() for line in copied), f"{name} is not in the image"


# --- forgotten stays forgotten ---
def test_a_restore_forgets_again_what_the_ledger_names(monkeypatch, tmp_path):
    from app import db, forget

    monkeypatch.setattr(forget, "ledger", lambda graph: tmp_path / "forgotten" / f"{graph}.jsonl")
    assert forget.replay("g") == {}
    forget.note("g", 1, ids=["msg:1", "msg:2"], reason="deleted in slack")
    forget.note("g", 2, person=forget.suppression_hash("eid_1"))
    forget.note("g", 3, person=forget.suppression_hash("eid_9"))
    text = forget.ledger("g").read_text(encoding="utf-8")
    assert "eid_" not in text and len(text.splitlines()) == 3  # ids of items, hashes of people
    did = []
    monkeypatch.setattr(forget, "forgotten", lambda ids, graph: {"msg:2"})  # gone in the backup
    monkeypatch.setattr(forget, "forget", lambda ids, graph, **k: did.append((ids, k["remember"])))
    people = [{"id": "eid_1"}, {"id": "eid_2"}, {"id": "eid_9"}]
    monkeypatch.setattr(db, "run_all", lambda name, params, **k: people)

    def erase(person, graph, remember=True):
        if person == "eid_9":
            raise org.OrgError("Ken is listed in people.yaml")
        did.append((person, remember))

    monkeypatch.setattr(forget, "erase_person", erase)
    out = forget.replay("g")
    assert did == [(["msg:1"], False), ("eid_1", False)]  # and not noted a second time
    assert out["items"] == 1 and out["people"] == 1 and "listed" in json.dumps(out["not_erased"])
