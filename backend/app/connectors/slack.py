"""Slack connector (17.3, D073-D074). Socket Mode, so nothing needs a public URL.

In: the messages of the channels `connectors.yaml` maps (e.g. #vizforce-bugs plays VizForce's
bug-davidgarcia channel) become live messages in that channel: S1-S8 + the Sentinel.
Out: notification drafts go to the alerts channel; corrections go into the thread of the
Slack message they correct. The bot (`SlackBot`) answers `@yaan <question>` in the thread with
Yaan's checked citations, and posts each new alert as a card with Approve and Dismiss buttons
that record the verdict as a decision (sentinel/approve.respond), as the Inbox does.

Who may read what (H1, D109): in org mode each round also reads which mapped channels are
private and who is in them, so Yaan shows a private channel only to its members. An answer
posted in a channel uses only what everyone there may read; a direct message to the bot gets
an answer from everything the asker may read. A guest, or someone from another company (Slack
Connect), is not staff (D147): in a channel they can read, an answer uses only that channel's own
messages, and the bot doesn't answer their direct messages.

Threads, edits and deletions (F1, F7, D126). `conversations.history` returns only top-level
messages created since the cursor, so the poll alone never saw a thread reply, a later edit or
a deletion. The socket hears all of them: the bot queues each one (`hear`), and the next round
(woken at once) takes them in: a reply as a message of its thread, an edit through the live
path's replace (which closes the events the new words no longer state), a deletion through
`forget`. What the socket misses while Yaan is down, the reconciliation sweep finds (org mode,
at start-up and daily): every message and reply Slack holds over the last `sweep_days`
(default 14), compared with the graph. A deletion is inferred only from a complete read.
"""

import re
import threading
import time
from collections import deque
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

from slack_sdk import WebClient
from slack_sdk.errors import SlackApiError

from app import audit, db, limits, org
from app.connectors import base, render
from app.connectors.base import ConnectorError, Item, Maps
from app.ingest.normalize import Artifact

# not company knowledge; a "tombstone" is the placeholder Slack keeps for a deleted thread root
SKIP_SUBTYPES = {
    "channel_join",
    "channel_leave",
    "bot_message",
    "channel_topic",
    "channel_purpose",
    "tombstone",
}
LINK = re.compile(r"<(https?://[^|>]+)(?:\|([^>]+))?>")
MENTION = re.compile(r"<@([A-Z0-9]+)(?:\|[^>]+)?>")
SEEDED = "[synthetic demo · as "  # a bot post counts only when it opens with a persona label
SWEEP_DAYS = 14  # how far back the reconciliation sweep compares Slack with the graph (D126)
HEARD_SUBTYPES = {None, "thread_broadcast", "file_share", "me_message", "message_changed",
                  "message_deleted"}  # fmt: skip

# Socket events (D126): what the bot heard in the channels it is in, for the connector loop's
# next round. Bounded: past it the oldest go, and the sweep finds them.
_heard: deque[dict[str, Any]] = deque(maxlen=10_000)
_heard_lock = threading.Lock()

# Polling cost (D132): with the socket connected, new messages arrive as events, so the history
# read is a safety net every HISTORY_EVERY_MS, and channel access (the list, private members) is
# read every ACCESS_EVERY_MS or as soon as Slack says a membership or channel changed.
HISTORY_EVERY_MS = 300_000
ACCESS_EVERY_MS = 600_000
ACCESS_EVENTS = (
    "member_joined_channel",
    "member_left_channel",
    "channel_archive",
    "channel_unarchive",
    "channel_rename",
    "channel_left",
    "group_archive",
    "group_unarchive",
    "group_rename",
    "group_left",
)
_live = {"socket": False, "access_changed": True}


def access_changed(event: dict[str, Any] | None = None) -> None:
    """Slack says who is in a channel, or which channels there are, changed: read it again."""
    _live["access_changed"] = True


def hear(event: dict[str, Any]) -> bool:
    """Queue a channel message event (a new message, a thread reply, an edit or a deletion) for
    the next round. False for what Yaan doesn't read: bot posts, joins, topic changes."""
    sub = event.get("subtype")
    if sub not in HEARD_SUBTYPES:
        return False
    inner = event.get("message") or event.get("previous_message") or {}
    by_bot = event.get("bot_id") or (sub in HEARD_SUBTYPES - {None} and inner.get("bot_id"))
    if by_bot and not (base.is_demo() and SEEDED in ((inner or event).get("text") or "")):
        return False  # Yaan's own answers and cards, never read back
    with _heard_lock:
        _heard.append(event)
    return True


