"""GitHub connector (17.4, D073-D074): pull requests in, comments out. Polling the REST API,
so nothing needs a webhook URL.

In: the sandbox repo's pull requests changed since the cursor, each with its reviews, become
live PR artifacts of the mapped product, in the same shape HERB's PRs have (state, merged,
reviews with reviewer ids), so the structural layer builds the PR's status chain and REVIEWED
edges, and the fold links FIXES when a ticket names the PR. When it was merged, closed or
reopened, and by whom, comes from GitHub's own events (`history`, D148), never from a guess.
The files it changed say which part of the code its author and reviewers know (`paths`, D152).
Out: a ticket comment on an issue a sandbox PR fixes, or any draft aimed at a sandbox PR,
becomes a comment on that PR.
"""

from datetime import UTC, datetime
from typing import Any

import httpx

from app import db, org
from app.connectors import base, render, truth
from app.connectors.base import ConnectorError, Item, Maps
from app.ingest.expertise import code_areas
from app.ingest.normalize import Artifact

API = "https://api.github.com"
STATES = {"merged": "merged", "closed": "closed", "reopened": "open"}  # issue event -> status
WITH_THE_MERGE_MS = 5_000  # GitHub also closes a pull request as it merges it
FILE_PAGES = 3


def ms(iso: str | None) -> int | None:
    return (
        int(datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp() * 1000) if iso else None
    )


