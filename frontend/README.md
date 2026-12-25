# frontend/

Yaan's web UI: Vite + React 19 + TypeScript + Tailwind 4 + Cytoscape.js.

## Run it (from the repo root)
1. API: `uv run --project backend uvicorn app.main:app --reload` (port 8000; FalkorDB up).
2. Once: `npm --prefix frontend install`.
3. `npm --prefix frontend run dev` → http://localhost:5173. Vite proxies the API paths to :8000 (set `YAAN_API` to change it).
4. Type check + production build: `npm --prefix frontend run build` → `frontend/dist/`.

## What's here
- `src/api.ts`: the API client; reads the `/ask` SSE stream with fetch.
- `src/App.tsx`: one run's state; the product picker and the suggested questions (`src/suggestions.ts`, HERB dev questions only).
- `src/components/`: `Walk` (tool steps + the Cypher dialog), `Answer` (`[n]` markers + hover popover), `Sources` (quote cards, read in context), `EvidenceGraph` (Cytoscape), `Timeline` (the as-of slider), `Inbox` (alerts and approvals), `AdminPage`, `GraphHealthPage`, `EvalPage`, and `SignIn` / `FirstRun` for org mode.
- `src/index.css`: the color and type tokens, light and dark.

In the demo anyone can open it, with no account. In org mode people sign in with a token or through your sign-in proxy.
