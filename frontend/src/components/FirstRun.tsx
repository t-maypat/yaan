import { type ReactNode, useEffect, useState } from "react";
import { type DataMode, getWorker } from "../api";

// The page before there is anything to ask about (D151). It used to show the question box over
// an error from the database; now it says what to run, and App asks again until items are in.
const GUIDE = "https://yaan-brain.vercel.app/docs";
const SEED = "./yaan seed --from https://github.com/t-maypat/yaan/releases/latest/download/lore-snapshot.tar.gz";

export function FirstRun({ mode, admin }: { mode: DataMode; admin: boolean }) {
  return (
    <section className="pt-14 sm:pt-20 max-w-[52rem] mx-auto rise" aria-labelledby="h-first">
      <h1 id="h-first" className="font-serif text-[2.2rem] sm:text-[3rem] leading-none tracking-[-0.02em] text-balance">
        {mode === "org" ? "Yaan hasn't read anything yet." : "Yaan is running. Its graph is empty."}
      </h1>
      {mode === "org" ? <Org admin={admin} /> : <Demo />}
      <p className="mt-8 text-sm text-muted">This page looks again every few seconds and opens by itself once there is something to ask about.</p>
    </section>
  );
}

function Demo() {
  return (
    <div className="grid gap-4 mt-8 md:grid-cols-2">
      <Card title="Look around first">
        <p>
          Load the demo: a made-up company from Salesforce AI Research's HERB benchmark, with its questions ready to
          ask. It needs no API key.
        </p>
        <Command>{SEED}</Command>
      </Card>
      <Card title="Use your own tools">
        <p>
          Set <code>YAAN_DATA_MODE=org</code> and your tools' tokens in <code>.env</code>, name your product and
          channels, then run:
        </p>
        <Command>./yaan init</Command>
        <p className="mt-3">
          <a className="text-link underline underline-offset-2" href={GUIDE}>
            The self-hosting guide
          </a>{" "}
          goes through it step by step.
        </p>
      </Card>
    </div>
  );
}

function Org({ admin }: { admin: boolean }) {
  const [worker, setWorker] = useState<string | null>(null);
  useEffect(() => {
    const look = () => getWorker().then(setWorker, () => setWorker(null));
    look();
    const again = window.setInterval(look, 10_000);
    return () => window.clearInterval(again);
  }, []);
  const [status, ...rest] = (worker ?? "").split(/, working: |, warning: |: /);
  const detail = rest.join(": ");
  return (
    <div className="mt-8 grid gap-4">
      <Card title="The connector worker">
        {worker === null ? (
          <p className="text-muted">Asking how it is doing…</p>
        ) : status === "absent" ? (
          <>
            <p>It isn't running, so nothing comes in. Create the graph, then start it:</p>
            <Command>./yaan init</Command>
            <Command>docker compose --profile app --profile connectors up -d</Command>
          </>
        ) : status === "stale" ? (
          <>
            <p>It was running and stopped reporting. Its log says why:</p>
            <Command>docker compose logs worker</Command>
          </>
        ) : status === "waiting" ? (
          <p>It is running, and waiting: {detail}</p>
        ) : detail ? (
          <p>It is reading your tools: {detail}. A tool's first read covers its last 30 days and can take a while.</p>
        ) : (
          <p>
            It is running, and has found nothing to read so far. Check that <code>connectors.yaml</code> names your
            channels and projects, and that the bot is a member of the Slack channels it should read.
          </p>
        )}
      </Card>
      {admin && (
        <p className="text-sm text-muted">
          The <a className="text-link underline underline-offset-2" href="#admin">Admin page</a> shows what couldn't be
          read, and why.
        </p>
      )}
    </div>
  );
}

function Card({ title, children }: { title: string; children: ReactNode }) {
  return (
    <div className="card card-pad min-w-0">
      <h2 className="card-h mb-2">{title}</h2>
      {children}
    </div>
  );
}

function Command({ children }: { children: string }) {
  return (
    <pre className="mt-3 px-3 py-2 bg-(--surface-2) rounded-lg text-[0.82rem] font-mono whitespace-pre-wrap break-all select-all">
      {children}
    </pre>
  );
}
