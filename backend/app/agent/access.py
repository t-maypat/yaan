"""Viewer-scoped answers (R2 W7, D077; provenance-aware since D100; CONTEXT §9.11 personas).

One choke point: every tool result passes through `Access.redact` before the model sees it or
the loop records it, and so does every API or MCP read made for an authenticated viewer, so a
hidden source can't be read, quoted or cited. The answer reports how many sources were hidden.
With no viewer nothing is filtered (the demo's default; cached answers stay valid).

The policy is `permissions.yaml` (repo root). HERB has no access rules, so it is synthetic and
labeled as such: messages in channels whose names match `private_channels` are visible to the
channel's members (people who posted there), and meeting transcripts to the people who attended
or spoke in them. Everything else is visible to everyone in the company.

Derived nodes inherit from their sources (D100): an issue, claim, decision or alert is visible
only if the viewer may see at least one artifact it was derived from (`derived_sources.cypher`).
Without that, an issue reported only in a private channel kept its title, status and customers.
A customer a team's own tickets name (`cust:`, D149) is derived too: visible with one of its issues.

A derived node some of whose sources are hidden keeps its state but loses the words it copied
from them (`BORROWED`, D147): an issue first reported in a private channel kept that report's
quote as its description, for anyone who could see one public mention of it.

Fail-closed: an id the policy can't place (not in the graph, or a derived node with no source)
is hidden. When anything is hidden, the result's counts (`counts_by_status`, `count`, a
ranking's `n` ...) are left out, since they were computed over everything; a note says so.

Org mode (H1, D109) reads a team's real access instead of the synthetic policy: a channel is
`public` or `private` (from Slack, or declared in connectors.yaml), a private one is read by
its MEMBER_OF people, an item outside any channel (a pull request) by its source's declared
audience, and anything whose access isn't known is hidden.

An audience (`Access.audience`) is a set of readers rather than one person: everyone in one
channel (a Slack answer posted there, S1), or everyone in the company (text that leaves Yaan:
alert cards and drafted comments, S3). It sees what is open to all, plus that channel's own.
Where people from outside the company read the channel too (Slack guests, Slack Connect, D147),
"open to all" isn't open to them: that audience sees the channel's own messages and nothing else.
"""

import re
from dataclasses import dataclass, field
from fnmatch import fnmatch
from functools import lru_cache
from typing import Any

import yaml

from app import db, org
from app.config import REPO_ROOT

POLICY = REPO_ROOT / "permissions.yaml"
ARTIFACT_ID = re.compile(r"^(msg|mtg|chat|doc|pr|url):")
DERIVED_ID = re.compile(r"^(iss|dec|clm|alert|cust):")  # cust: named by a team's own tickets
AGGREGATES = frozenset(
    {"counts_by_status", "counts_by_kind", "count", "total_ranked", "reopen_count", "size"}
)
RANKED = frozenset({"n", "rank"})  # in a ranking's rows: computed over everything
# words a derived node copied from its sources, dropped unless every source is visible (D147)
BORROWED = frozenset({"description", "aliases"})
UNSCOPED = {  # search for no viewer: everything (the demo's default, the eval)
    "scoped": False,
    "reach_channels": [],
    "reach_meetings": None,
    "reach_sources": [],
    "reach_repos": [],
    "reach_unchanneled": True,
}
HIDDEN_NOTE = "some sources are hidden from you, so counts computed over all of them are left out"
_DROP = object()


@dataclass(frozen=True)
class Policy:
    private_channels: tuple[str, ...] = ()
    meetings: str = "attendees"


@lru_cache
def policy() -> Policy:
    if not POLICY.is_file() and not org.active():
        # the demo's private channels would silently be open to every viewer (D153)
        raise FileNotFoundError(f"{POLICY.name} is missing: it says who may read what in the demo")
    raw = yaml.safe_load(POLICY.read_text(encoding="utf-8")) if POLICY.is_file() else {}
    return Policy(tuple(raw.get("private_channels") or ()), raw.get("meetings") or "attendees")


def scoped(value: str) -> bool:
    return bool(ARTIFACT_ID.match(value) or DERIVED_ID.match(value))