def ts_ms(ts: str) -> int:
    return int(float(ts) * 1000)


def iso(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


class SlackConnector:
    name = "slack"
    # what it brings in and sends out: the README's connector table must say exactly this (D128)
    reads = ("messages", "thread replies", "edits and deletions", "`@yaan` questions")
    writes = ("cited answers", "alerts", "Approve / Dismiss")

    def __init__(self, client: WebClient, graph: str, maps: Maps | None = None):
        self.client, self.graph = client, graph
        self.maps = maps or base.maps()
        self.conf = self.maps.source("slack")
        self._channels: dict[str, str] | None = None
        self._private: set[str] = set()  # names of the private channels among _channels
        self._team_url: str | None = None
        self.problems: list[str] = []  # channels that wait this round; the rest go on (D132)
        self._access_ms: int | None = None  # when channel access was last read
        self._polled_ms: int | None = None  # when history was last read
        self._names: dict[str, str | None] = {}  # org mode: Slack user id -> display name
        self._emails: dict[str, str | None] = {}  # and the email on its profile (D130)
        self._bots: set[str] = set()  # accounts users.info says are bots
        self._own: tuple[int, set[str], set[str]] | None = None  # when read, staff, bots (D147)
        self._outside: dict[str, tuple[int, bool]] = {}  # channel -> when read, has outsiders

    # --- reading ---------------------------------------------------------------------------
    def channel_ids(self) -> dict[str, str]:
        """Slack channel name -> id, for the channels the bot can see."""
        if self._channels is None:
            out, cursor = {}, None
            while True:
                r = self._call(
                    "conversations_list",
                    types="public_channel,private_channel",
                    exclude_archived=True,
                    limit=200,
                    cursor=cursor,
                )
                out.update({c["name"]: c["id"] for c in r["channels"]})
                self._private |= {c["name"] for c in r["channels"] if c.get("is_private")}
                cursor = (r.get("response_metadata") or {}).get("next_cursor")
                if not cursor:
                    break
            self._channels = out
        return self._channels

    def fetch(self, since_ms: int) -> list[Item]:
        now = now_ms()
        self.problems = []
        if not base.is_demo() and (
            _live["access_changed"]
            or self._access_ms is None
            or now - self._access_ms >= ACCESS_EVERY_MS
        ):
            _live["access_changed"] = False
            self._channels = None  # re-read: a channel may have turned private, or been added
            try:
                self.sync_access()
            except Exception:
                _live["access_changed"] = True  # try again next round
                raise
            self._access_ms = now
        items = self.heard()  # messages, replies, edits and deletions the socket heard (D126)
        if _live["socket"] and self._polled_ms and now - self._polled_ms < HISTORY_EVERY_MS:
            return items  # the socket brings them; the history read is the safety net (D132)
        # with the socket, from the last read (a minute's overlap): the socket's items may have
        # moved the cursor past a message it missed. Without it, history is all: the cursor.
        oldest = since_ms
        if _live["socket"] and self._polled_ms:
            oldest = min(since_ms, self._polled_ms - 60_000)
        for slack_name, herb_id in org.channel_map(self.conf).items():
            cid = self.channel_ids().get(slack_name)
            if not cid:  # archived, or the bot was removed: this channel waits, not Slack
                self.problems.append(f"the bot can't see #{slack_name}: /invite @yaan there")
                continue
            rows = db.run("get_channel", {"id": herb_id}, graph=self.graph).rows
            if not rows:
                self.problems.append(f"{herb_id!r} (mapped from #{slack_name}) isn't in the graph")
                continue
            cursor = None
            while True:
                r = self._call(
                    "conversations_history",
                    channel=cid,
                    oldest=f"{oldest / 1000:.6f}" if oldest else "0",
                    limit=200,
                    cursor=cursor,
                )
                for m in r["messages"]:
                    if item := self.normalize(m, cid, herb_id, rows[0]["name"]):
                        items.append(item)
                cursor = (r.get("response_metadata") or {}).get("next_cursor")
                if not cursor:
                    break
        self._polled_ms = now
        return items

    def sync_access(self) -> dict[str, int]:
        """Org mode: each mapped channel's privacy, and a private one's members, from Slack
        into the graph (D109). A private Slack channel must feed a Yaan channel of its own:
        merged with another, its messages would be shown to the other channel's readers."""
        from app import org

        by_target: dict[str, list[str]] = {}
        for slack_name, target in org.channel_map(self.conf).items():
            by_target.setdefault(target, []).append(slack_name)
        ids = self.channel_ids()
        rows, members = [], {}
        for target, names in sorted(by_target.items()):
            if unseen := [n for n in names if n not in ids]:
                # never guess "public" for a channel we can't see (it may have turned private),
                # nor keep what it was: unknown, so hidden, until the bot sees it again (D132)
                rows.append({"id": target, "visibility": "unknown"})
                self.problems.append(f"the bot can't see #{unseen[0]}: /invite @yaan there")
                continue
            private = [n for n in names if n in self._private]
            if private and len(names) > 1:
                raise ConnectorError(
                    f"connectors.yaml maps #{', #'.join(names)} to {target!r}, and "
                    f"#{private[0]} is private: give a private channel a Yaan channel of its own"
                )
            if not private:
                rows.append({"id": target, "visibility": "public"})
                continue
            rows.append({"id": target, "visibility": "private"})
            members[target] = set(self.members(ids[private[0]]))
        org.ensure_people(self.graph, [e for m in members.values() for e in m])
        return org.set_channel_access(self.graph, rows, members)

    def members(self, cid: str) -> list[str]:
        """The people in a Slack channel (bots left out), as person ids."""
        return [self.who(u) for u in self.member_ids(cid) if not self.is_bot(u)]

    def member_ids(self, cid: str) -> list[str]:
        """The Slack accounts in a channel."""
        out: list[str] = []
        cursor = None
        while True:
            r = self._call("conversations_members", channel=cid, limit=200, cursor=cursor)
            out += r["members"]
            cursor = (r.get("response_metadata") or {}).get("next_cursor")
            if not cursor:
                return out

    def workspace(self) -> tuple[set[str], set[str]]:
        """(the company's own people, bots) in Slack, read whole at most every ACCESS_EVERY_MS.
        Neither set holds a guest or someone another company brought through Slack Connect."""
        now = now_ms()
        if self._own is None or now - self._own[0] >= ACCESS_EVERY_MS:
            team, cursor = self._call("auth_test").get("team_id"), None
            staff: set[str] = set()
            bots: set[str] = set()
            while True:
                r = self._call("users_list", limit=1000, cursor=cursor)
                for u in r["members"]:
                    if u.get("is_bot") or u["id"] == "USLACKBOT":
                        bots.add(u["id"])
                    elif not (
                        u.get("deleted")
                        or u.get("is_restricted")
                        or u.get("is_ultra_restricted")
                        or u.get("is_stranger")
                        or u.get("team_id", team) != team
                    ):
                        staff.add(u["id"])
                cursor = (r.get("response_metadata") or {}).get("next_cursor")
                if not cursor:
                    break
            self._own = (now, staff, bots)
        return self._own[1], self._own[2]

    def outsider(self, user: str | None) -> bool:
        """Is this Slack account anyone but the company's own people? The demo's sandbox has
        nobody to keep out."""
        return not base.is_demo() and user not in self.workspace()[0]

    def outsiders(self, cid: str) -> bool:
        """Can anyone outside the company read this channel? Yes when Slack won't say."""
        if base.is_demo():
            return False
        now = now_ms()
        known = self._outside.get(cid)
        if known and now - known[0] < ACCESS_EVERY_MS:
            return known[1]
        try:
            staff, bots = self.workspace()
            info = self._call("conversations_info", channel=cid)["channel"]
            found = bool(info.get("is_ext_shared") or info.get("is_pending_ext_shared"))
            found = found or any(u not in staff and u not in bots for u in self.member_ids(cid))
        except ConnectorError:
            return True  # not kept: the next question asks Slack again
        self._outside[cid] = (now, found)
        return found

    def forget_access(self) -> None:
        """Slack said a membership or a channel changed: read who is where again."""
        self._channels = self._own = None
        self._outside.clear()

    def is_bot(self, user: str) -> bool:
        self.user_name(user)  # one users.info call per account, which also says "bot"
        return user in self._bots

    def plain(self, text: str) -> str:
        """Slack markup to the plain text HERB messages have: <url|label> -> label (url),
        <@U123> -> @eid_… of the person that account plays."""
        text = LINK.sub(lambda m: f"{m[2]} ({m[1]})" if m[2] else m[1], text or "")
        return MENTION.sub(lambda m: "@" + self.who(m[1]), text)

    def who(self, user: str | None, text: str = "") -> str:
        """The person a Slack account is; in org mode with its profile name (one users.info
        call per account, cached), so a person met here is registered under a real name."""
        name = self.user_name(user) if user and not base.is_demo() else None
        email = self._emails.get(user or "")  # verified by Slack: finds them across tools (D130)
        return self.maps.person("slack", user, text, name=name, email=email)

    def user_name(self, user: str) -> str | None:
        if user not in self._names:
            try:
                profile = self._call("users_info", user=user)["user"]
                self._names[user] = profile.get("real_name") or profile.get("name")
                self._emails[user] = (profile.get("profile") or {}).get("email")
                if profile.get("is_bot") or profile.get("is_app_user"):
                    self._bots.add(user)
            except ConnectorError:  # no users:read scope, or a deleted user: keep the id
                self._names[user] = None
        return self._names[user]

    def normalize(self, m: dict[str, Any], cid: str, herb_id: str, herb_name: str) -> Item | None:
        text = m.get("text") or ""
        by_bot = bool(m.get("bot_id")) or m.get("subtype") == "bot_message"
        if not text or m.get("subtype") in SKIP_SUBTYPES - {"bot_message"}:
            return None  # channel events aren't company knowledge
        if by_bot and not (base.is_demo() and text.startswith(SEEDED)):
            return None  # Yaan's own answers, cards and notifications: never read back
        text = self.plain(m["text"])
        author = self.who(m.get("user"), text)
        created = ts_ms(m["ts"])
        edited = (m.get("edited") or {}).get("ts")
        thread = m.get("thread_ts")
        # a reply names its thread's root: its conversation, read with it (D126)
        root = base.synthetic_id("msg", "slack", f"{cid}-{thread}") if thread != m["ts"] else None
        a = Artifact(
            id=base.synthetic_id("msg", "slack", f"{cid}-{m['ts']}"),
            kind="message",
            product_hint=self.maps.product_of("slack", herb_id),
            channel_id=herb_id,
            ts_ms=created,
            ts_iso=iso(created),
            author_eid=author,
            text=text,
            raw_ref=f"slack:{cid}:{m['ts']}",
            meta={
                "channel_name": herb_name,
                "sender": author,
                "synthetic": base.is_demo(),
                "source": "slack",
                "slack_channel": cid,
                "slack_ts": m["ts"],
            }
            | ({"thread_id": root} if thread and root else {}),
        )
        return Item(a, updated_ms=ts_ms(edited) if edited else created)

    def deletion(self, cid: str, ts: str, herb_id: str) -> Item:
        """A message Slack no longer holds: only its id matters (the runner forgets it)."""
        a = Artifact(
            id=base.synthetic_id("msg", "slack", f"{cid}-{ts}"),
            kind="message",
            product_hint=self.maps.product_of("slack", herb_id),
            channel_id=herb_id,
            ts_ms=ts_ms(ts),
            ts_iso=iso(ts_ms(ts)),
            text="",
            raw_ref=f"slack:{cid}:{ts}",
            meta={"source": "slack", "slack_channel": cid, "slack_ts": ts},
        )
        return Item(a, updated_ms=now_ms(), deleted=True)

    def heard(self) -> list[Item]:
        """The events the bot queued since the last round, as items: a new message or reply,
        an edit (only when its words changed: Slack also sends one when a link preview
        appears, and each would cost a model call), or a deletion (a deleted root that keeps
        its replies arrives as an edit into a "tombstone")."""
        with _heard_lock:
            events = list(_heard)
            _heard.clear()
        if not events:
            return []
        try:
            return self._items(events)
        except Exception:  # nothing heard is lost to a failed round: the next one retries
            with _heard_lock:
                _heard.extendleft(reversed(events))
            raise

    def _items(self, events: list[dict[str, Any]]) -> list[Item]:
        names = {v: k for k, v in self.channel_ids().items()}
        mapped = org.channel_map(self.conf)
        channels: dict[str, list[dict[str, Any]]] = {}
        out = []
        for ev in events:
            cid = ev.get("channel") or ""
            herb_id = mapped.get(names.get(cid, ""))
            if not herb_id:
                continue  # a channel Yaan doesn't read
            if herb_id not in channels:
                channels[herb_id] = db.run("get_channel", {"id": herb_id}, graph=self.graph).rows
            if not channels[herb_id]:
                continue
            sub = ev.get("subtype")
            if sub == "message_deleted":
                prev = ev.get("previous_message") or {}
                out.append(self.deletion(cid, ev.get("deleted_ts") or prev["ts"], herb_id))
                continue
            if sub == "message_changed":
                m, prev = ev.get("message") or {}, ev.get("previous_message") or {}
                if m.get("subtype") == "tombstone":
                    out.append(self.deletion(cid, m["ts"], herb_id))
                    continue
                if self.plain(m.get("text") or "") == self.plain(prev.get("text") or ""):
                    continue
                ev = m
            if item := self.normalize(ev, cid, herb_id, channels[herb_id][0]["name"]):
                out.append(item)
        return out

    def sweep(self, days: float | None = None) -> list[Item]:
        """The reconciliation sweep (D126): what the socket missed while Yaan was down. Over
        the last `days` (connectors.yaml `sweep_days`, default 14), per mapped channel: every
        message and reply Slack holds, against what the graph holds from that channel. New or
        changed ones come back as items; ones the graph holds that Slack doesn't, as
        deletions, but only from a complete read: a thread whose replies couldn't be read, or
        whose root is older than the window and wasn't read, is left alone."""
        days = float(self.conf.get("sweep_days", SWEEP_DAYS) if days is None else days)
        since_ms = now_ms() - int(days * 86_400_000)
        oldest = f"{since_ms / 1000:.6f}"
        out: list[Item] = []
        for slack_name, herb_id in org.channel_map(self.conf).items():
            cid = self.channel_ids().get(slack_name)
            rows = db.run("get_channel", {"id": herb_id}, graph=self.graph).rows
            if not cid or not rows:
                raise ConnectorError(f"#{slack_name} can't be swept: run a sync first")
            prefix = base.synthetic_id("msg", "slack", f"{cid}-x")[:-1]
            held = {
                r["id"]: r
                for r in db.run_all(
                    "held_messages",
                    {"channel_id": herb_id, "since_ms": since_ms, "prefix": prefix},
                    cap=200_000,
                    graph=self.graph,
                    timeout_ms=30_000,
                )
            }
            found = self.pages("conversations_history", channel=cid, oldest=oldest)
            roots = {m["ts"] for m in found if m.get("reply_count")}
            # replies the graph holds under a root older than the window: read those too
            roots |= {
                r["thread_id"].rsplit("-", 1)[1] for r in held.values() if r.get("thread_id")
            }
            unread: set[str] = set()
            for ts in sorted(roots):
                try:
                    replies = self.pages("conversations_replies", channel=cid, ts=ts, oldest=oldest)
                except ConnectorError:
                    unread.add(base.synthetic_id("msg", "slack", f"{cid}-{ts}"))
                    continue
                found += [m for m in replies if m["ts"] != ts]
            slack: dict[str, Item] = {}
            for m in found:
                if item := self.normalize(m, cid, herb_id, rows[0]["name"]):
                    slack[item.artifact.id] = item
            for aid, item in slack.items():
                if aid not in held or held[aid]["text"] != item.artifact.text:
                    out.append(item)  # missed, or edited while Yaan was down
            for aid, r in held.items():
                if aid in slack or (r.get("thread_id") or aid) in unread:
                    continue
                out.append(self.deletion(cid, aid.rsplit("-", 1)[1], herb_id))
        return out

    def pages(self, method: str, **kw: Any) -> list[dict[str, Any]]:
        """Every message of a paged history or replies read."""
        out, cursor = [], None
        while True:
            r = self._call(method, limit=200, cursor=cursor, **kw)
            out += r.get("messages") or []
            cursor = (r.get("response_metadata") or {}).get("next_cursor")
            if not cursor:
                return out

    # --- writing ---------------------------------------------------------------------------
    def post(self, action: dict[str, Any], resolve: render.Resolve | None = None) -> str | None:
        """Notifications go to the alerts channel; a correction of a Slack message goes into
        its thread. Anything else belongs to another tool. Rendered as Block Kit (D083)."""
        target = action.get("target_id") or ""
        resolve = resolve or self.link
        # the action's id rides along as message metadata, so a retry finds it (D110)
        meta = {"event_type": "yaan_action", "event_payload": {"action_id": action["id"]}}
        if action["kind"] == "notify_owner":
            channel = self.alerts_channel()
            if done := self.marked(action, channel, oldest_ms=action.get("decided_ms")):
                return done
            text, blocks = render.slack_notify(action, resolve)
            r = self._call(
                "chat_postMessage",
                channel=channel,
                text=text,
                blocks=blocks,
                unfurl_links=False,
                metadata=meta,
            )
            return self.permalink(channel, r["ts"])
        prefix = base.id_prefix("msg", "slack")
        if target.startswith(prefix):
            cid, _, ts = target.removeprefix(prefix).partition("-")
            if done := self.marked(action, cid, thread=ts):
                return done
            r = self._call(
                "chat_postMessage",
                channel=cid,
                thread_ts=ts,
                text=f"Correction from Yaan: {action.get('target_name') or 'this message'}",
                blocks=render.slack_correction(action, resolve),
                unfurl_links=False,
                metadata=meta,
            )
            return self.permalink(cid, r["ts"])
        return None

    def marked(
        self,
        action: dict[str, Any],
        channel: str,
        oldest_ms: int | None = None,
        thread: str | None = None,
    ) -> str | None:
        """The message an earlier try of `action` already posted (by its metadata), if any."""
        if thread:
            r = self._call(
                "conversations_replies", channel=channel, ts=thread, include_all_metadata=True
            )
        else:
            oldest = f"{oldest_ms / 1000:.6f}" if oldest_ms else None
            r = self._call(
                "conversations_history",
                channel=channel,
                oldest=oldest,
                include_all_metadata=True,
                limit=200,
            )
        for m in r.get("messages") or []:
            meta = m.get("metadata") or {}
            payload = meta.get("event_payload") or {}
            if meta.get("event_type") == "yaan_action" and payload.get("action_id") == action["id"]:
                return self.permalink(channel, m["ts"])
        return None

    def link(self, artifact_id: str) -> render.Link | None:
        """A Slack message's label and permalink, built without an API call per message."""
        prefix = base.id_prefix("msg", "slack")
        if not artifact_id.startswith(prefix):
            return None
        cid, _, ts = artifact_id.removeprefix(prefix).partition("-")
        if self._team_url is None:
            try:
                self._team_url = self._call("auth_test").get("url") or ""
            except ConnectorError:
                self._team_url = ""
        names = {v: k for k, v in (self._channels or {}).items()}
        label = f"Message in #{names[cid]}" if cid in names else "Slack message"
        url = f"{self._team_url}archives/{cid}/p{ts.replace('.', '')}" if self._team_url else None
        return label, url

    def yaan_channel(self, slack_channel_id: str) -> str | None:
        """The Yaan channel a Slack channel feeds, by its Slack id (None: not mapped)."""
        names = {v: k for k, v in self.channel_ids().items()}
        return org.channel_map(self.conf).get(names.get(slack_channel_id, ""))

    def alerts_channel(self) -> str:
        name = self.conf.get("alerts_channel") or "yaan-alerts"
        cid = self.channel_ids().get(name)
        if not cid:
            raise ConnectorError(f"the bot can't see #{name}: /invite @yaan there")
        return cid

    def permalink(self, channel: str, ts: str) -> str:
        return self._call("chat_getPermalink", channel=channel, message_ts=ts)["permalink"]

    def _call(self, method: str, **kwargs: Any) -> Any:
        kwargs = {k: v for k, v in kwargs.items() if v is not None}
        try:
            return getattr(self.client, method)(**kwargs)
        except SlackApiError as e:  # fail loudly, with Slack's own reason
            message = f"Slack {method}: {e.response.get('error', e)}"
            limited = getattr(e.response, "status_code", None) == 429
            if limited or e.response.get("error") == "ratelimited":  # after the client's retries
                headers = getattr(e.response, "headers", None) or {}
                raise base.RateLimited(message, float(headers.get("Retry-After") or 60)) from e
            raise ConnectorError(message) from e


# --- the bot: @yaan questions and alert cards ----------------------------------------------
IN_A_DM = (
    "\n_Not everyone in this channel can see those sources, so this answer leaves them out. "
    "Send me the question as a direct message for an answer from everything you can see._"
)
OUTSIDERS = (
    "\n_People from outside the company can read this channel, so this answer uses only what was "
    "said in it._"
)
STAFF_ONLY = "I answer only this company's own members, not guests or people from other companies."


def answer_text(out: dict[str, Any], permalink: Callable[[str], str | None]) -> str:
    """Yaan's answer in Slack mrkdwn: the text, then each citation with its verbatim quote and,
    for a Slack message, a link back to it."""
    text = re.sub(r"\*\*(.+?)\*\*", r"*\1*", out["answer_markdown"])
    if out.get("hidden_sources"):
        text += f"\n_{out['hidden_sources']} sources hidden: you can't see them in Yaan._"
    if out["abstain"] or not out["citations"]:
        return text
    lines = [text, "", "_Sources (each quote checked word for word):_"]
    for c in out["citations"]:
        link = permalink(c["artifact_id"])
        where = f"<{link}|{c['artifact_id']}>" if link else f"`{c['artifact_id']}`"
        lines.append(f"[{c['n']}] {where}: “{c['quote']}”")
    return "\n".join(lines)


def alert_blocks(
    alert: dict[str, Any], decided: str | None = None, resolve: render.Resolve | None = None
) -> list[dict[str, Any]]:
    """An alert as a Slack card (render.alert_blocks): what changed, the evidence, who it
    reaches, Approve / Dismiss, or the verdict once given."""
    return render.alert_blocks(alert, decided, resolve)


class SlackBot:
    """The Socket Mode app: `@yaan` questions, alert cards, button clicks, and a nudge to the
    runner when a mapped channel gets a message (so it syncs now, not at the next poll)."""

    def __init__(self, bot_token: str, app_token: str, graph: str, on_message: Callable[[], None]):
        from slack_bolt import App

        self.app = App(token=bot_token)
        self.app_token, self.graph, self.on_message = app_token, graph, on_message
        self.connector = SlackConnector(self.app.client, graph)
        # each Slack user's questions, as /ask counts a signed-in person's (D124)
        self.per_minute, self.per_day = limits.person_limits()
        # Links to sources in other tools; the runner sets one over every connector.
        self.resolve: render.Resolve = self.connector.link
        self.app.event("app_mention")(self._mention)
        self.app.event("message")(self._message)
        for name in ACCESS_EVENTS:  # who may read a channel changed: re-read it now (D132)
            self.app.event(name)(self._access_changed)
        # lore_*: buttons on cards posted before the rename (D144)
        for prefix in ("yaan", "lore"):
            self.app.action(f"{prefix}_approve")(self._verdict("approved"))
            self.app.action(f"{prefix}_dismiss")(self._verdict("dismissed"))

    def start(self) -> None:
        from slack_bolt.adapter.socket_mode import SocketModeHandler

        self.handler = SocketModeHandler(self.app, self.app_token)
        self.handler.connect()  # returns; the socket runs on its own threads
        _live["socket"] = True  # messages arrive as events: history becomes the safety net

    def _access_changed(self, event: dict[str, Any]) -> None:
        access_changed(event)
        self.connector.forget_access()  # a guest may have joined a channel (D147)
        self.on_message()  # the next round reads it

    def _permalink(self, artifact_id: str) -> str | None:
        prefix = base.id_prefix("msg", "slack")
        if not artifact_id.startswith(prefix):
            return None
        cid, _, ts = artifact_id.removeprefix(prefix).partition("-")
        try:
            return self.connector.permalink(cid, ts)
        except ConnectorError:
            return None

    def limited(self, user: str | None) -> str | None:
        """Why this Slack user may not ask now, or None. Counted per account, like /ask."""
        key = user or "unknown"
        if not self.per_minute.allow(key):
            n = self.per_minute.per_minute
            return f"You've asked {n} questions in a minute: try again shortly."
        if not self.per_day.allow(key):
            return f"You've asked {self.per_day.per_minute} questions today: the daily limit."
        return None

    def payer(self, user: str | None) -> str | None:
        """Whose daily budget an answer counts against: the asker, in org mode (D124)."""
        return self.connector.who(user) if user and not base.is_demo() else None

    def _mention(self, event: dict[str, Any], say: Callable[..., Any]) -> None:
        from app.agent import access, loop

        question = MENTION.sub("", event.get("text") or "").strip()
        thread = event.get("thread_ts") or event["ts"]
        if len(question) < 3:
            hint = "Ask me about the company, e.g. `@yaan who knows the export module?`"
            say(text=hint, thread_ts=thread)
            return
        if refusal := self.limited(event.get("user")):
            say(text=refusal, thread_ts=thread)
            return
        try:
            # Posted in the channel, so it may use only what everyone there can read, not
            # what the asker alone may (D109); a DM to the bot answers from all of that.
            cid = event.get("channel") or ""
            channel = self.connector.yaan_channel(cid)
            outside = self.connector.outsiders(cid) or self.connector.outsider(event.get("user"))
            scope = access.Access.audience(channel, self.graph, outsiders=outside)
            product = self.connector.maps.product_of("slack", channel)
            out = loop.answer(
                question,
                product,
                graph=self.graph,
                audience=scope,
                payer=self.payer(event.get("user")),
            )
            asker = self.connector.who(event.get("user"))
            audit.safely(  # posted in the channel: everyone there was shown it
                lambda: audit.answered(self.graph, out, asker, "slack-channel", channel=channel)
            )
        except Exception as e:  # shown in the thread, never a made-up answer
            say(text=f"I couldn't answer: {type(e).__name__}: {e}", thread_ts=thread)
            return
        text = answer_text({**out, "hidden_sources": 0}, self._permalink)
        if outside:
            text += OUTSIDERS
        elif out.get("hidden_sources"):
            text += IN_A_DM
        say(text=text, thread_ts=thread, unfurl_links=False)

    def _direct(self, event: dict[str, Any], say: Callable[..., Any]) -> None:
        """A direct message to the bot: answered from everything the asker may read (W7)."""
        from app.agent import loop

        question = MENTION.sub("", event.get("text") or "").strip()
        if len(question) < 3:
            return
        if refusal := self.limited(event.get("user")):
            say(text=refusal)
            return
        try:
            if self.connector.outsider(event.get("user")):
                say(text=STAFF_ONLY)
                return
            viewer = self.connector.who(event.get("user"))
            out = loop.answer(
                question,
                self.connector.maps.product,
                graph=self.graph,
                viewer_id=viewer,
                payer=self.payer(event.get("user")),
            )
            audit.safely(lambda: audit.answered(self.graph, out, viewer, "slack-dm"))
        except Exception as e:  # shown to the asker, never a made-up answer
            say(text=f"I couldn't answer: {type(e).__name__}: {e}")
            return
        say(text=answer_text(out, self._permalink), unfurl_links=False)

    def _message(self, event: dict[str, Any], say: Callable[..., Any] | None = None) -> None:
        if event.get("channel_type") == "im":
            if say is not None and not event.get("bot_id") and not event.get("subtype"):
                self._direct(event, say)
            return
        if hear(event):  # a message, reply, edit or deletion: the loop takes it now (D126)
            self.on_message()

    def _verdict(self, verdict: str) -> Callable[..., None]:
        def handle(ack: Callable[[], None], body: dict[str, Any], client: WebClient) -> None:
            from app.sentinel import approve, live

            ack()
            alert_id = body["actions"][0]["value"]
            user = body["user"]["id"]
            person = self.connector.who(user)
            channel, ts = body["channel"]["id"], body["message"]["ts"]
            try:
                graph = live.demo_graph(self.graph)
                if not base.is_demo():  # the approver may not have posted anything yet
                    from app import org

                    org.ensure_people(graph, [person])
                out = approve.respond(alert_id, verdict, person, graph=graph)
                statement = out["decision"]["statement"]
                icon = ":white_check_mark:" if verdict == "approved" else ":no_entry_sign:"
                note = f"{icon} *{verdict.capitalize()}* by <@{user}> · {statement}"
            except Exception as e:
                note = f"Couldn't record it: {e}"
            alert = next((a for a in _alerts(self.graph) if a["id"] == alert_id), {"id": alert_id})
            alert = base.public_alert(alert, self.graph)  # the card stays as open as it was
            blocks = (
                alert_blocks(alert, decided=note, resolve=self.resolve)
                if "summary" in alert
                else None
            )
            client.chat_update(channel=channel, ts=ts, text=note, blocks=blocks)
            self.on_message()  # deliver the approved drafts now

        return handle

    def post_card(self, alert: dict[str, Any]) -> str:
        channel = self.connector.alerts_channel()
        r = self.connector._call(
            "chat_postMessage",
            channel=channel,
            text=alert["summary"],
            blocks=alert_blocks(alert, resolve=self.resolve),
            unfurl_links=False,
        )
        return r["ts"]


def _alerts(graph: str) -> list[dict[str, Any]]:
    from app.sentinel import engine

    return engine.list_alerts(graph=graph)


def now_ms() -> int:
    return int(time.time() * 1000)
