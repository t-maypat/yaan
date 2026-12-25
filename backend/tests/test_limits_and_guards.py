"""The limits and guards the December review asked for (D153): what one answer may read, one
budget for every door, a statement whose strings hold comments, and the demo's policy file."""

import json
import threading
from types import SimpleNamespace

import pytest

from app import backup, limits, llm, mcp_server, org
from app.agent import access, graph_query, loop, tools
from app.config import REPO_ROOT


# --- what one answer may read ---
def long_answer(monkeypatch, text: str, turns: int = 7) -> tuple[dict, list[int]]:
    """An answer that calls a tool on every turn, each result long, through the real guard on a
    prompt's size (llm.worst_case, measured as llm.converse measures it)."""
    asked: list[int] = []

    def converse(*, system, messages, tools, **_):
        size = len(system) + len(json.dumps(messages)) + len(json.dumps(tools))
        llm.worst_case("claude-haiku-5-5", size, 8_000)  # raises past the limit
        asked.append(size)
        done = len(asked) > turns
        uses = [] if done else [{"id": f"t{len(asked)}", "name": "list_prs", "input": {}}]
        said = json.dumps({"answer_markdown": "Nothing.", "citations": [], "abstain": True})
        thought = {"type": "text", "text": said if done else "x" * 1500}
        numbers = dict.fromkeys(
            ("input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens"), 0
        )
        return SimpleNamespace(tool_uses=uses, text=said, content=[thought], cached=False,
                               model="claude-haiku-5-5", cost_usd=0.0, **numbers)  # fmt: skip

    monkeypatch.setattr(llm, "converse", converse)
    monkeypatch.setattr(loop, "call_tool", lambda *a: {"text": text})
    monkeypatch.setattr(tools, "only_product", lambda graph=None: None)
    return loop.answer("What happened to everything?", "W", graph="g"), asked


LONG = {
    "plain": "x" * 80_000,
    "quotes": '"id": "msg:1", ' * 6_000,
    "another alphabet": "Экспорт снова не работает. " * 3_000,
}


@pytest.mark.parametrize("kind", LONG)
def test_a_long_answer_never_ends_in_an_error(monkeypatch, kind):
    """Finding 22: five long results passed the limit on a prompt's size, and the question ended
    in an error after its earlier turns were paid for. Quotes and other alphabets count for more."""
    monkeypatch.setattr(org, "active", lambda: True)
    out, asked = long_answer(monkeypatch, LONG[kind])
    assert out["abstain"] and len(asked) == 8
    limit = llm.PROMPT_LIMIT_TOKENS * llm.CHARS_PER_TOKEN_WORST
    assert max(asked) <= limit - loop.ANSWER_RESERVE + 7 * 1_800  # its own words between results
    assert out["trace"][0].get("error") is None  # the first ones were read


def test_the_demo_reads_as_it_always_did(monkeypatch):
    """Its cached turns are keyed on the bytes: nothing is cut but at one result's own limit."""
    out, asked = long_answer(monkeypatch, "x" * 40_000, turns=3)
    grew = [b - a for a, b in zip(asked, asked[1:], strict=False)]
    assert len(set(grew)) == 1 and grew[0] > 40_000
    with pytest.raises(llm.LLMError, match="cheap-price limit"):  # the guard itself still stands
        long_answer(monkeypatch, "x" * 80_000)


def test_a_result_is_cut_to_what_it_takes_in_the_request():
    for text in ("plain " * 100, 'say "yes" ' * 100, "यान " * 100):
        for room in (10, 250, 10_000):
            kept = loop.cut_to(text, room)
            assert loop.as_sent(kept) <= room and text.startswith(kept)
            assert kept == text or loop.as_sent(text[: len(kept) + 1]) > room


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
