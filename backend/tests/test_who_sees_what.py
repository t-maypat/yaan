"""What leaves the API, to whom (D147). The December review found two side doors past the
permission filter (`/entity`, the evidence graph), a way to sign in as someone else behind the
bundled proxy, leavers who kept their access, and Slack guests answered as staff. No database:
the graph's rows are faked; the filter, the routes, the agent loop and sign-in are the real ones."""

import base64
import inspect
import json

import pytest
from fastapi.testclient import TestClient

from app import auth, db, llm, main, org
from app.agent import access, loop, tools
from app.config import get_settings
from app.connectors import base, slack
from app.connectors.base import Maps

PEOPLE = """
people:
  - {name: Priya Shah, id: eid_0000a001, email: priya@acme.example, role: VP, admin: true}
  - {name: Vic Ode, id: eid_0000a002, email: vic@acme.example, role: Contractor}
"""
PRIYA, VIC = "eid_0000a001", "eid_0000a002"
PRIVATE, PUBLIC = "msg:slack-C9-1", "msg:slack-C1-2"
SECRET = "we underpaid Globex and want this kept quiet"
ISSUE = "iss:Acme:abc"


class Rows:
    def __init__(self, rows):
        self.rows, self.stats = rows, {}


@pytest.fixture
def acme(tmp_path, monkeypatch):
    """Org mode, two people, one public and one private message. `rows[query]` may be a list or a
    function of the parameters; a query nobody faked returns nothing."""
    people = tmp_path / "people.yaml"
    people.write_text(PEOPLE, encoding="utf-8")
    monkeypatch.setenv("YAAN_DATA_MODE", "org")
    monkeypatch.setenv("DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setattr(org, "PEOPLE_FILE", people)
    caches = (get_settings, org.roster, org.accounts, org.emails, org.source_audiences, base.maps)
    for cached in caches:
        cached.cache_clear()
    channels = {PRIVATE: ("leads", "private"), PUBLIC: ("support", "public")}

    def places(params):
        return [
            {
                "id": i,
                "kind": "message",
                "channel_id": c,
                "channel": c,
                "visibility": v,
                "repo": None,
            }
            for i, (c, v) in channels.items()
            if i in params["ids"]
        ]

    rows = {
        "artifact_access": places,
        "derived_sources": lambda p: [
            {"id": i, "source": s} for i in p["ids"] if i == ISSUE for s in (PRIVATE, PUBLIC)
        ],
        "channel_access": [
            {"id": "leads", "name": "leads", "visibility": "private"},
            {"id": "support", "name": "support", "visibility": "public"},
        ],
    }

    def run(name, params=None, **_):
        found = rows.get(name, [])
        return Rows(found(params) if callable(found) else found)

    monkeypatch.setattr(db, "run", run)
    monkeypatch.setattr(org, "source_audiences", lambda: {})
    yield rows
    for cached in caches:
        cached.cache_clear()


def signed_in(who: str) -> TestClient:
    return TestClient(main.app, headers={"Authorization": f"Bearer {auth.issue(who)}"})


# --- every route ------------------------------------------------------------------------------
# Who each route answers. `viewer`: graph data, through for_viewer. `self`: acts as the signed-in
# person. `admin`: admins only. `open`: nothing of the graph's, or its own secret. A new route
# fails the test until it is added here on purpose.
ROUTES = {
    "/artifact/{artifact_id:path}": "viewer",
    "/decision/{subject_id}/lineage": "viewer",
    "/decision/{subject_id}/belief": "viewer",
    "/entity/{entity_id}": "viewer",
    "/alerts": "viewer",
    "/alerts/detail": "viewer",
    "/ask": "self",
    "/alerts/approve": "self",
    "/alerts/dismiss": "self",
    "/me": "self",
    "/graph/health": "admin",
    "/eval/latest": "admin",
    "/admin/overview": "admin",
    "/admin/audit": "admin",
    "/admin/dead/retry": "admin",
    "/admin/tokens/revoke": "admin",
    "/products": "open",  # names an admin configured
    "/query/{name}": "open",  # the query files, public anyway
    "/demo/injections": "open",
    "/demo/inject/{name}": "open",
    "/demo/reset": "open",
    "/auth/session": "open",
    "/ingest/artifact": "open",
    "/hooks/{source}": "open",
    "/metrics": "open",  # signs in on its own
    "/health": "open",
}
NO_SIGN_IN = {"/auth/session", "/ingest/artifact", "/hooks/{source}", "/metrics", "/health"}


def test_every_route_says_who_may_read_it():
    routes = {r.path: r.endpoint for r in main.app.routes if getattr(r, "endpoint", None)}
    ours = {p: f for p, f in routes.items() if f.__module__ == "app.main"}
    assert set(ours) == set(ROUTES)
    for path, who in ROUTES.items():
        source = inspect.getsource(ours[path])
        if who == "viewer":
            assert "for_viewer(" in source, f"{path} must filter what it returns"
        if who == "admin":
            assert "admin_only(" in source, f"{path} is for admins"
        if path not in NO_SIGN_IN:
            assert path.startswith(main.API_PREFIXES), f"{path} would skip sign-in"


# --- the two side doors -------------------------------------------------------------------------
def test_an_issue_keeps_a_private_reports_words_from_people_who_cant_read_it(acme):
    """The issue is visible through its public mention, but its description is the first report's
    quote, and that report is private."""
    props = {
        "id": ISSUE,
        "title": "Ledger mismatch",
        "description": SECRET,
        "aliases": ["the Globex thing"],
    }
    acme["entity_card"] = [{"labels": ["Issue"], "props": props, "rels": ["REPORTED_IN"]}]
    vic = signed_in(VIC)
    assert vic.get(f"/artifact/{PRIVATE}").status_code == 404
    seen = vic.get(f"/entity/{ISSUE}")
    assert seen.status_code == 200 and seen.json()["properties"]["title"] == "Ledger mismatch"
    assert SECRET not in seen.text and "Globex" not in seen.text
    # someone who may read every source gets the whole card
    acme["viewer_member_channels"] = [{"id": "leads"}]
    assert SECRET in signed_in(PRIYA).get(f"/entity/{ISSUE}").text


def test_the_evidence_graph_leaves_out_what_the_asker_cant_see(acme, monkeypatch):
    """The `subgraph` event reads the graph again, past the filter on tool results: a public
    message about a pull request showed the title of that PR in a private repository."""
    hidden_pr, title = "pr:github-acme-secret-88", "Prepare the sale to Globex"
    text = "Heads up: we agreed to merge PR #88 this week"
    acme["get_artifact"] = [
        {"id": PUBLIC, "kind": "message", "title": None, "url": None, "text": text, "fields": []}
    ]
    acme["artifact_texts"] = [
        {"id": PUBLIC, "title": None, "url": None, "text": text, "chunks": []}
    ]
    edge = {"src_id": PUBLIC, "src_label": "message", "src_name": PUBLIC, "rel": "ABOUT"}
    acme["evidence_subgraph"] = [
        edge | {"dst_id": hidden_pr, "dst_label": "pr", "dst_name": title},
        edge | {"dst_id": "Acme", "dst_label": "product", "dst_name": "Acme"},
    ]
    answer = {
        "answer_markdown": "The team agreed to merge PR #88 this week [1].",
        "citations": [
            {"n": 1, "artifact_id": PUBLIC, "quote": "we agreed to merge PR #88 this week"}
        ],
        "abstain": False,
    }
    turns = [
        [{"type": "tool_use", "id": "t", "name": "get_artifact", "input": {"artifact_id": PUBLIC}}],
        [{"type": "text", "text": json.dumps(answer)}],
    ]
    monkeypatch.setattr(
        llm,
        "converse",
        lambda **_: llm.Turn(turns.pop(0), "end_turn", "stub", 1, 1, 0, 0, 0.0, False, None),
    )
    sent = {}
    loop.answer(
        "What about PR #88?", graph="g", viewer_id=VIC, on_event=lambda n, d: sent.update({n: d})
    )
    assert title not in json.dumps(sent)
    assert [n["id"] for n in sent["subgraph"]["nodes"]] == [PUBLIC, "Acme"]
    assert [e["target"] for e in sent["subgraph"]["edges"]] == ["Acme"]


# --- who you are ------------------------------------------------------------------------------
def through_the_bundled_proxy(email: str, sent: dict[str, str]) -> dict[str, str]:
    """What oauth2-proxy forwards with docker-compose.yml's settings (PASS_BASIC_AUTH and
    PREFER_EMAIL_TO_USER, read in its legacy_options.go at v7.6.0 and v7.15.6): it sets and
    strips these headers, and passes every other one from the browser on, X-Forwarded-Email too."""
    pair = base64.b64encode(f"{email}:s3cret".encode()).decode()
    own = {
        "authorization",
        "x-forwarded-user",
        "x-forwarded-groups",
        "x-forwarded-preferred-username",
    }
    kept = {k: v for k, v in sent.items() if k.lower() not in own}
    return kept | {"Authorization": f"Basic {pair}", "X-Forwarded-User": email}


def test_nobody_can_name_themselves_through_the_sign_in_proxy(acme, monkeypatch):
    monkeypatch.setenv("YAAN_AUTH", "header")
    monkeypatch.setenv("YAAN_AUTH_PROXY_SECRET", "s3cret")
    get_settings.cache_clear()
    web = TestClient(main.app)
    spoof = {"X-Forwarded-Email": "priya@acme.example"}
    for sent in ({}, spoof):
        me = web.get("/me", headers=through_the_bundled_proxy("vic@acme.example", sent)).json()
        assert me["you"]["id"] == VIC and me["admin"] is False
        got = web.get("/admin/audit", headers=through_the_bundled_proxy("vic@acme.example", sent))
        assert got.status_code == 403


def test_a_leaver_is_out_once_people_yaml_drops_them(acme):
    vic = signed_in(VIC)
    browser = TestClient(main.app)
    token = {"Authorization": f"Bearer {auth.issue(VIC)}"}
    assert browser.post("/auth/session", headers=token).status_code == 200
    assert vic.get("/me").status_code == browser.get("/me").status_code == 200
    org.PEOPLE_FILE.write_text(PEOPLE.rsplit("  - ", 1)[0], encoding="utf-8")
    org.roster.cache_clear()  # what the restart that applies an edit does
    assert "no longer listed" in vic.get("/me").json()["detail"]
    assert browser.get("/me").status_code == 401  # the open browser session too
    assert TestClient(main.app).post("/auth/session", headers=token).status_code == 401


def test_org_mode_never_runs_without_sign_in(acme, monkeypatch):
    monkeypatch.setenv("YAAN_AUTH", "none")
    get_settings.cache_clear()
    refused = TestClient(main.app).get("/alerts")
    assert refused.status_code == 401 and "for the demo" in refused.json()["detail"]
    assert not auth.is_admin(None)


def test_revoking_a_token_twice_says_so(acme):
    priya = signed_in(PRIYA)
    auth.issue(VIC)
    tid = next(t["id"] for t in auth.listing() if t["person"] == VIC)
    assert priya.post("/admin/tokens/revoke", json={"id": tid}).json() == {"revoked": 1}
    again = priya.post("/admin/tokens/revoke", json={"id": tid})
    assert again.status_code == 404 and "names 0 tokens" in again.json()["detail"]


# --- Slack: guests and other companies ----------------------------------------------------------
class Workspace:
    """U1 and U2 work here, G1 is a guest, X1 came through Slack Connect, B1 is a bot."""

    def __init__(self, members, shared=False):
        self.members, self.shared, self.calls = members, shared, []

    def auth_test(self):
        return {"team_id": "T1"}

    def users_list(self, **_):
        self.calls.append("users_list")
        return {
            "members": [
                {"id": "U1", "team_id": "T1"},
                {"id": "U2", "team_id": "T1"},
                {"id": "G1", "team_id": "T1", "is_ultra_restricted": True},
                {"id": "X1", "team_id": "T2", "is_stranger": True},
                {"id": "B1", "team_id": "T1", "is_bot": True},
            ]
        }

    def conversations_info(self, channel):
        return {"channel": {"id": channel, "is_ext_shared": self.shared}}

    def conversations_list(self, **_):
        return {"channels": [{"name": "support", "id": "C1", "is_private": False}]}

    def conversations_members(self, channel, **_):
        return {"members": self.members}

    def users_info(self, user):
        return {"user": {"real_name": user}}


def ask_in_slack(client, user, monkeypatch, dm=False):
    from app import limits

    maps = Maps(
        product="Acme", default_person=None, sources={"slack": {"channels": {"support": "support"}}}
    )
    bot = slack.SlackBot.__new__(slack.SlackBot)
    bot.connector = slack.SlackConnector(client, "g", maps)
    bot.graph, bot.on_message = "g", lambda: None
    bot.per_minute, bot.per_day = limits.person_limits()
    asked, said = {}, []

    def answer(question, product, **kw):
        asked.update(kw)
        return {"answer_markdown": "Fixed.", "abstain": False, "citations": [], "hidden_sources": 1}

    monkeypatch.setattr(loop, "answer", answer)
    event = {"text": "<@UBOT> is export fixed?", "ts": "1.0", "channel": "C1", "user": user}
    (bot._direct if dm else bot._mention)(event, lambda **kw: said.append(kw["text"]))
    return asked, said[-1], bot


def test_a_channel_outsiders_read_gets_only_its_own_messages(acme, monkeypatch):
    staff_only = Workspace(["U1", "U2", "B1"])
    asked, text, _ = ask_in_slack(staff_only, "U1", monkeypatch)
    assert asked["audience"].outsiders is False and slack.OUTSIDERS not in text
    for client, user in (
        (Workspace(["U1", "G1"]), "U1"),  # staff asks, a guest reads the answer
        (Workspace(["U1", "U2"], shared=True), "U1"),  # shared with another company
        (Workspace(["U1", "U2"]), "X1"),  # the asker is from another company
    ):
        asked, text, _ = ask_in_slack(client, user, monkeypatch)
        assert asked["audience"].outsiders is True and slack.OUTSIDERS in text


def test_the_bot_doesnt_answer_an_outsiders_direct_message(acme, monkeypatch):
    for user in ("G1", "X1", "U404"):
        asked, text, _ = ask_in_slack(Workspace([]), user, monkeypatch, dm=True)
        assert asked == {} and text == slack.STAFF_ONLY
    asked, text, _ = ask_in_slack(Workspace([]), "U1", monkeypatch, dm=True)
    assert asked["viewer_id"] and "Fixed." in text


def test_who_reads_a_channel_is_kept_until_slack_says_it_changed(acme, monkeypatch):
    client = Workspace(["U1"])
    *_, bot = ask_in_slack(client, "U1", monkeypatch)
    assert bot.connector.outsiders("C1") is False and client.calls == ["users_list"]
    client.members = ["U1", "G1"]
    bot._access_changed({"type": "member_joined_channel"})
    assert bot.connector.outsiders("C1") is True


def test_when_slack_wont_say_who_is_there_the_answer_stays_narrow(acme, monkeypatch):
    from slack_sdk.errors import SlackApiError

    class Refusing(Workspace):
        def conversations_info(self, channel):
            raise SlackApiError("no", {"error": "missing_scope"})

    asked, _, _ = ask_in_slack(Refusing(["U1"]), "U1", monkeypatch)
    assert asked["audience"].outsiders is True


def test_an_audience_with_outsiders_reaches_one_channel_and_two_tools(acme, monkeypatch):
    """Public channels, sources open to the company and everything about staff stay out."""
    monkeypatch.setattr(org, "source_audiences", lambda: {"github": org.Audience("everyone")})
    scope = access.Access.audience("leads", "g", outsiders=True)
    assert scope.allowed({PRIVATE, PUBLIC, "pr:github-acme-app-1"}) == {PRIVATE}
    reach = scope.reach()
    assert reach["reach_channels"] == ["leads"] and reach["reach_sources"] == []
    assert reach["reach_meetings"] == [] and reach["reach_unchanneled"] is False
    offered = []

    def converse(tools, **_):
        offered.append([t["name"] for t in tools])
        done = {"answer_markdown": "", "citations": [], "abstain": True}
        return llm.Turn(
            [{"type": "text", "text": json.dumps(done)}],
            "end_turn",
            "stub",
            1,
            1,
            0,
            0,
            0.0,
            False,
            None,
        )

    monkeypatch.setattr(llm, "converse", converse)
    loop.answer("Who runs billing?", graph="g", audience=scope)
    assert offered == [list(tools.SEARCH_ONLY)]
