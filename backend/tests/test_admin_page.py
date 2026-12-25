"""The Admin page and the first-run screen get what they show (D151). The page's types were
written by hand and drifted: it read `why` where the API sends `error`, so every dead letter had
an empty reason. Here the types in frontend/src/api.ts are held against what the API returns."""

import re

import pytest
from fastapi.testclient import TestClient

from app import auth, db, main, org, snapshot
from app.agent import loop, tools
from app.config import REPO_ROOT, get_settings
from app.connectors import runner

API_TS = REPO_ROOT / "frontend" / "src" / "api.ts"


def fields(type_name: str, key: str) -> dict[str, bool]:
    """{field: required} of `key` in an exported type: `key: { a: string; b?: number }[]`."""
    text = API_TS.read_text(encoding="utf-8")
    body = text.split(f"export type {type_name} = {{", 1)[1]
    inner = re.search(rf"\n  {key}: \{{(.*?)\}}", re.sub(r"//.*", "", body), re.DOTALL)[1]
    return {name: not maybe for name, maybe in re.findall(r"(\w+)(\??):", inner)}


@pytest.fixture
def overview(monkeypatch, tmp_path):
    """The real endpoint's answer, with one of everything the page lists."""
    monkeypatch.setenv("DATA_DIR", str(tmp_path / "data"))
    get_settings.cache_clear()
    returned = re.findall(r"\bAS (\w+)", db.load_query("list_dead_letters"))
    row = dict.fromkeys(returned, "x")
    monkeypatch.setattr(db, "run", lambda *a, **k: type("R", (), {"rows": [row]}))
    monkeypatch.setattr(db, "storage", lambda: {"used_mb": 1})
    monkeypatch.setattr(db, "memory_warning", lambda *a: None)
    auth.issue("eid_0000beef", label="phone")
    runner.beat(main.graph(), healthy=False, pause_s=30, waiting="slack: down", working="jira")
    yield TestClient(main.app).get("/admin/overview").json()
    get_settings.cache_clear()


@pytest.mark.parametrize("key", ["worker", "dead_letters", "tokens", "spend"])
def test_every_field_the_admin_page_reads_is_sent(overview, key):
    sent = overview[key][0] if isinstance(overview[key], list) else overview[key]
    needed = {name for name, required in fields("AdminOverview", key).items() if required}
    assert needed and needed <= set(sent), f"{key}: {needed - set(sent)} never arrives"
    page = (API_TS.parent / "components" / "AdminPage.tsx").read_text(encoding="utf-8")
    if key == "dead_letters":  # why it failed, in full, and not only that it did
        assert "{d.error}" in page and "error" in needed


# --- the first run -----------------------------------------------------------------------------
def test_no_graph_yet_is_not_an_error(monkeypatch):
    """Before `yaan seed` or `yaan init` the web page got a database error for an answer."""

    def missing(name, *a, **k):
        raise db.QueryError(name, "lore_demo", "Invalid graph operation on empty key")

    monkeypatch.setattr(db, "run", missing)
    monkeypatch.setattr(db, "exists", lambda graph: False)
    client = TestClient(main.app, raise_server_exceptions=False)
    assert client.get("/products").json()["products"] == []
    monkeypatch.setattr(db, "exists", lambda graph: True)  # it is there and the read failed
    assert client.get("/products").status_code == 500


def test_a_missing_snapshot_says_where_the_real_ones_are(monkeypatch):
    import urllib.error

    def gone(url, timeout):
        raise urllib.error.HTTPError(url, 404, "Not Found", {}, None)

    monkeypatch.setattr(snapshot.urllib.request, "urlopen", gone)
    with pytest.raises(snapshot.SnapshotError, match=r"\(404\).*yaan/releases"):
        snapshot._read("https://github.com/t-maypat/yaan/releases/latest/download/x.tar.gz")


# --- one product, and no rankings of people -------------------------------------------------------
@pytest.fixture
def team(monkeypatch, tmp_path):
    monkeypatch.setattr(org, "active", lambda: True)
    monkeypatch.setattr(org, "PEOPLE_FILE", tmp_path / "people.yaml")
    known = {"Acme": None}
    monkeypatch.setattr(tools, "product_ids", lambda graph=None, refresh=False: frozenset(known))
    org.people_rankings.cache_clear()
    yield known
    org.people_rankings.cache_clear()


def test_a_teams_only_product_needs_no_naming(team, monkeypatch):
    asked = []
    spy = tools.Tool(tools.REGISTRY["list_prs"].spec, lambda a, s: asked.append(s.product_id) or {})
    monkeypatch.setitem(tools.REGISTRY, "list_prs", spy)
    scope = tools.Scope(None, None, "g")
    loop.call_tool("list_prs", {"product_id": ""}, scope)
    assert asked == ["Acme"]
    team["Acme Mobile"] = None
    with pytest.raises(loop.ToolError, match="one of: Acme, Acme Mobile"):
        loop.call_tool("list_prs", {"product_id": ""}, scope)
    monkeypatch.setattr(org, "active", lambda: False)
    del team["Acme Mobile"]
    assert tools.only_product("g") is None  # the demo's questions are as they were


def test_a_team_can_turn_off_rankings_of_people(team):
    org.PEOPLE_FILE.write_text("people_rankings: off\n", encoding="utf-8")
    scope = tools.Scope("Acme", None, "g")
    with pytest.raises(loop.ToolError, match="doesn't rank people"):
        loop.call_tool("rank", {"metric": "prs_merged", "product_id": ""}, scope)
    org.PEOPLE_FILE.write_text("people_rankings: sometimes\n", encoding="utf-8")
    org.people_rankings.cache_clear()
    with pytest.raises(org.OrgError, match="on or off"):
        org.people_rankings()
