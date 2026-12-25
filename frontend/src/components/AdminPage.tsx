import { useCallback, useEffect, useState } from "react";
import { type AdminOverview, type AuditLine, getAdmin, getAudit, retryDead, revokeToken } from "../api";

// Admin (21.7, D133): what someone running Yaan checks, for people.yaml's `admin: true` (everyone
// in the demo, which has no sign-in). The same facts as `yaan connectors status | dead`,
// `yaan token list` and `yaan people`; issuing a token stays in the CLI, where it is shown once.

const usd = (n: number | null | undefined) => (n == null ? "none" : `$${n.toFixed(2)}`);
const day = (iso: string | null | undefined) => (iso ? iso.slice(0, 16).replace("T", " ") : "never");
const START_WORKER = "docker compose --profile app --profile connectors up -d";

// What the worker's state means, and what to do about it when it isn't fine.
function workerNote(w: AdminOverview["worker"]): string {
  if (w.why) return w.why;
  if (w.status === "absent") return `not started here: ${START_WORKER}`;
  if (w.status === "stale") return "its next round is overdue: docker compose logs worker says why";
  return w.working ?? w.warning ?? "every round on time";
}

const tried = (r: { ingested: unknown[]; failed: { why: string }[] }) =>
  `${r.ingested.length} in, ${r.failed.length} failed again${r.failed.length ? `: ${r.failed[0].why}` : ""}`;

