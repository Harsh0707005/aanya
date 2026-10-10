"use client";

import { useEffect, useRef, useState } from "react";

/* ==========================================================================
   Teach her: record a demonstration, then watch what she learned.
   ⌘⇧L (or Ctrl⇧L) starts and stops, same as the app.
   ========================================================================== */

const TEACH_STEPS = [
  { at: 1, say: "This is my university portal.", url: "portal.uni.edu", click: "Student login" },
  { at: 3, say: "Attendance lives under Academics.", url: "portal.uni.edu/academics", click: "Academics" },
  { at: 5, say: "Pick the current semester.", url: "portal.uni.edu/academics/attendance", click: "Fall 2026" },
];

export function TeachDemo() {
  const [phase, setPhase] = useState<"ready" | "recording" | "learning" | "learned">("ready");
  const [secs, setSecs] = useState(0);
  const tick = useRef<number | null>(null);
  const phaseRef = useRef(phase);
  phaseRef.current = phase;

  const toggle = () => {
    if (phaseRef.current === "recording") {
      if (tick.current) window.clearInterval(tick.current);
      setPhase("learning");
      window.setTimeout(() => setPhase("learned"), 1600);
      return;
    }
    setSecs(0);
    setPhase("recording");
    tick.current = window.setInterval(() => {
      setSecs((s) => {
        if (s >= 7) {
          if (tick.current) window.clearInterval(tick.current);
          setPhase("learning");
          window.setTimeout(() => setPhase("learned"), 1600);
          return s;
        }
        return s + 1;
      });
    }, 1000);
  };

  useEffect(() => {
    const key = (e: KeyboardEvent) => {
      if ((e.metaKey || e.ctrlKey) && e.shiftKey && e.key.toLowerCase() === "l") {
        const panel = document.getElementById("demo-teach");
        if (!panel || panel.hidden) return;
        e.preventDefault();
        toggle();
      }
    };
    window.addEventListener("keydown", key);
    return () => {
      window.removeEventListener("keydown", key);
      if (tick.current) window.clearInterval(tick.current);
    };
    // toggle reads refs only
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  const shown = TEACH_STEPS.filter((s) => phase !== "ready" && secs >= s.at);
  const current = shown[shown.length - 1];

  return (
    <div className="td">
      <div className="td-browser">
        <div className="td-bar">
          <span className="td-dots"><i /><i /><i /></span>
          <span className="td-url">{current ? current.url : "portal.uni.edu"}</span>
          {phase === "recording" ? (
            <span className="td-rec"><i />Recording · 0:0{secs}</span>
          ) : null}
        </div>
        <div className="td-page">
          {["Student login", "Academics", "Fall 2026"].map((label) => (
            <span key={label} className={`td-btn${current?.click === label ? " is-click" : ""}`}>{label}</span>
          ))}
          {current ? <p className="td-say">“{current.say}”</p> : <p className="td-say td-say--muted">Show her once, talking as you go.</p>}
        </div>
      </div>

      {phase === "learning" ? (
        <p className="td-learning">Learning from what you showed her…</p>
      ) : null}
      {phase === "learned" ? (
        <div className="td-card">
          <p className="td-card-h">Learned: check attendance</p>
          <ol>
            {TEACH_STEPS.map((s) => (
              <li key={s.click}>{s.click}</li>
            ))}
          </ol>
          <p className="td-next"><b>Next time:</b> “aanya, what's my attendance?” She goes straight there.</p>
        </div>
      ) : null}

      <div className="td-actions">
        <button type="button" className={`btn ${phase === "recording" ? "btn-rec" : "btn-primary"}`} onClick={toggle}>
          {phase === "recording" ? "Stop and learn" : phase === "learned" ? "Teach again" : "Start teaching"}
        </button>
        <span className="kbd-hint"><kbd>⌘</kbd><kbd>⇧</kbd><kbd>L</kbd></span>
      </div>
    </div>
  );
}

/* ==========================================================================
   Monitors: switch them on and off, describe a new one, watch one fire.
   ========================================================================== */

type Mon = { id: number; name: string; when: string; on: boolean; fire: string };

const SEED: Mon[] = [
  { id: 1, name: "Replies from the recruiter", when: "the moment one lands", on: true, fire: "The recruiter replied. Thursday at 11 works for them." },
  { id: 2, name: "Lisbon flight under $300", when: "every morning", on: true, fire: "The Lisbon flight dropped to $284. Want me to book it?" },
  { id: 3, name: "Staging disk over 85%", when: "every hour", on: false, fire: "Staging disk hit 88%. I cleared old logs, it's at 61% now." },
];
const IDEAS = ["new PRs on my repo", "rain tomorrow morning", "price drops on the camera"];

export function MonitorsDemo() {
  const [mons, setMons] = useState<Mon[]>(SEED);
  const [toast, setToast] = useState<string | null>(null);
  const [draft, setDraft] = useState("");
  const turn = useRef(0);
  const monsRef = useRef(mons);
  monsRef.current = mons;

  useEffect(() => {
    const id = window.setInterval(() => {
      const on = monsRef.current.filter((m) => m.on);
      if (!on.length) return;
      const m = on[turn.current++ % on.length];
      setToast(m.fire);
      window.setTimeout(() => setToast((t) => (t === m.fire ? null : t)), 3800);
    }, 5200);
    return () => window.clearInterval(id);
  }, []);

  const add = (text: string) => {
    const name = text.trim();
    if (!name) return;
    const watch = name.charAt(0).toUpperCase() + name.slice(1);
    setMons((m) => [
      { id: Date.now(), name: watch, when: "watching now", on: true, fire: `Heads up: ${name}.` },
      ...m,
    ].slice(0, 5));
    setDraft("");
  };

  return (
    <div className="md">
      <div className={`md-toast${toast ? " is-on" : ""}`} aria-live="polite">
        <span className="notch-ping" />
        {toast}
      </div>
      <form
        className="md-new"
        onSubmit={(e) => {
          e.preventDefault();
          add(draft);
        }}
      >
        <span className="md-new-lead">Tell me when</span>
        <input
          value={draft}
          onChange={(e) => setDraft(e.target.value)}
          placeholder="describe it in plain words"
          aria-label="Describe what to watch for"
          maxLength={60}
        />
        <button type="submit" className="md-add" aria-label="Add monitor">↵</button>
      </form>
      <div className="md-ideas">
        {IDEAS.map((i) => (
          <button key={i} type="button" className="chip" onClick={() => add(i)}>+ {i}</button>
        ))}
      </div>
      <ul className="md-list">
        {mons.map((m) => (
          <li key={m.id} className={m.on ? "" : "is-off"}>
            <span>
              <b>{m.name}</b>
              <small>{m.on ? m.when : "paused"}</small>
            </span>
            <button
              type="button"
              role="switch"
              aria-checked={m.on}
              aria-label={`${m.name}: ${m.on ? "on" : "off"}`}
              className="switch"
              onClick={() => setMons((all) => all.map((x) => (x.id === m.id ? { ...x, on: !x.on } : x)))}
            >
              <i />
            </button>
          </li>
        ))}
      </ul>
    </div>
  );
}

/* ==========================================================================
   Connectors: search, connect, add a second account.
   ========================================================================== */

const APPS = [
  "Gmail", "Google Calendar", "Slack", "Notion", "GitHub", "Linear",
  "Outlook", "Teams", "Google Drive", "HubSpot", "Figma", "Stripe",
  "Jira", "Airtable", "Dropbox", "Asana", "Zoom", "Shopify",
];

export function ConnectorsDemo() {
  const [q, setQ] = useState("");
  const [state, setState] = useState<Record<string, string[] | "pending">>({ Gmail: ["work"] });
  const shown = APPS.filter((a) => a.toLowerCase().includes(q.trim().toLowerCase()));

  const connect = (app: string) => {
    const cur = state[app];
    if (cur === "pending") return;
    const names = cur ?? [];
    setState((s) => ({ ...s, [app]: "pending" }));
    window.setTimeout(() => {
      setState((s) => ({ ...s, [app]: [...names, names.length ? "personal" : "work"] }));
    }, 900);
  };

  return (
    <div className="cd">
      <div className="cd-search">
        <span aria-hidden="true">⌕</span>
        <input value={q} onChange={(e) => setQ(e.target.value)} placeholder="Search 1,000+ apps" aria-label="Search apps" />
      </div>
      <ul className="cd-grid">
        {shown.map((app) => {
          const st = state[app];
          const accounts = Array.isArray(st) ? st : [];
          return (
            <li key={app} className={accounts.length ? "is-on" : ""}>
              <span className="cd-mono" aria-hidden="true">{app.slice(0, 1)}</span>
              <span className="cd-name">
                {app}
                {accounts.length ? <small>{accounts.join(" · ")}</small> : null}
              </span>
              <button type="button" className="cd-btn" onClick={() => connect(app)} disabled={st === "pending" || accounts.length >= 2}>
                {st === "pending" ? "Approving…" : accounts.length === 0 ? "Connect" : accounts.length === 1 ? "+ account" : "Connected"}
              </button>
            </li>
          );
        })}
        {shown.length === 0 ? <li className="cd-empty">It's in the other thousand. Connect it in the app.</li> : null}
      </ul>
    </div>
  );
}

/* ==========================================================================
   Background work: tasks that run on their own while your screen stays yours.
   ========================================================================== */

const TASKS = [
  { title: "Find a flight to Lisbon", steps: ["Searching 6 airlines", "Comparing 41 fares", "Holding the best one", "Done: $284, Fri 9:10"] },
  { title: "Fix the signup bug", steps: ["Reading the error", "A coding agent is on it", "Tests passing", "Done: shipped, 1 commit"] },
  { title: "Apply to 3 roles", steps: ["Reading the postings", "Filling application 1 of 3", "Filling 3 of 3", "Done: 3 sent, tracking replies"] },
];

export function WorkDemo() {
  const [t, setT] = useState(0);
  useEffect(() => {
    const id = window.setInterval(() => setT((x) => (x + 1) % 14), 1100);
    return () => window.clearInterval(id);
  }, []);
  return (
    <ul className="wd">
      {TASKS.map((task, i) => {
        const step = Math.min(task.steps.length - 1, Math.max(0, t - i * 2) >> 1);
        const done = step === task.steps.length - 1;
        return (
          <li key={task.title} className={done ? "is-done" : ""}>
            <span className="wd-avatar" aria-hidden="true">{done ? "✓" : ""}</span>
            <span className="wd-body">
              <b>{task.title}</b>
              <small key={step}>{task.steps[step]}</small>
              <span className="wd-bar"><i style={{ width: `${((step + 1) / task.steps.length) * 100}%` }} /></span>
            </span>
          </li>
        );
      })}
      <li className="wd-note">Your screen stays yours. Tabs and apps she opens stay in the background.</li>
    </ul>
  );
}