def source_of(artifact_id: str) -> str:
    """The tool an org-mode artifact came from: `pr:github-…` -> github."""
    return artifact_id.partition(":")[2].split("-", 1)[0]


@dataclass
class Access:
    viewer: str | None  # a person; None for an audience (see `audience`)
    graph: str | None = None
    rules: Policy = field(default_factory=policy)
    channel: str | None = None  # an audience's channel: everyone who reads it
    outsiders: bool = False  # people from outside the company read that channel too
    _known: dict[str, bool] = field(default_factory=dict)
    _partly: set[str] = field(default_factory=set)  # derived nodes with a hidden source
    _reach: dict[str, Any] | None = None

    def __post_init__(self) -> None:
        if self.viewer is None:  # an audience: the channel its readers share, no meetings
            self.channels = {self.channel} if self.channel else set()
            self.meetings = set()
            return

        def ids(name: str) -> set[str]:
            rows = db.run_all(name, {"viewer": self.viewer}, cap=50_000, graph=self.graph)
            return {r["id"] for r in rows}

        self.channels = ids("viewer_member_channels" if org.active() else "viewer_channels")
        self.meetings = ids("viewer_meetings")

    @classmethod
    def audience(
        cls, channel: str | None = None, graph: str | None = None, outsiders: bool = False
    ) -> "Access":
        """What every reader of `channel` may see: what is open to the whole company, plus
        that channel's own messages. With no channel, what the whole company may see. With
        `outsiders` among the readers, only the channel's own messages."""
        return cls(None, graph, channel=channel, outsiders=outsiders)

    def private(self, channel: str | None) -> bool:
        return bool(channel) and any(fnmatch(channel, p) for p in self.rules.private_channels)

    def allowed(self, ids: set[str]) -> set[str]:
        """The ids this viewer may see (each looked up once). Unknown ids are hidden."""
        unknown = sorted(i for i in ids if i not in self._known)
        derived = [i for i in unknown if DERIVED_ID.match(i)]
        sources: dict[str, set[str]] = {}
        if derived:
            for r in db.run_all(
                "derived_sources", {"ids": derived}, cap=200_000, graph=self.graph
            ):
                sources.setdefault(r["id"], set()).add(r["source"])
        artifacts = sorted(
            {i for i in unknown if ARTIFACT_ID.match(i)} | {s for v in sources.values() for s in v}
        )
        self._place(artifacts)
        for i in derived:  # visible iff one of its sources is
            seen = [self._known.get(s, False) for s in sources.get(i, ())]
            self._known[i] = any(seen)
            if any(seen) and not all(seen):
                self._partly.add(i)
        return {i for i in ids if self._known.get(i, False)}

    def _place(self, artifact_ids: list[str]) -> None:
        todo = [a for a in artifact_ids if a not in self._known]
        if not todo:
            return
        rows = db.run("artifact_access", {"ids": todo, "limit": len(todo)}, graph=self.graph)
        for r in rows.rows:
            if self.outsiders:
                ok = r["kind"] != "meeting" and r["channel_id"] in self.channels
            elif r["kind"] == "meeting" and self.rules.meetings == "attendees":
                ok = r["id"] in self.meetings
            elif org.active():
                ok = self.org_visible(r)
            elif self.private(r["channel"]):
                ok = r["channel_id"] in self.channels
            else:
                ok = True
            self._known[r["id"]] = ok
        for a in todo:  # not in the graph: nothing proves the viewer may see it
            self._known.setdefault(a, False)

    def reach(self) -> dict[str, Any]:
        """What this viewer may read, as search parameters (D131): search filters by them
        inside its queries, before the limit, so a restricted viewer gets k results they can
        read instead of the top k minus the hidden ones. The rules are `_place`'s; redaction
        still runs on the results."""
        if self._reach is None and self.outsiders:
            self._reach = UNSCOPED | {
                "scoped": True,
                "reach_channels": sorted(self.channels),
                "reach_meetings": [],
                "reach_unchanneled": False,
            }
        if self._reach is None:
            rows = db.run_all("channel_access", {}, cap=50_000, graph=self.graph)
            if org.active():
                channels = [
                    r["id"]
                    for r in rows
                    if r["visibility"] == "public"
                    or (r["visibility"] == "private" and r["id"] in self.channels)
                ]
                audiences = org.source_audiences()
                sources = sorted(
                    s
                    for s, seen in audiences.items()
                    if seen.visibility == "everyone" or self.viewer in seen.members
                )
                repos = sorted(
                    key.partition(":")[2]
                    for key in org.synced(self.graph)
                    if key.partition(":")[0] in audiences
                    and audiences[key.partition(":")[0]].visibility == "synced"
                    and org.synced_reads(self.graph, key, self.viewer)
                )
                unchanneled = False
            else:
                channels = [
                    r["id"] for r in rows if not self.private(r["name"]) or r["id"] in self.channels
                ]
                sources, repos, unchanneled = [], [], True
            meetings = sorted(self.meetings) if self.rules.meetings == "attendees" else None
            self._reach = {
                "scoped": True,
                "reach_channels": sorted(channels),
                "reach_meetings": meetings,
                "reach_sources": sources,
                "reach_repos": repos,
                "reach_unchanneled": unchanneled,
            }
        return self._reach

    def org_visible(self, r: dict[str, Any]) -> bool:
        """Org mode: a channel's synced or declared visibility, else the source's declared
        audience. Unknown is hidden: a Slack channel before its first sync, an undeclared
        source."""
        if r["channel_id"]:
            if r["visibility"] == "public":
                return True
            return r["visibility"] == "private" and r["channel_id"] in self.channels
        source = source_of(r["id"])
        seen = org.source_audiences().get(source)
        if seen is None:
            return False
        if seen.visibility == "synced":  # the tool's own readers, per repository (D131)
            return bool(r.get("repo")) and org.synced_reads(
                self.graph, f"{source}:{r['repo']}", self.viewer
            )
        return seen.visibility == "everyone" or self.viewer in seen.members

    def redact(self, value: Any) -> tuple[Any, set[str]]:
        """The result without what the viewer can't see, and the ids removed. A row that names
        a hidden artifact or derived node under any key goes (D131: `via`, `subject_id`,
        `trigger_id`, `thread_id` ... carried rows about hidden items when only five keys were
        checked); so does a hidden id in a list. With anything hidden, counts over everything
        go too. A row about a derived node some of whose sources are hidden loses the words
        copied from them (`BORROWED`)."""
        found: set[str] = set()
        _ids(value, found)
        hidden = found - self.allowed(found)
        partly = found & self._partly
        if not hidden and not partly:
            return value, set()

        def walk(v: Any, in_ranking: bool = False) -> Any:
            if isinstance(v, dict):
                if any(isinstance(x, str) and x in hidden for x in v.values()):
                    return _DROP  # fail closed: the row is, or is about, something hidden
                out = {}
                borrowed = BORROWED if v.get("id") in partly else ()
                for k, x in v.items():
                    if k in borrowed:
                        continue
                    if hidden and (k in AGGREGATES or (in_ranking and k in RANKED)):
                        continue
                    if (w := walk(x, k == "ranking")) is not _DROP:
                        out[k] = w
                return out
            if isinstance(v, list):
                return [w for x in v if (w := walk(x, in_ranking)) is not _DROP]
            if isinstance(v, str) and v in hidden:
                return _DROP
            return v

        out = walk(value)
        if out is _DROP:  # e.g. get_artifact on a hidden source
            out = {"hidden_by_permissions": True}
        elif hidden and isinstance(out, dict):
            out["counts_hidden"] = HIDDEN_NOTE
        return out, hidden


def ids(value: Any) -> set[str]:
    """Every artifact or derived-node id in a result: what redaction checks, and what the
    audit log records as shown (22.5)."""
    found: set[str] = set()
    _ids(value, found)
    return found


def _ids(value: Any, found: set[str]) -> None:
    if isinstance(value, dict):
        for v in value.values():
            _ids(v, found)
    elif isinstance(value, list):
        for v in value:
            _ids(v, found)
    elif isinstance(value, str) and scoped(value):
        found.add(value)
