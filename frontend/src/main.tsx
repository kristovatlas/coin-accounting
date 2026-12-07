// The app shell (M0.3): claims the session, shows the node status and offers Quit. React renders
// all text, so chain data and error messages are always escaped (T-104); no inline styles (CSP).
import { StrictMode, useEffect, useState, type KeyboardEvent } from "react";
import { createRoot } from "react-dom/client";

import { claimSession, getStatus, quit, SessionError, takeBootstrapToken, type NodeStatus } from "./api/client";
import "./app.css";
import { Events } from "./views/Events";
import { Graph } from "./views/Graph";
import { Holdings } from "./views/Holdings";
import { Imports } from "./views/Imports";
import { Prices } from "./views/Prices";
import { Reports } from "./views/Reports";
import { SellPlanner } from "./views/SellPlanner";
import { Tracing } from "./views/Tracing";

// Before anything renders: the token leaves the address bar at once (T-110), and the claim runs
// exactly once, however often React runs the effect below (StrictMode runs it twice in development).
const session = claimSession(takeBootstrapToken());

type State =
  | { kind: "starting" }
  | { kind: "ready"; session: string; status: NodeStatus }
  | { kind: "stopped" }
  | { kind: "error"; message: string };

// One tab per view (#655). Every view stays mounted and only the active one is shown, so state,
// running jobs and polling don't depend on which tab is open. The URL hash is the bootstrap
// token's alone (T-110), so the open tab is remembered in sessionStorage, never in the URL.
const TABS = [
  { id: "holdings", label: "Holdings" },
  { id: "import", label: "Import" },
  { id: "events", label: "Events" },
  { id: "graph", label: "Graph" },
  { id: "tracing", label: "Coin tracing" },
  { id: "planner", label: "Sell planner" },
  { id: "reports", label: "Reports" },
  { id: "prices", label: "Prices" },
] as const;
type TabId = (typeof TABS)[number]["id"];
const TAB_KEY = "tab";

function initialTab(): TabId {
  const saved = window.sessionStorage.getItem(TAB_KEY);
  return TABS.find((t) => t.id === saved)?.id ?? TABS[0].id;
}

function view(id: TabId, session: string) {
  switch (id) {
    case "holdings":
      return <Holdings session={session} />;
    case "import":
      return <Imports session={session} />;
    case "events":
      return <Events session={session} />;
    case "graph":
      return <Graph session={session} />;
    case "tracing":
      return <Tracing session={session} />;
    case "planner":
      return <SellPlanner session={session} />;
    case "reports":
      return <Reports session={session} />;
    case "prices":
      return <Prices session={session} />;
  }
}

function Views({ session }: { session: string }) {
  const [active, setActive] = useState<TabId>(initialTab);

  function open(id: TabId) {
    setActive(id);
    window.sessionStorage.setItem(TAB_KEY, id);
  }

  function onKeyDown(event: KeyboardEvent<HTMLElement>) {
    // Arrow keys move between tabs, Home and End to the first and last, as in the WAI-ARIA tabs pattern.
    const i = TABS.findIndex((t) => t.id === active);
    let to: number;
    if (event.key === "ArrowRight") to = (i + 1) % TABS.length;
    else if (event.key === "ArrowLeft") to = (i - 1 + TABS.length) % TABS.length;
    else if (event.key === "Home") to = 0;
    else if (event.key === "End") to = TABS.length - 1;
    else return;
    event.preventDefault();
    const next = TABS[to].id;
    open(next);
    document.getElementById(`tab-${next}`)?.focus();
  }

  return (
    <>
      <nav className="tabs" role="tablist" aria-label="Views" onKeyDown={onKeyDown}>
        {TABS.map((t) => (
          <button
            key={t.id}
            id={`tab-${t.id}`}
            type="button"
            role="tab"
            aria-selected={t.id === active}
            aria-controls={`panel-${t.id}`}
            tabIndex={t.id === active ? 0 : -1}
            onClick={() => open(t.id)}
          >
            {t.label}
          </button>
        ))}
      </nav>
      {TABS.map((t) => (
        <div
          key={t.id}
          id={`panel-${t.id}`}
          className="tab-panel"
          role="tabpanel"
          aria-labelledby={`tab-${t.id}`}
          hidden={t.id !== active}
        >
          {view(t.id, session)}
        </div>
      ))}
    </>
  );
}

function describe(status: NodeStatus): string {
  return status.online
    ? `Connected to Bitcoin Core (${status.chain}).`
    : `Offline mode: ${status.reasons.join("; ")}`;
}

function App() {
  const [state, setState] = useState<State>({ kind: "starting" });
  const [quitting, setQuitting] = useState(false);

  useEffect(() => {
    let cancelled = false;
    (async () => {
      try {
        const token = await session;
        const status = await getStatus(token);
        if (!cancelled) setState({ kind: "ready", session: token, status });
      } catch (error) {
        if (!cancelled) setState({ kind: "error", message: (error as Error).message });
      }
    })();
    return () => {
      cancelled = true;
    };
  }, []);

  async function onQuit(token: string) {
    setQuitting(true);
    try {
      await quit(token);
      setState({ kind: "stopped" });
    } catch (error) {
      // A refusal, or no answer at all: the app may still be running, so never say it stopped.
      const message = error instanceof SessionError ? error.message : "The app did not answer. Close it from the terminal.";
      setState({ kind: "error", message });
    }
  }

  return (
    <main>
      <h1>Coin Accounting</h1>
      {state.kind === "starting" && <p id="status">Starting…</p>}
      {state.kind === "error" && <p id="status">{state.message}</p>}
      {state.kind === "stopped" && <p id="status">Coin Accounting has stopped. You can close this tab.</p>}
      {state.kind === "ready" && (
        <>
          <p id="status">{describe(state.status)}</p>
          <button id="quit" type="button" disabled={quitting} onClick={() => onQuit(state.session)}>
            Quit
          </button>
          <Views session={state.session} />
        </>
      )}
    </main>
  );
}

const root = document.getElementById("root");
if (root) {
  createRoot(root).render(
    <StrictMode>
      <App />
    </StrictMode>,
  );
}
