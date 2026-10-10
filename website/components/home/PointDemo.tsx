"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import Notch, { type NotchState } from "./Notch";

/**
 * Point and ask, for real: move your pointer over the little window and an
 * amber trail follows it, exactly like the one aanya draws while she listens.
 * Rest on something and she answers about that spot.
 */

type Spot = { id: string; x: number; y: number; r: number; q: string; a: string };

// Coordinates are in the 400x250 viewBox of the mock window.
const SPOTS: Spot[] = [
  { id: "spike", x: 205, y: 70, r: 34, q: "what's this spike?", a: "Tuesday's deploy. Errors jumped for 12 minutes, the rollback fixed it." },
  { id: "badge", x: 336, y: 44, r: 30, q: "why is this red?", a: "Two checks failed on the payments service. Want me to rerun them?" },
  { id: "row", x: 112, y: 214, r: 36, q: "who is this?", a: "Maya Chen, your designer. You last spoke Monday about the onboarding screens." },
  { id: "total", x: 300, y: 214, r: 34, q: "is that normal?", a: "No. $412 is twice last month, mostly the new GPU box. I can shut it down at night." },
];

type Pt = { x: number; y: number; t: number };
const TRAIL_MS = 2400;
const DWELL_MS = 650;

export default function PointDemo() {
  const svgRef = useRef<SVGSVGElement | null>(null);
  const [pts, setPts] = useState<Pt[]>([]);
  const [active, setActive] = useState<Spot | null>(null);
  const [notch, setNotch] = useState<NotchState>("idle");
  const [answered, setAnswered] = useState<Spot | null>(null);
  const dwell = useRef<{ id: string; since: number } | null>(null);
  const timers = useRef<number[]>([]);
  const raf = useRef<number | null>(null);

  const clearTimers = () => {
    timers.current.forEach((t) => window.clearTimeout(t));
    timers.current = [];
  };

  const ask = useCallback((spot: Spot) => {
    clearTimers();
    setActive(spot);
    setAnswered(null);
    setNotch("listening");
    timers.current.push(window.setTimeout(() => setNotch("thinking"), 900));
    timers.current.push(
      window.setTimeout(() => {
        setNotch("speaking");
        setAnswered(spot);
      }, 1700),
    );
  }, []);

  // Fade the trail out over time.
  useEffect(() => {
    const tick = () => {
      const now = performance.now();
      setPts((p) => (p.length && now - p[0].t > TRAIL_MS ? p.filter((q) => now - q.t < TRAIL_MS) : p));
      raf.current = requestAnimationFrame(tick);
    };
    raf.current = requestAnimationFrame(tick);
    return () => {
      if (raf.current) cancelAnimationFrame(raf.current);
      clearTimers();
    };
  }, []);

  const onMove = (e: React.PointerEvent<SVGSVGElement>) => {
    const svg = svgRef.current;
    if (!svg) return;
    const box = svg.getBoundingClientRect();
    const x = ((e.clientX - box.left) / box.width) * 400;
    const y = ((e.clientY - box.top) / box.height) * 250;
    const now = performance.now();
    setPts((p) => [...p.slice(-80), { x, y, t: now }]);
    const hit = SPOTS.find((s) => Math.hypot(s.x - x, s.y - y) < s.r);
    if (!hit) {
      dwell.current = null;
      return;
    }
    if (!dwell.current || dwell.current.id !== hit.id) {
      dwell.current = { id: hit.id, since: now };
    } else if (now - dwell.current.since > DWELL_MS && active?.id !== hit.id) {
      dwell.current = { id: hit.id, since: Infinity };
      ask(hit);
    }
  };

  const now = typeof performance !== "undefined" ? performance.now() : 0;
  const path = pts
    .map((p, i) => `${i ? "L" : "M"}${p.x.toFixed(1)} ${p.y.toFixed(1)}`)
    .join(" ");
  const head = pts[pts.length - 1];

  return (
    <div className="pd">
      <div className="pd-screen">
        <Notch state={notch} text={answered ? "Here's what that is." : ""} small />
        <svg
          ref={svgRef}
          className="pd-svg"
          viewBox="0 0 400 250"
          onPointerMove={onMove}
          onPointerLeave={() => (dwell.current = null)}
          aria-hidden="true"
        >
          <rect x="8" y="22" width="384" height="220" rx="10" className="pd-win" />
          <text x="24" y="47" className="pd-title">Overview</text>
          <g className={`pd-badge${active?.id === "badge" ? " is-hot" : ""}`}>
            <rect x="300" y="32" width="72" height="24" rx="12" />
            <text x="336" y="48" textAnchor="middle">2 failing</text>
          </g>
          <path className="pd-chart" d="M24 120 L70 116 L110 118 L150 112 L185 110 L205 62 L225 108 L270 114 L320 110 L376 112" />
          <circle className={`pd-ring${active?.id === "spike" ? " is-hot" : ""}`} cx="205" cy="66" r="14" />
          <line x1="24" y1="160" x2="376" y2="160" className="pd-rule" />
          <g className={`pd-row${active?.id === "row" ? " is-hot" : ""}`}>
            <circle cx="44" cy="212" r="14" />
            <text x="68" y="208" className="pd-strong">Maya Chen</text>
            <text x="68" y="226" className="pd-soft">mentioned you · 2h</text>
          </g>
          <g className={`pd-row${active?.id === "total" ? " is-hot" : ""}`}>
            <text x="260" y="208" className="pd-soft">Cloud this month</text>
            <text x="260" y="230" className="pd-big">$412.08</text>
          </g>
          {pts.length > 1 ? <path d={path} className="pd-trail" /> : null}
          {pts.map((p, i) =>
            i % 3 === 0 ? (
              <circle key={i} cx={p.x} cy={p.y} r={2.2} className="pd-trail-dot" style={{ opacity: Math.max(0, 1 - (now - p.t) / TRAIL_MS) * 0.6 }} />
            ) : null,
          )}
          {head ? <circle cx={head.x} cy={head.y} r={5} className="pd-head" /> : null}
        </svg>
        <div className="pd-talk" aria-live="polite">
          {active ? (
            <p className="talk talk--you"><span>You</span>aanya, {active.q}</p>
          ) : (
            <p className="pd-hint">Move your pointer over the window. Rest on something.</p>
          )}
          {answered ? (
            <p className="talk talk--her"><span>aanya</span>{answered.a}</p>
          ) : null}
        </div>
      </div>
      <div className="pd-keys" role="group" aria-label="Or pick a spot">
        {SPOTS.map((s) => (
          <button key={s.id} type="button" className={`chip${active?.id === s.id ? " is-on" : ""}`} onClick={() => ask(s)}>
            {s.q}
          </button>
        ))}
      </div>
    </div>
  );
}
