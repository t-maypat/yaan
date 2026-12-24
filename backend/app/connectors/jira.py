"""Jira Cloud connector (17.5, D073-D074): tickets in, comments out. REST v3, polling.

HERB has no tracker, so Yaan extracts issue states from chat with an LLM. A tracker states
them outright: each ticket becomes messages in the bug channel the project maps to, with
deterministic events, so no LLM reads them (the live path still checks every quote):
- the ticket's creation -> `issue_reported` (title, component, customer, assignee);
- a status change -> `issue_resolved` (into a status of Jira's "done" category),
  `issue_dismissed` (the same, with a resolution or status like Won't Do, Declined…),
  `issue_reopened` (out of "done"), decided by whoever changed it. The category holds for any
  workflow and language (D128); the English status names are the fallback when the categories
  can't be read;
- a comment -> a message the extractor reads like any other ("it broke again").
Every event carries its ticket's key, which is the issue's identity: a title may be shared, and
may change (D148). Jira decided who may move a ticket, so its changes are facts, not claims.
Org mode (D128): a ticket names a customer only by the `customer_pattern` connectors.yaml gives
(HERB's CUST-dddd is the demo's), and `issue_types` (e.g. [Bug, Incident]) limits which tickets
are issues; the others come in as plain messages, with no status events.
Out: a ticket comment on an issue a Jira ticket reported, or any draft aimed at a ticket's
message, becomes a comment on the ticket.
"""

import re
import time
from datetime import datetime
from typing import Any

import httpx

from app import db, org
from app.connectors import base, render, truth
from app.connectors.base import ConnectorError, Item, Maps
from app.ingest.normalize import Artifact

DONE = {"done", "resolved", "closed", "fixed", "complete", "completed"}
DISMISSED = {
    "won't do",
    "won't fix",
    "wontfix",
    "declined",
    "rejected",
    "cancelled",
    "canceled",
    "not a bug",
    "invalid",
    "duplicate",
}
PR_URL = re.compile(r"https://github\.com/[\w.-]+/[\w.-]+/pull/\d+")


def ms(iso: str) -> int:
    # Jira: 2027-03-13T00:53:20.000+0000
    return int(datetime.strptime(iso[:19] + iso[23:], "%Y-%m-%dT%H:%M:%S%z").timestamp() * 1000)


def iso(stamp: int) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(stamp / 1000))


def adf_text(node: Any) -> str:
    """Atlassian Document Format to plain text: paragraphs on their own lines."""
    if isinstance(node, str) or node is None:
        return node or ""
    if node.get("type") == "text":
        return node.get("text", "")
    inner = "".join(adf_text(c) for c in node.get("content") or [])
    return inner + ("\n" if node.get("type") in ("paragraph", "heading", "listItem") else "")


def adf(text: str) -> dict[str, Any]:
    paragraphs = [p for p in text.split("\n") if p.strip()] or [text]
    return {
        "type": "doc",
        "version": 1,
        "content": [
            {"type": "paragraph", "content": [{"type": "text", "text": p}]} for p in paragraphs
        ],
    }


def change_kind(
    old: str | None,
    new: str | None,
    old_done: bool | None = None,
    new_done: bool | None = None,
    resolution: str | None = None,
) -> str | None:
    """The issue event a status change states, if any. `old_done` / `new_done`: whether each
    status is in Jira's "done" category (None: unknown, so its name decides); `resolution`:
    the resolution set in the same change, which tells a dismissal from a fix."""
    o, n = (old or "").strip().lower(), (new or "").strip().lower()
    r = (resolution or "").strip().lower()
    into = new_done if new_done is not None else n in DONE | DISMISSED
    out_of = old_done if old_done is not None else o in DONE | DISMISSED
    if into:
        return "issue_dismissed" if n in DISMISSED or r in DISMISSED else "issue_resolved"
    if out_of:
        return "issue_reopened"
    return None


def done_now(fields: dict[str, Any]) -> bool | None:
    """Whether a ticket's status is in Jira's "done" category; None when Jira doesn't say."""
    key = ((fields.get("status") or {}).get("statusCategory") or {}).get("key")
    return key == "done" if key else None