class GitHubConnector:
    name = "github"
    reads = ("pull requests", "reviews")  # not issues, comments or commits (README, D128)
    writes = ("comments on the PR",)

    def __init__(
        self,
        token: str,
        repo: str,
        graph: str,
        maps: Maps | None = None,
        client: httpx.Client | None = None,
    ):
        self.repo, self.graph = repo, graph
        self._own: str | None = None
        # conditional requests (D132): GitHub answers 304 for an unchanged list, and a 304
        # doesn't count against the rate limit. url -> (ETag, the body it stood for)
        self._etags: dict[str, tuple[str, Any]] = {}
        self.kept = base.Kept()  # each PR with its reviews and history, by its last update
        self.maps = maps or base.maps()
        self.http = client or httpx.Client(
            base_url=API,
            timeout=20,
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
            },
        )

    def _get(self, path: str, **params: Any) -> Any:
        key = str(self.http.build_request("GET", path, params=params).url)
        known = self._etags.get(key)
        headers = {"If-None-Match": known[0]} if known else {}
        r = self.http.get(path, params=params, headers=headers)
        if r.status_code == 304 and known:
            return known[1]
        if r.status_code >= 400:  # loud, with GitHub's message; rate limits wait (D132)
            try:
                message = r.json().get("message", "")
            except ValueError:
                message = r.text[:300]
            raise base.http_error("GitHub", "GET", path, r, message)
        body = r.json()
        # the list every round asks for; a PR's own reviews and events are asked for only when
        # it changed, so remembering each one's would only fill the memory
        if (etag := r.headers.get("etag")) and path.endswith("/pulls"):
            self._etags[key] = (etag, body)
        return body

    def who(self, login: str | None, text: str = "") -> str:
        """The person a GitHub login plays; "self" in the map is the token's own login."""
        own = None
        if "self" in (self.maps.source("github").get("people") or {}):
            if self._own is None:
                self._own = self._get("/user")["login"]
            own = self._own
        return self.maps.person("github", login, text, own, name=login)

    def pr_id(self, number: int) -> str:
        return base.synthetic_id("pr", "github", f"{self.repo}-{number}")

    def fetch(self, since_ms: int) -> list[Item]:
        if self.synced() and org.sync_due(self.graph, [f"github:{self.repo}"]):
            self.sync_access()
        items = []
        page = 1
        while True:
            prs = self._get(
                f"/repos/{self.repo}/pulls",
                state="all",
                sort="updated",
                direction="desc",
                per_page=50,
                page=page,
            )
            fresh = [p for p in prs if (ms(p["updated_at"]) or 0) > since_ms]
            for p in fresh:
                items.append(
                    self.kept.get(
                        str(p["number"]),
                        p["updated_at"],
                        lambda p=p: self.normalize(
                            p, self.reviews(p["number"]), self.history(p), self.files(p)
                        ),
                    )
                )
            if len(fresh) < len(prs) or len(prs) < 50:  # sorted by update: the rest is older
                self.kept.done()
                return items
            page += 1

    def states(self, since_ms: int) -> list[truth.State]:
        """Every pull request changed since then and how it stands, from the list alone (D154)."""
        out: list[truth.State] = []
        page = 1
        while True:
            path, sort = f"/repos/{self.repo}/pulls", {"sort": "updated", "direction": "desc"}
            prs = self._get(path, state="all", **sort, per_page=100, page=page)
            fresh = [p for p in prs if (ms(p["updated_at"]) or 0) > since_ms]
            for p in fresh:
                state = "merged" if p.get("merged_at") else p["state"]
                times = ms(p["created_at"]) or 0, ms(p["updated_at"]) or 0
                out.append(truth.State(self.pr_id(p["number"]), state, *times))
            if len(fresh) < len(prs) or len(prs) < 100:
                return out
            page += 1

    def pages(self, path: str) -> list[dict[str, Any]]:
        """Every row of a paged list."""
        out: list[dict[str, Any]] = []
        page = 1
        while True:
            found = self._get(path, per_page=100, page=page)
            out += found
            if len(found) < 100:
                return out
            page += 1

    def reviews(self, number: int) -> list[dict[str, Any]]:
        """Every review of a PR (the first 100 only, before D132)."""
        return self.pages(f"/repos/{self.repo}/pulls/{number}/reviews")

    def files(self, pr: dict[str, Any]) -> list[str]:
        """The files the PR changes: the first FILE_PAGES hundred say where the work was."""
        out: list[str] = []
        try:
            for page in range(1, FILE_PAGES + 1):
                path = f"/repos/{self.repo}/pulls/{pr['number']}/files"
                found = self._get(path, per_page=100, page=page)
                out += [f["filename"] for f in found if f.get("filename")]
                if len(found) < 100:
                    break
        except ConnectorError as e:
            if base.not_now(e):
                raise
        return out

    def history(self, pr: dict[str, Any]) -> list[dict[str, Any]]:
        """When the PR was merged, closed and reopened, and by whom, in time order. A token that
        may not read the PR's events still gives its merge or closing time."""
        merged, closed = ms(pr.get("merged_at")), ms(pr.get("closed_at"))
        last = ("merged", merged) if merged else ("closed", closed) if closed else None
        said = [{"value": last[0], "ts_ms": last[1], "by": None}] if last else []
        try:
            events = self.pages(f"/repos/{self.repo}/issues/{pr['number']}/events")
        except ConnectorError as e:
            if base.not_now(e):
                raise
            return said
        out = []
        for e in events:
            value, at = STATES.get(e.get("event") or ""), ms(e.get("created_at"))
            if not value or at is None:
                continue
            if value == "closed" and merged and at >= merged - WITH_THE_MERGE_MS:
                continue
            actor = (e.get("actor") or {}).get("login")
            out.append({"value": value, "ts_ms": at, "by": self.who(actor) if actor else None})
        if merged and not any(h["value"] == "merged" for h in out):
            out += said
        return sorted(out, key=lambda h: h["ts_ms"]) or said

    def synced(self) -> bool:
        return org.active() and self.maps.source("github").get("visibility") == "synced"

    def sync_access(self) -> None:
        """`visibility: synced` (D131): who may read this repository's pull requests in Yaan.
        A public or internal repository: everyone signed in. A private one: its collaborators
        (the token needs write access, and `repo` and `read:org` scopes on a classic token);
        a login is its person through people.yaml's accounts, as for authors."""
        key = f"github:{self.repo}"
        repo = self._get(f"/repos/{self.repo}")
        seen = repo.get("visibility") or ("private" if repo.get("private") else "public")
        if seen in ("public", "internal"):
            org.set_synced(self.graph, key, True, [])
            return
        logins, page = [], 1
        while True:
            found = self._get(f"/repos/{self.repo}/collaborators", per_page=100, page=page)
            logins += [c["login"] for c in found]
            if len(found) < 100:
                break
            page += 1
        org.set_synced(self.graph, key, False, [self.who(login) for login in logins])

    def normalize(
        self,
        pr: dict[str, Any],
        reviews: list[dict[str, Any]],
        history: list[dict[str, Any]] | None = None,
        files: list[str] | None = None,
    ) -> Item:
        body = pr.get("body") or ""
        login = (pr.get("user") or {}).get("login")
        author = self.who(login, body)
        created = ms(pr["created_at"]) or 0
        a = Artifact(
            id=self.pr_id(pr["number"]),
            kind="pr",
            product_hint=self.maps.product_of("github"),
            ts_ms=created,
            ts_iso=pr["created_at"].replace("+00:00", "Z"),
            author_eid=author,
            title=pr["title"],
            text=body,
            url=pr["html_url"],
            raw_ref=f"github:{self.repo}#{pr['number']}",
            meta={
                "repo": self.repo,
                "number": pr["number"],
                "state": pr["state"],
                "merged": bool(pr.get("merged_at")),
                "history": history,
                "paths": code_areas(files or []),
                "login": author,
                "synthetic": base.is_demo(),
                "source": "github",
                "reviews": [
                    {
                        "state": r["state"],
                        "login": (r.get("user") or {}).get("login"),
                        "reviewer_eid": self.who(
                            (r.get("user") or {}).get("login"), r.get("body") or ""
                        ),
                        "comment": r.get("body") or "",
                        "ts_ms": ms(r.get("submitted_at")),
                        "ts_iso": r.get("submitted_at"),
                    }
                    for r in reviews
                    if r.get("state") in ("APPROVED", "CHANGES_REQUESTED", "COMMENTED")
                ],
            },
        )
        return Item(a, updated_ms=ms(pr["updated_at"]) or created)

    def link(self, artifact_id: str) -> render.Link | None:
        """A sandbox PR's label and url."""
        prefix = self.pr_id(0)[: -len("0")]
        n = artifact_id.removeprefix(prefix)
        if not artifact_id.startswith(prefix) or not n.isdigit():
            return None
        return f"PR #{n}", f"https://github.com/{self.repo}/pull/{n}"

    def post(self, action: dict[str, Any], resolve: render.Resolve | None = None) -> str | None:
        """A comment on the sandbox PR the action aims at, or on the sandbox PR that fixes the
        issue a ticket comment is about."""
        target = action.get("target_id") or ""
        prefix = self.pr_id(0)[: -len("0")]
        numbers: list[int] = []
        if target.startswith(prefix):
            numbers = [int(target.removeprefix(prefix))]
        elif action["kind"] == "ticket_comment" and target.startswith("iss:"):
            rows = db.run("issue_fix_prs", {"issue_id": target, "limit": 5}, graph=self.graph).rows
            numbers = [
                int(r["id"].removeprefix(prefix)) for r in rows if r["id"].startswith(prefix)
            ]
        if not numbers:
            return None
        refs = []
        body = render.markdown(action, resolve or self.link)
        mark = render.marker(action)
        for n in numbers:
            if done := self.marked(n, mark, action.get("decided_ms")):  # sent before (D110)
                refs.append(done)
                continue
            r = self.http.post(f"/repos/{self.repo}/issues/{n}/comments", json={"body": body})
            if r.status_code >= 400:
                raise ConnectorError(
                    f"GitHub comment on #{n}: {r.status_code} {r.json().get('message', '')}"
                )
            refs.append(r.json()["html_url"])
        return " ".join(refs)

    def marked(self, n: int, mark: str, since_ms: int | None) -> str | None:
        """The comment on #n that already carries `mark` (an earlier try went through)."""
        params: dict[str, Any] = {"per_page": 100}
        if since_ms:
            params["since"] = datetime.fromtimestamp(since_ms / 1000, UTC).strftime(
                "%Y-%m-%dT%H:%M:%SZ"
            )
        r = self.http.get(f"/repos/{self.repo}/issues/{n}/comments", params=params)
        if r.status_code >= 400:
            raise ConnectorError(f"GitHub comments on #{n}: {r.status_code}")
        return next((c["html_url"] for c in r.json() if mark in (c.get("body") or "")), None)
