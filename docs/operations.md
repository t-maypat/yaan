# Operating Yaan

For whoever runs Yaan for a team, in org mode. Setup comes first: [Use your own data](../README.md#use-your-own-data). Every setting named here is explained in [`.env.example`](../.env.example).

## Sign-in

By default people sign in with a token: `./yaan token issue "Priya Shah"` prints it once, and `./yaan token revoke "Priya Shah"` ends it.

**With Google, Okta or Entra ID.** The `sso` profile runs oauth2-proxy for you. Set `YAAN_AUTH=header`, `YAAN_AUTH_PROXY_SECRET` and the `OAUTH2_PROXY_*` settings in `.env`, then open port 4180:

```sh
docker compose --profile app --profile sso up -d
```

**With your own proxy** (oauth2-proxy, Cloudflare Access). Set `YAAN_AUTH=header`. The proxy must send the user's email in `X-Forwarded-Email` and `YAAN_AUTH_PROXY_SECRET` in `X-Yaan-Proxy-Secret`.

Either way, only people listed in `people.yaml` get in. Those with `admin: true` also see the Admin page (worker, dead letters, tokens, spend, people not yet listed), Graph health and Evaluation.

## Backups

One file holds the graph and everything kept beside it: tokens, connector cursors, the people met in your tools, the spend ledger and the audit log. A restore loses no item and reads none twice.

```sh
./yaan backup --keep 7        # data/backups/<graph>-<time>.tar.gz and its .sha256
./yaan restore data/backups/<file> --as yaan_check   # a trial: the graph only, under another name
./yaan restore data/backups/<file> --force           # the real thing; stop the worker first
```

**Big graphs.** FalkorDB answers nothing while it writes a graph's copy, about 20 s per 1.4 GB in use. When that would pass about 30 s, `yaan backup` refuses. Use `--files-only` instead: Yaan saves its own files, then FalkorDB saves in the background. Copy FalkorDB's volume after that.

**What you forgot stays forgotten.** A backup made before `yaan forget` or `yaan erase` still holds the words. Yaan keeps the ids of what was removed beside the graph, and a restore on the same machine removes those things again.

## Memory and persistence

FalkorDB keeps the graph in memory, capped by `FALKORDB_MAXMEMORY` (2 GB by default). An item takes about 7 KB, measured, so a year at 5,000 items a day needs about 13 GB. `retention_days` bounds it.

At the cap FalkorDB refuses every write, deletion included. Yaan warns from 80% on `/health` and the Admin page, and `./yaan persistence` shows the numbers.

A crash loses at most about a minute of writes. An append-only file brings that down to about a second. On a new deployment, set `FALKORDB_APPENDONLY=yes`. On an existing one, run `./yaan persistence aof` **first**: started with the setting over a snapshot-only volume, FalkorDB comes up empty.

## Retention and audit

`retention_days` in `connectors.yaml`, for every tool or per tool, makes the worker forget older items daily, as if the tool had deleted them. A decision that only they supported goes too, since Yaan states nothing it can't quote.

The audit log records who was shown which items, by id, never their words. Read it with `./yaan audit --person <id>` or on the Admin page. It keeps 13 months (`YAAN_AUDIT_MONTHS`), and `yaan erase` removes a person from it.

## Logs and metrics

Logs are JSON lines (`docker compose logs api worker`): one per request with its `X-Request-ID`, and one per connector round with its numbers.

`/metrics` serves Prometheus text to admins, or to a scraper holding `YAAN_METRICS_TOKEN`: requests by route and status, graph memory, today's spend, the worker's rounds and items, dead letters, tools backing off, and where Yaan and your tools disagree. `./yaan connectors check` makes that comparison now.

## How fresh it is

Slack messages arrive over its socket; the other tools are polled every 30 s. Once an item arrives, it is in the graph and checked by the Sentinel in 1.5 to 12 s, measured at the demo's size.