class JiraConnector:
    name = "jira"
    reads = ("tickets", "status changes", "comments")  # the README's table says this (D128)
    writes = ("comments on the ticket",)

    def __init__(
        self,
        base_url: str,
        email: str,
        token: str,
        project: str,
        graph: str,
        maps: Maps | None = None,
        client: httpx.Client | None = None,
    ):
        self.project, self.graph = project, graph
        self.maps = maps or base.maps()
        self.channel = self.maps.source("jira").get("channel")
        self._own: str | None = None
        self._done: dict[str, bool] | None = None  # status id -> in the "done" category
        self.kept = base.Kept()  # the window overlaps by an hour: most of it is unchanged
        self.http = client or httpx.Client(
            base_url=base_url.rstrip("/"),
            auth=(email, token),
            timeout=20,
            headers={"Accept": "application/json"},
        )

    def _req(self, method: str, path: str, **kw: Any) -> Any:
        r = self.http.request(method, path, **kw)
        if r.status_code >= 400:
            raise base.http_error("Jira", method, path, r)
        return r.json()

    def synced(self) -> bool:
        return org.active() and self.maps.source("jira").get("visibility") == "synced"

    def sync_access(self) -> None:
        """`visibility: synced` (D131): who may browse this project, then the channel's
        readers: the people who may browse every project that feeds it. Needs Administer
        Projects on the project. Jira looks at its first 1,000 users only, so a bigger site is
        read short: fewer readers, never more."""
        readers: dict[str, str] = {}
        for start in range(0, 1000, 100):  # each page filters a range of users: read them all
            found = self._req(
                "GET",
                "/rest/api/3/user/permission/search",
                params={"projectKey": self.project, "permissions": "BROWSE_PROJECTS",
                        "startAt": start, "maxResults": 100},
            )  # fmt: skip
            for u in found:
                if u.get("accountType", "atlassian") == "atlassian" and u.get("active", True):
                    readers[u["accountId"]] = self.who(
                        u["accountId"], name=u.get("displayName"), email=u.get("emailAddress")
                    )
        org.set_synced(self.graph, f"jira:{self.project}", False, readers.values())
        projects = [str(p) for p in self.maps.source("jira").get("projects") or [self.project]]
        known = org.synced(self.graph)
        if all(f"jira:{p}" in known for p in projects):  # until every project is read: hidden
            members = set.intersection(*(set(known[f"jira:{p}"]["members"]) for p in projects))
            visibility = [{"id": self.channel, "visibility": "private"}]
            org.set_channel_access(self.graph, visibility, {self.channel: members})

    def who(
        self, account: str | None, text: str = "", name: str | None = None, email: str | None = None
    ) -> str:
        """The person a Jira account plays; "self" in the map is the token's own account."""
        own = None
        if "self" in (self.maps.source("jira").get("people") or {}):
            if self._own is None:
                self._own = self._req("GET", "/rest/api/3/myself")["accountId"]
            own = self._own
        return self.maps.person("jira", account, text, own, name=name, email=email)

    def msg_id(self, key: str, part: str) -> str:
        return base.synthetic_id("msg", "jira", f"{key}-{part}")

    def key_of(self, artifact_id: str) -> str | None:
        prefix = base.synthetic_id("msg", "jira", "x")[:-1]
        if not artifact_id.startswith(prefix):
            return None
        project, number = artifact_id.removeprefix(prefix).split("-")[:2]
        if project != self.project:  # another project's ticket: its own connector posts (D118)
            return None
        return f"{project}-{number}"

    # --- reading ---------------------------------------------------------------------------
    def fetch(self, since_ms: int) -> list[Item]:
        if not self.channel:
            raise ConnectorError("connectors.yaml: jira.channel (the bug channel tickets land in)")
        rows = db.run("get_channel", {"id": self.channel}, graph=self.graph).rows
        if not rows:
            raise ConnectorError(f"jira.channel {self.channel!r} isn't in the graph")
        channel_name = rows[0]["name"]
        if self.synced() and org.sync_due(self.graph, [f"jira:{self.project}"]):
            self.sync_access()
        jql = f"project = {self.project}"
        if since_ms:  # relative minutes: no dependence on the account's time zone
            minutes = int((time.time() * 1000 - since_ms) / 60000) + 60
            jql += f' AND updated >= "-{minutes}m"'
        items: list[Item] = []
        token = None
        while True:
            params = {
                "jql": jql + " ORDER BY created ASC",
                "fields": "summary,description,status,assignee,reporter,components,created,"
                "updated,issuetype,resolution",
                "maxResults": 50,
            }
            if token:
                params["nextPageToken"] = token
            page = self._req("GET", "/rest/api/3/search/jql", params=params)
            for issue in page.get("issues", []):
                items += self.kept.get(
                    issue["key"],
                    issue["fields"].get("updated"),
                    lambda issue=issue: self.normalize(issue, channel_name),
                )
            token = page.get("nextPageToken")
            if page.get("isLast", True) or not token:
                self.kept.done()
                return items

    def states(self, since_ms: int) -> list[truth.State]:
        """Every tracked ticket changed since then and whether it is done, from the list alone:
        what the daily check compares the graph with (D154)."""
        minutes = int((time.time() * 1000 - since_ms) / 60000)
        out, token = [], None
        while True:
            params = {
                "jql": f'project = {self.project} AND updated >= "-{minutes}m"',
                "fields": "status,issuetype,created,updated",
                "maxResults": 100,
                **({"nextPageToken": token} if token else {}),
            }
            page = self._req("GET", "/rest/api/3/search/jql", params=params)
            for issue in page.get("issues", []):
                f = issue["fields"]
                if not self.is_issue(f):
                    continue
                status = f.get("status") or {}
                done = done_now(f)
                if done is None:  # Jira gave no category: the name decides, as for a change
                    done = (status.get("name") or "").strip().lower() in DONE | DISMISSED
                out.append(
                    truth.State(
                        f"jira:{issue['key']}",
                        "done" if done else "open",
                        ms(f["created"]),
                        ms(f["updated"]),
                    )
                )
            token = page.get("nextPageToken")
            if page.get("isLast", True) or not token:
                return out

    def done_statuses(self) -> dict[str, bool]:
        """Status id -> whether it is in Jira's "done" category, read once (D128). Empty when
        Jira won't say: the status names decide then."""
        if self._done is None:
            try:
                found = self._req("GET", "/rest/api/3/status")
            except ConnectorError:
                found = []
            self._done = {
                str(st["id"]): (st.get("statusCategory") or {}).get("key") == "done"
                for st in found or []
                if isinstance(st, dict) and "id" in st
            }
        return self._done

    def is_issue(self, fields: dict[str, Any]) -> bool:
        """Whether a ticket is an issue Yaan tracks (connectors.yaml `issue_types`; all by
        default). A story or a task can be just a ticket: read, but no status events."""
        kinds = self.maps.source("jira").get("issue_types")
        if not kinds:
            return True
        name = ((fields.get("issuetype") or {}).get("name") or "").casefold()
        return name in {str(k).casefold() for k in kinds}

    def _paged(self, path: str) -> list[dict[str, Any]]:
        out, start = [], 0
        while True:
            page = self._req("GET", path, params={"startAt": start, "maxResults": 100})
            values = page.get("values") or page.get("comments") or []
            out.extend(values)
            start += len(values)
            if not values or start >= page.get("total", start):
                return out

    def _artifact(
        self, key: str, part: str, stamp: int, author: str, text: str, channel_name: str
    ) -> Artifact:
        return Artifact(
            id=self.msg_id(key, part),
            kind="message",
            product_hint=self.maps.product_of("jira", self.channel),
            channel_id=self.channel,
            ts_ms=stamp,
            ts_iso=iso(stamp),
            author_eid=author,
            text=text,
            raw_ref=f"jira:{key}:{part}",
            meta={
                "channel_name": channel_name,
                "sender": author,
                "synthetic": base.is_demo(),
                "source": "jira",
                "jira_key": key,
            },
        )

    def normalize(self, issue: dict[str, Any], channel_name: str) -> list[Item]:
        key, f = issue["key"], issue["fields"]
        title = f["summary"]
        description = adf_text(f.get("description")).strip()
        rep = f.get("reporter") or {}
        reporter = self.who(
            rep.get("accountId"), description, rep.get("displayName"), rep.get("emailAddress")
        )
        assignee = (
            self.who(
                f["assignee"].get("accountId"),
                name=f["assignee"].get("displayName"),
                email=f["assignee"].get("emailAddress"),
            )
            if f.get("assignee")
            else None
        )
        component = (f.get("components") or [{}])[0].get("name") if f.get("components") else None
        customers = self.maps.customers("jira", f"{title}\n{description}")
        tracked = self.is_issue(f)
        created = ms(f["created"])
        ticket = f"jira:{key}"
        head = f"Jira {key} '{title}'" + (f" (component: {component})" if component else "")
        text = (
            f"{description}\n{head} reported"
            + (f" for {', '.join(customers)}" if customers else "")
            + (f", assigned to @{assignee}." if assignee else ".")
        )
        a = self._artifact(key, "created", created, reporter, text, channel_name)
        quote = text[text.index(head) :].split("\n")[0]
        events = [
            base.structured_event(
                "issue_reported",
                a,
                quote,
                reporter,
                issue=title,
                component=component,
                customer="; ".join(customers) or None,
                person=assignee,
                ticket=ticket,
            )
        ]
        # its version is the ticket's last change, so a new title, assignee or component comes in
        version = max(created, ms(f.get("updated") or f["created"]))
        items = [Item(a, updated_ms=version, events=events if tracked else [])]
        comments = self._paged(f"/rest/api/3/issue/{key}/comment")
        # PR links the ticket itself gives, in time order: a resolution names the latest one
        mentions = [(created, u) for u in PR_URL.findall(description)]
        for c in comments:
            mentions += [(ms(c["created"]), u) for u in PR_URL.findall(adf_text(c.get("body")))]
        mentions.sort()
        done = self.done_statuses()
        settled, last = False, created  # what the changes below say, and when the last one was
        for h in self._paged(f"/rest/api/3/issue/{key}/changelog") if tracked else []:
            changes = h.get("items") or []
            resolution = next(
                (c.get("toString") for c in changes if c.get("field") == "resolution"), None
            )
            for change in changes:
                if change.get("field") != "status":
                    continue
                kind = change_kind(
                    change.get("fromString"),
                    change.get("toString"),
                    done.get(str(change.get("from"))),
                    done.get(str(change.get("to"))),
                    resolution,
                )
                if not kind:
                    continue
                by = h.get("author") or {}
                who = self.who(
                    by.get("accountId"), name=by.get("displayName"), email=by.get("emailAddress")
                )
                stamp = ms(h["created"])
                settled, last = kind != "issue_reopened", max(last, stamp)
                named = [u for t, u in mentions if t <= stamp]
                fix = named[-1:] if kind == "issue_resolved" else []
                line = (
                    f"Jira {key} '{title}' moved from {change.get('fromString')} to "
                    f"{change.get('toString')}"
                )
                body = f"{base.tag()}{line} by @{who}" + (f", fixed by {fix[0]}." if fix else ".")
                b = self._artifact(key, f"change-{h['id']}", stamp, who, body, channel_name)
                event = base.structured_event(
                    kind, b, line, who, issue=title, pr=fix[0] if fix else None, ticket=ticket
                )
                items.append(Item(b, updated_ms=stamp, events=[event]))
        now = done_now(f)
        if tracked and now is not None and now != settled:
            # no change says so: filed or imported as done, or its status changed category (D154)
            words = {(f["status"].get("name") or "").lower()}
            words.add(((f.get("resolution") or {}).get("name") or "").lower())
            kind = "issue_dismissed" if words & DISMISSED else "issue_resolved"
            line = f"Jira {key} '{title}' is {f['status'].get('name')}"
            b = self._artifact(
                key, "state", last + 1, reporter, f"{base.tag()}{line}.", channel_name
            )
            event = base.structured_event(
                kind if now else "issue_reopened", b, line, reporter, issue=title, ticket=ticket
            )
            items.append(Item(b, updated_ms=last + 1, events=[event]))
        for c in comments:
            body = adf_text(c.get("body")).strip()
            by = c.get("author") or {}
            who = self.who(by.get("accountId"), body, by.get("displayName"), by.get("emailAddress"))
            stamp = ms(c["created"])
            text = f"{body}\n(on Jira {key} '{title}')"
            items.append(
                Item(
                    self._artifact(key, f"comment-{c['id']}", stamp, who, text, channel_name),
                    updated_ms=ms(c["updated"]),
                )
            )
        return items

    # --- writing ---------------------------------------------------------------------------
    def link(self, artifact_id: str) -> render.Link | None:
        """A Jira-held artifact's label and the ticket's url."""
        key = self.key_of(artifact_id)
        return (f"Jira {key}", f"{self.http.base_url}/browse/{key}") if key else None

    def post(self, action: dict[str, Any], resolve: render.Resolve | None = None) -> str | None:
        target = action.get("target_id") or ""
        key = self.key_of(target)
        if key is None and action["kind"] == "ticket_comment" and target.startswith("iss:"):
            rows = db.run(
                "issue_report_ids", {"issue_id": target, "limit": 5}, graph=self.graph
            ).rows
            key = next((k for r in rows if (k := self.key_of(r["id"]))), None)
        if key is None:
            return None
        mark = render.marker(action)
        for c in self._paged(f"/rest/api/3/issue/{key}/comment"):  # sent before? (D110)
            if mark in adf_text(c.get("body")):
                return f"{self.http.base_url}/browse/{key}?focusedCommentId={c['id']}"
        out = self._req(
            "POST",
            f"/rest/api/3/issue/{key}/comment",
            json={"body": render.jira_adf(action, resolve or self.link)},
        )
        return f"{self.http.base_url}/browse/{key}?focusedCommentId={out['id']}"
