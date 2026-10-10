"use client";

import { useEffect, useRef, useState } from "react";
import VoiceDemo from "./VoiceDemo";
import PointDemo from "./PointDemo";
import { ConnectorsDemo, MonitorsDemo, TeachDemo, WorkDemo } from "./MoreDemos";

/**
 * "Try her": one tab per new ability, each with a demo you can play with.
 * Keys 1-6 switch tabs while the section is on screen; arrows move between
 * tabs when one is focused.
 */

const FEATURES = [
  {
    id: "voice",
    tab: "Voice",
    title: "Say “aanya”. Then just talk.",
    points: ["Answers in a sentence or two", "Cut in any time, she stops and listens", "Correct yourself mid-sentence, she gets it"],
    Demo: VoiceDemo,
  },
  {
    id: "point",
    tab: "Point and ask",
    title: "Point at it. Ask “what's this?”",
    points: ["Your pointer leaves a trail while she listens", "She reads what's under it", "Answers about that exact spot"],
    Demo: PointDemo,
  },
  {
    id: "teach",
    tab: "Teach her",
    title: "Show her once. She remembers how.",
    points: ["Record yourself doing it, talking as you go", "She learns the pages, steps and shortcuts", "Next time she just does it"],
    Demo: TeachDemo,
  },
  {
    id: "monitors",
    tab: "Monitors",
    title: "Tell her what to watch for.",
    points: ["Describe it in plain words", "She checks quietly, nothing runs when nothing changed", "You hear about it the moment it happens"],
    Demo: MonitorsDemo,
  },
  {
    id: "connectors",
    tab: "Your apps",
    title: "Over a thousand apps, one click each.",
    points: ["Approve in your browser, done", "Work and personal accounts, side by side", "No keys ever pass through aanya"],
    Demo: ConnectorsDemo,
  },
  {
    id: "work",
    tab: "In the background",
    title: "Hand it off. Keep working.",
    points: ["Several jobs at once", "Plain-words progress as it happens", "Nothing pops up over what you're doing"],
    Demo: WorkDemo,
  },
] as const;

export default function FeatureExplorer() {
  const [active, setActive] = useState(0);
  const root = useRef<HTMLDivElement | null>(null);
  const tabs = useRef<(HTMLButtonElement | null)[]>([]);
  const visible = useRef(false);

  useEffect(() => {
    const el = root.current;
    if (!el) return;
    const io = new IntersectionObserver(([e]) => (visible.current = e.isIntersecting), { threshold: 0.3 });
    io.observe(el);
    const onKey = (e: KeyboardEvent) => {
      if (!visible.current || e.metaKey || e.ctrlKey || e.altKey) return;
      const t = e.target as HTMLElement | null;
      if (t && (t.isContentEditable || /INPUT|TEXTAREA|SELECT/.test(t.tagName))) return;
      const n = Number(e.key);
      if (n >= 1 && n <= FEATURES.length) setActive(n - 1);
    };
    window.addEventListener("keydown", onKey);
    return () => {
      io.disconnect();
      window.removeEventListener("keydown", onKey);
    };
  }, []);

  const onTabKey = (e: React.KeyboardEvent, i: number) => {
    let to = -1;
    if (e.key === "ArrowRight" || e.key === "ArrowDown") to = (i + 1) % FEATURES.length;
    if (e.key === "ArrowLeft" || e.key === "ArrowUp") to = (i - 1 + FEATURES.length) % FEATURES.length;
    if (e.key === "Home") to = 0;
    if (e.key === "End") to = FEATURES.length - 1;
    if (to < 0) return;
    e.preventDefault();
    setActive(to);
    tabs.current[to]?.focus();
  };

  const f = FEATURES[active];
  const Demo = f.Demo;

  return (
    <div className="fx" ref={root}>
      <div className="fx-tabs" role="tablist" aria-label="Try her">
        {FEATURES.map((x, i) => (
          <button
            key={x.id}
            ref={(el) => {
              tabs.current[i] = el;
            }}
            id={`tab-${x.id}`}
            type="button"
            role="tab"
            aria-selected={i === active}
            aria-controls={`demo-${x.id}`}
            tabIndex={i === active ? 0 : -1}
            className="fx-tab"
            onClick={() => setActive(i)}
            onKeyDown={(e) => onTabKey(e, i)}
          >
            <kbd aria-hidden="true">{i + 1}</kbd>
            {x.tab}
          </button>
        ))}
      </div>
      <div className="fx-panel" id={`demo-${f.id}`} role="tabpanel" aria-labelledby={`tab-${f.id}`} key={f.id}>
        <div className="fx-copy">
          <h3>{f.title}</h3>
          <ul>
            {f.points.map((p) => (
              <li key={p}>{p}</li>
            ))}
          </ul>
          <p className="fx-keys">
            Press <kbd>1</kbd>–<kbd>6</kbd> to switch.
          </p>
        </div>
        <div className="fx-demo">
          <Demo />
        </div>
      </div>
    </div>
  );
}