export function AdminPage() {
  const [data, setData] = useState<AdminOverview | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState<string | null>(null);
  const [said, setSaid] = useState<string | null>(null);
  const load = useCallback(() => {
    getAdmin().then(setData, (e: Error) => setError(e.message));
  }, []);
  useEffect(load, [load]);

  const act = async (key: string, work: () => Promise<string>) => {
    setBusy(key);
    setSaid(null);
    try {
      setSaid(await work());
      load();
    } catch (e) {
      setSaid((e as Error).message);
    } finally {
      setBusy(null);
    }
  };

  if (error)
    return (
      <p className="mt-10 border-l-4 border-warn bg-warn-soft px-4 py-3 max-w-[68ch]" role="alert">
        The admin page failed: {error}
      </p>
    );
  if (!data) return <p className="mt-10 text-muted">Reading Yaan's state…</p>;

  const { worker, spend, storage } = data;
  const name = (id: string) => data.names[id] ?? id;
  const memory = storage.error
    ? "unknown"
    : storage.cap_mb
      ? `${storage.used_mb} / ${storage.cap_mb} MB`
      : `${storage.used_mb} MB, no cap`;
  const disk = storage.error
    ? storage.error
    : `${storage.aof ? "append-only file + snapshots" : "snapshots"}; last saved ${day(storage.last_save_utc)}${storage.last_save_ok ? "" : ", the last save FAILED"}`;
  const people = Object.entries(spend.by_person);
  const snippet = data.unlisted.length
    ? "people:\n" +
      data.unlisted
        .map((p) => {
          const lines = [`  - name: ${p.name}`, `    id: ${p.id}`];
          if (p.email) lines.push(`    email: ${p.email}`);
          for (const [tool, account] of Object.entries(p.accounts ?? {})) lines.push(`    accounts: {${tool}: ${account}}`);
          return lines.join("\n");
        })
        .join("\n")
    : "";

  return (
    <section className="pt-10 max-w-[64rem]" aria-labelledby="h-admin">
      <h1 id="h-admin" className="font-serif text-[2rem] leading-tight">
        Admin
      </h1>
      <p className="text-muted mt-2 max-w-[62ch]">
        The connector worker, items it couldn't ingest, sign-in tokens, today's model spend and the people Yaan met
        but <span className="font-mono text-[0.9em]">people.yaml</span> doesn't list.
      </p>
      {said && (
        <p className="mt-4 border-l-4 border-rule bg-surface px-4 py-2 max-w-[68ch]" role="status">
          {said}
        </p>
      )}

      <dl className="grid gap-px bg-rule border border-rule mt-6 sm:grid-cols-2 lg:grid-cols-4">
        <Tile label="Connector worker" value={worker.status} note={workerNote(worker)} />
        <Tile label="Spent today" value={`${usd(spend.spent_usd)} / ${usd(spend.cap_usd)}`} note={`answers ${usd(spend.answers_usd)} of ${usd(spend.answer_cap_usd)}`} />
        <Tile label="Dead letters" value={String(data.dead_letters.length)} note="items a connector couldn't ingest" />
        <Tile label="Graph memory" value={memory} note={storage.warning ?? disk} />
      </dl>

      <h2 className="font-semibold mt-10 mb-2">Does Yaan say what your tools say?</h2>
      <Truth check={data.check} />

      <h2 className="font-semibold mt-10 mb-2">Dead letters</h2>
      {data.dead_letters.length ? (
        <>
          <table className="w-full text-[0.92rem]">
            <thead>
              <tr className="border-b border-ink text-left">
                <th className="font-medium py-1">Item</th>
                <th className="font-medium py-1">Why</th>
                <th className="font-medium py-1 text-right">Tries</th>
                <th className="py-1" />
              </tr>
            </thead>
            <tbody>
              {data.dead_letters.map((d) => (
                <tr key={d.id} className="border-b border-rule align-top">
                  <td className="py-1 pr-4 font-mono text-[0.85em] break-all">{d.artifact_id}</td>
                  <td className="py-1 pr-4">
                    {d.error}
                    <span className="text-muted"> ({d.source}, {d.reason})</span>
                  </td>
                  <td className="py-1 text-right">{d.attempts}</td>
                  <td className="py-1 text-right">
                    <button type="button" className="btn btn-line btn-sm" disabled={!!busy}
                      onClick={() => act(d.id, async () => tried(await retryDead(d.id)))}>
                      Retry
                    </button>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
          <button type="button" className="btn btn-line btn-sm mt-3" disabled={!!busy}
            onClick={() => act("all", async () => tried(await retryDead()))}>
            {data.dead_letters.length > 50 ? "Retry the newest 50" : "Retry all"}
          </button>
        </>
      ) : (
        <p className="text-muted">None: every item the connectors brought is in the graph.</p>
      )}

      <h2 className="font-semibold mt-10 mb-2">Sign-in tokens</h2>
      {data.tokens.length ? (
        <table className="w-full text-[0.92rem]">
          <thead>
            <tr className="border-b border-ink text-left">
              <th className="font-medium py-1">Person</th>
              <th className="font-medium py-1">Label</th>
              <th className="font-medium py-1">Expires</th>
              <th className="font-medium py-1">Last used</th>
              <th className="py-1" />
            </tr>
          </thead>
          <tbody>
            {data.tokens.map((t) => (
              <tr key={t.id} className="border-b border-rule">
                <td className="py-1" title={t.person}>{name(t.person)}</td>
                <td className="py-1">{t.label || "–"}</td>
                <td className="py-1">{day(t.expires)}</td>
                <td className="py-1">{day(t.last_used)}</td>
                <td className="py-1 text-right">
                  <button type="button" className="btn btn-line btn-sm" disabled={!!busy}
                    onClick={() => act(t.id, async () => `revoked ${(await revokeToken(t.id)).revoked}`)}>
                    Revoke
                  </button>
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      ) : (
        <p className="text-muted">
          None. Issue one with <span className="font-mono text-[0.9em]">yaan token issue "&lt;name&gt;"</span>.
        </p>
      )}

      <h2 className="font-semibold mt-10 mb-2">Answers by person today</h2>
      {people.length ? (
        <ul className="text-[0.92rem]">
          {people.map(([who, spent]) => (
            <li key={who} className="flex gap-4 border-b border-rule py-1">
              <span title={who}>{name(who)}</span>
              <span className="ml-auto">{usd(spent)} {spend.person_cap_usd != null && `of ${usd(spend.person_cap_usd)}`}</span>
            </li>
          ))}
        </ul>
      ) : (
        <p className="text-muted">No answers charged to a person today.</p>
      )}

      <h2 className="font-semibold mt-10 mb-2">Met in your tools, not in people.yaml</h2>
      {snippet ? (
        <>
          <p className="text-muted max-w-[62ch]">
            Paste into <span className="font-mono text-[0.9em]">people.yaml</span> and give each a role (and an email to sign in
            with); the id keeps their items theirs.
          </p>
          <pre className="card card-pad mt-2 text-[0.85rem] overflow-x-auto">{snippet}</pre>
        </>
      ) : (
        <p className="text-muted">Nobody: everyone Yaan met is listed (or this is the demo).</p>
      )}

      <AuditLog name={name} />
    </section>
  );
}

// The daily comparison with the tools themselves (D154): tickets and pull requests changed in the
// last week, and the ones that stand here otherwise.
function Truth({ check }: { check: AdminOverview["check"] }) {
  const sources = Object.entries(check.sources ?? {});
  if (!sources.length)
    return <p className="text-muted">Not compared yet: the worker asks Jira, Linear, GitHub and GitLab once a day.</p>;
  return (
    <ul className="text-[0.92rem]">
      {sources.map(([source, s]) => (
        <li key={source} className="border-b border-rule py-1">
          <span className="flex gap-4">
            <span className="font-mono text-[0.85em]">{source}</span>
            <span className="ml-auto">{s.error ? `couldn't be asked: ${s.error}` : `${s.agree} of ${s.compared} agree`}</span>
          </span>
          {!!s.missing_ids?.length && <span className="block text-muted break-all">Not here: {s.missing_ids.join(", ")}</span>}
          {s.differing?.map((d) => (
            <span key={d.id} className="block text-muted break-all">
              {d.id}: {d.tool} there, {d.yaan} here
            </span>
          ))}
        </li>
      ))}
      <li className="text-muted py-1">Last compared {day(new Date(check.at_ms ?? 0).toISOString())} UTC.</li>
    </ul>
  );
}

// The access audit log (22.5): item ids only, never words; `yaan audit` reads the same lines.
function AuditLog({ name }: { name: (id: string) => string }) {
  const [person, setPerson] = useState("");
  const [lines, setLines] = useState<AuditLine[] | null>(null);
  const [error, setError] = useState<string | null>(null);
  const load = useCallback((who: string) => {
    getAudit(who.trim() || undefined).then((r) => { setLines(r.lines); setError(null); }, (e: Error) => setError(e.message));
  }, []);
  useEffect(() => load(""), [load]);

  return (
    <>
      <h2 className="font-semibold mt-10 mb-2">Who was shown what</h2>
      <form className="flex gap-2 mb-3 max-w-lg" onSubmit={(e) => { e.preventDefault(); load(person); }}>
        <input className="flex-1 min-w-0 bg-transparent border-0 border-b-2 border-ink py-1 font-mono text-sm" placeholder="a person's eid_ id (empty: everyone)" value={person}
          onChange={(e) => setPerson(e.target.value)} aria-label="Filter by person" />
        <button type="submit" className="btn btn-line btn-sm">Show</button>
      </form>
      {error ? (
        <p className="text-muted">The audit log failed: {error}</p>
      ) : !lines ? (
        <p className="text-muted">Reading the audit log…</p>
      ) : lines.length ? (
        <div className="overflow-x-auto">
          <table className="w-full text-[0.92rem]">
            <thead>
              <tr className="border-b border-ink text-left">
                <th className="font-medium py-1">When (UTC)</th>
                <th className="font-medium py-1">Who</th>
                <th className="font-medium py-1">Through</th>
                <th className="font-medium py-1">What</th>
                <th className="font-medium py-1 text-right">Items shown</th>
              </tr>
            </thead>
            <tbody>
              {lines.map((l, i) => (
                <tr key={`${l.ts}-${i}`} className="border-b border-rule align-top">
                  <td className="py-1 whitespace-nowrap">{day(l.ts)}</td>
                  <td className="py-1" title={l.viewer ?? undefined}>{l.viewer ? name(l.viewer) : "–"}</td>
                  <td className="py-1">{l.via}</td>
                  <td className="py-1 font-mono text-[0.85em] break-all">{l.what}{l.abstained ? " (abstained)" : ""}</td>
                  <td className="py-1 text-right" title={l.ids.slice(0, 20).join("\n")}>{l.ids.length + (l.ids_more ?? 0)}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      ) : (
        <p className="text-muted">Nothing recorded yet.</p>
      )}
    </>
  );
}

function Tile({ label, value, note }: { label: string; value: string; note: string }) {
  return (
    <div className="bg-surface px-4 py-3">
      <dt className="text-sm text-muted">{label}</dt>
      <dd className="text-[1.6rem] font-semibold leading-tight mt-0.5">{value}</dd>
      <dd className="text-[0.8rem] text-muted mt-0.5">{note}</dd>
    </div>
  );
}
