"""Linear connector (D090; checked against the live API, D145): issues in, comments out.

Linear states a ticket's facts outright, so like Jira each issue becomes messages in the bug
channel `connectors.yaml` maps (`linear.channel`), with deterministic events and no LLM:
- the issue's creation -> `issue_reported` (title, customer ids in the description, assignee);
- a move into a state of type completed -> `issue_resolved`, canceled or duplicate ->
  `issue_dismissed`, out of those -> `issue_reopened`: each at its time and by whoever made it,
  from the issue's history (D148). An automation has no name there: the assignee stands for it.
  Where the history can't be read, only the current state counts (completedAt / canceledAt);
- a comment -> a message the extractor reads like any other.
Every event carries the issue's key, which is its identity here (D148, like Jira's).
Out: a ticket comment on an issue a Linear issue reported, or any draft aimed at one of its
messages, becomes a comment on the issue (rendered as Markdown, which Linear comments take).

Auth: `LINEAR_API_KEY`, a personal API key, sent as `Authorization: <key>` with no "Bearer".
`LINEAR_TEAM` is the team key (the "ENG" of ENG-12) that scopes what is read.

Docs (retrieved 2026-10-18):
- https://linear.app/developers/graphql (endpoint, Authorization header)
- https://linear.app/developers/pagination (first / after, pageInfo { hasNextPage endCursor })
- https://linear.app/developers/filtering (`gt` on date fields)
- Linear's published schema, https://github.com/linear/linear/blob/master/packages/sdk/src/schema.graphql
  (Issue and Comment fields, IssueFilter.updatedAt, CommentCreateInput.issueId accepting an
  issue identifier like "LIN-123", CommentPayload, WorkflowState.type)
- IssueHistory (createdAt, actor, fromState, toState; retrieved 2026-12-25 from two clients
  generated from that schema, docs.rs/linear-cli and docs.rs/lineark-sdk; not yet run against
  the live API)
"""

import re
from typing import Any

import httpx

from app import db
from app.connectors import base, render, truth
from app.connectors.base import ConnectorError, Item, Maps
from app.connectors.experimental import HttpConnector, to_iso, to_ms

API = "https://api.linear.app"

ISSUES = """
query Issues($filter: IssueFilter, $after: String) {
  issues(first: 50, after: $after, orderBy: updatedAt, filter: $filter) {
    nodes {
      id identifier title description url createdAt updatedAt completedAt canceledAt
      creator { id }
      assignee { id }
      state { name type }
      comments(first: 100) { nodes { id body createdAt updatedAt user { id } } }
    }
    pageInfo { hasNextPage endCursor }
  }
}
"""
# its own query per changed issue: nested in ISSUES it would pass Linear's complexity limit
HISTORY = """
query History($id: String!) {
  issue(id: $id) {
    history(first: 100) {
      nodes { id createdAt actor { id } fromState { name type } toState { name type } }
    }
  }
}
"""
SETTLED = {  # WorkflowState.type -> what moving into it means
    "completed": "issue_resolved",
    "canceled": "issue_dismissed",
    "duplicate": "issue_dismissed",
}
STATES = """
query States($filter: IssueFilter, $after: String) {
  issues(first: 100, after: $after, orderBy: updatedAt, filter: $filter) {
    nodes { identifier createdAt updatedAt state { type } }
    pageInfo { hasNextPage endCursor }
  }
}
"""
VIEWER = "query { viewer { id } }"
COMMENT = """
mutation CommentCreate($input: CommentCreateInput!) {
  commentCreate(input: $input) { success comment { id url } }
}
"""
ID = re.compile(r"([A-Z][A-Z0-9]*-\d+)-")  # the issue key after the id prefix


class LinearConnector(HttpConnector):
    name = "linear"
    label = "Linear"

    def __init__(
        self,
        api_key: str,
        team: str,
        graph: str,
        maps: Maps | None = None,
        client: httpx.Client | None = None,
    ):
        self.team = team
        self._own: str | None = None
        super().__init__(
            graph,
            maps,
            client
            or httpx.Client(
                base_url=API,
                timeout=20,
                headers={"Authorization": api_key, "Content-Type": "application/json"},
            ),
        )

    def _gql(self, query: str, variables: dict[str, Any] | None = None) -> dict[str, Any]:
        out = self._req("POST", "/graphql", json={"query": query, "variables": variables or {}})
        if out.get("errors"):  # GraphQL reports failures with status 200
            raise ConnectorError(
                f"Linear GraphQL: {out['errors'][0].get('message', out['errors'])}"
            )
        return out["data"]

    def who(self, account: str | None, text: str = "") -> str:
        """The person a Linear user plays; "self" in the map is the key's own user."""
        own = None
        if "self" in (self.maps.source("linear").get("people") or {}):
            if self._own is None:
                self._own = self._gql(VIEWER)["viewer"]["id"]
            own = self._own
        return self.maps.person("linear", account, text, own)

    def ident_of(self, artifact_id: str) -> str | None:
        prefix = base.id_prefix("msg", "linear")
        m = ID.match(artifact_id.removeprefix(prefix)) if artifact_id.startswith(prefix) else None
        return m.group(1) if m else None

    # --- reading ---------------------------------------------------------------------------
    def fetch(self, since_ms: int) -> list[Item]:
        channel_name = self.channel_name()
        flt: dict[str, Any] = {"team": {"key": {"eq": self.team}}}
        if since_ms:
            flt["updatedAt"] = {"gt": to_iso(since_ms)}
        items: list[Item] = []
        after = None
        while True:
            page = self._gql(ISSUES, {"filter": flt, "after": after})["issues"]
            for issue in page["nodes"]:
                items += self.kept.get(
                    issue["id"],
                    issue["updatedAt"],
                    lambda issue=issue: self.normalize(issue, channel_name, self.moves(issue)),
                )
            if not page["pageInfo"]["hasNextPage"]:
                self.kept.done()
                return items
            after = page["pageInfo"]["endCursor"]

    def states(self, since_ms: int) -> list[truth.State]:
        """Every issue changed since then and whether it is done, from the list alone (D154)."""
        flt = {"team": {"key": {"eq": self.team}}, "updatedAt": {"gt": to_iso(since_ms)}}
        out, after = [], None
        while True:
            page = self._gql(STATES, {"filter": flt, "after": after})["issues"]
            for i in page["nodes"]:
                state = "done" if (i.get("state") or {}).get("type") in SETTLED else "open"
                ref = f"linear:{i['identifier']}"
                out.append(truth.State(ref, state, to_ms(i["createdAt"]), to_ms(i["updatedAt"])))
            if not page["pageInfo"]["hasNextPage"]:
                return out
            after = page["pageInfo"]["endCursor"]

    def moves(self, issue: dict[str, Any]) -> list[dict[str, Any]]:
        """Every change of state that settles or reopens the issue, oldest first: what it means,
        the states' names, when, and who made it (None: an automation)."""
        try:
            found = (self._gql(HISTORY, {"id": issue["id"]}).get("issue") or {}).get("history")
        except ConnectorError as e:
            if base.not_now(e):
                raise
            found = None

        def move(part: str, kind: str, to: str, at: str, by: str | None = None) -> dict[str, Any]:
            return {"part": part, "kind": kind, "to": to, "at": at, "by": by}

        if found is None:  # no history for this key: the state it is in now
            state = issue.get("state") or {}
            kind = SETTLED.get(state.get("type"))
            at = issue.get("completedAt" if kind == "issue_resolved" else "canceledAt")
            return [move("state", kind, state["name"], at)] if kind and at else []
        out = []
        for h in found["nodes"]:
            old, new = h.get("fromState") or {}, h.get("toState") or {}
            if not new or old.get("type") == new.get("type"):
                continue
            kind = SETTLED.get(new.get("type"))
            if not kind and old.get("type") in SETTLED:
                kind = "issue_reopened"
            if kind:
                actor = (h.get("actor") or {}).get("id")
                by = self.who(actor) if actor else None
                out.append(move(f"change-{h['id']}", kind, new["name"], h["createdAt"], by))
        out.sort(key=lambda m: to_ms(m["at"]))
        settled = bool(out) and out[-1]["kind"] != "issue_reopened"
        now = SETTLED.get((issue.get("state") or {}).get("type"))
        if now and not settled:  # no move says so: created as done, or imported (D154)
            at = issue.get("completedAt" if now == "issue_resolved" else "canceledAt")
            out.append(move("state", now, issue["state"]["name"], at or issue["createdAt"]))
        return out

    def normalize(
        self, issue: dict[str, Any], channel_name: str, moves: list[dict[str, Any]]
    ) -> list[Item]:
        key, title = issue["identifier"], issue["title"]
        description = (issue.get("description") or "").strip()
        reporter = self.who((issue.get("creator") or {}).get("id"), description)
        assignee = self.who(issue["assignee"]["id"]) if issue.get("assignee") else None
        customers = self.maps.customers("linear", f"{title}\n{description}")
        created = to_ms(issue["createdAt"])
        ticket = f"linear:{key}"  # the issue's identity, whatever its title (D148)
        head = f"Linear {key} '{title}'"
        text = (
            f"{description}\n{head} reported"
            + (f" for {', '.join(customers)}" if customers else "")
            + (f", assigned to @{assignee}." if assignee else ".")
        )
        a = self.message(f"{key}-created", created, reporter, text, channel_name, linear_key=key)
        quote = text[text.index(head) :].split("\n")[0]
        events = [
            base.structured_event(
                "issue_reported",
                a,
                quote,
                reporter,
                issue=title,
                customer="; ".join(customers) or None,
                person=assignee,
                ticket=ticket,
            )
        ]
        # its version is the issue's last change, so a new title or assignee comes in too
        items = [Item(a, updated_ms=max(created, to_ms(issue["updatedAt"])), events=events)]

        for m in moves:
            who = m["by"] or assignee or reporter
            line = f"Linear {key} '{title}' moved to {m['to']}"
            b = self.message(
                f"{key}-{m['part']}",
                to_ms(m["at"]),
                who,
                f"{base.tag()}{line} by @{who}.",
                channel_name,
                linear_key=key,
            )
            event = base.structured_event(m["kind"], b, line, who, issue=title, ticket=ticket)
            items.append(Item(b, updated_ms=to_ms(m["at"]), events=[event]))
        for c in issue["comments"]["nodes"]:
            body = (c.get("body") or "").strip()
            who = self.who((c.get("user") or {}).get("id"), body)
            items.append(
                Item(
                    self.message(
                        f"{key}-comment-{c['id']}",
                        to_ms(c["createdAt"]),
                        who,
                        f"{body}\n(on Linear {key} '{title}')",
                        channel_name,
                        linear_key=key,
                    ),
                    updated_ms=to_ms(c["updatedAt"]),
                )
            )
        return items

    # --- writing ---------------------------------------------------------------------------
    def link(self, artifact_id: str) -> render.Link | None:
        """A Linear-held artifact's label (the issue's url isn't derivable from its key)."""
        key = self.ident_of(artifact_id)
        return (f"Linear {key}", None) if key else None

    def post(self, action: dict[str, Any], resolve: render.Resolve | None = None) -> str | None:
        target = action.get("target_id") or ""
        key = self.ident_of(target)
        if key is None and action["kind"] == "ticket_comment" and target.startswith("iss:"):
            rows = db.run(
                "issue_report_ids", {"issue_id": target, "limit": 5}, graph=self.graph
            ).rows
            key = next((k for r in rows if (k := self.ident_of(r["id"]))), None)
        if key is None:
            return None
        body = render.markdown(action, resolve or self.link)
        # CommentCreateInput.issueId takes a UUID or an identifier like "ENG-12"
        out = self._gql(COMMENT, {"input": {"issueId": key, "body": body}})["commentCreate"]
        if not out["success"]:
            raise ConnectorError(f"Linear: commentCreate on {key} reported success=false")
        return out["comment"]["url"]
