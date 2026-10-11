"use client";

import { useEffect, useRef, useState } from "react";
import Notch, { type NotchState } from "./Notch";

/**
 * The hero: a Mac screen with the notch working. Four short scenes play in a
 * loop. Swipe or drag the screen, use the arrows, or tap a dot to change
 * scene; it keeps playing from there. Each scene is a list
 * of beats; a beat sets the notch, what you said, what she said, and how far
 * the little window has got.
 */

type Beat = {
  notch: NotchState;
  notchText?: string;
  you?: string;
  her?: string;
  step: number; // window progress for the scene's own visuals
  ms: number;
};

type Scene = {
  id: "voice" | "interrupt" | "point" | "monitor";
  label: string;
  beats: Beat[];
};

const SCENES: Scene[] = [
  {
    id: "voice",
    label: "Ask out loud",
    beats: [
      { notch: "idle", step: 0, ms: 900 },
      { notch: "listening", you: "aanya, move my three o'clock to tomorrow and let Priya know.", step: 0, ms: 2600 },
      { notch: "thinking", you: "aanya, move my three o'clock to tomorrow and let Priya know.", step: 1, ms: 1500 },
      { notch: "speaking", notchText: "Moved. Priya has the new time.", you: "aanya, move my three o'clock to tomorrow and let Priya know.", her: "Done. It's tomorrow at three, and Priya has the new invite.", step: 2, ms: 3600 },
    ],
  },
  {
    id: "interrupt",
    label: "Interrupt her",
    beats: [
      { notch: "listening", you: "aanya, read me the thread from Lena.", step: 0, ms: 2000 },
      { notch: "speaking", notchText: "Reading Lena's thread…", you: "aanya, read me the thread from Lena.", her: "Lena wrote three times this week. First, on Monday…", step: 1, ms: 2400 },
      { notch: "listening", you: "aanya, actually just the action items.", her: "Lena wrote three times this week. First, on Monday…", step: 1, ms: 2000 },
      { notch: "speaking", notchText: "Two things need you.", you: "aanya, actually just the action items.", her: "Two things need you: sign the contract by Friday, and pick a launch date.", step: 2, ms: 3600 },
    ],
  },
  {
    id: "point",
    label: "Point and ask",
    beats: [
      { notch: "idle", step: 0, ms: 700 },
      { notch: "listening", you: "aanya, what's this?", step: 1, ms: 2600 },
      { notch: "thinking", you: "aanya, what's this?", step: 2, ms: 1400 },
      { notch: "speaking", notchText: "That's Tuesday's deploy.", you: "aanya, what's this?", her: "That spike is Tuesday's deploy. Errors jumped for twelve minutes, then the rollback fixed it.", step: 3, ms: 3800 },
    ],
  },
  {
    id: "monitor",
    label: "She tells you",
    beats: [
      { notch: "idle", step: 0, ms: 1200 },
      { notch: "alert", notchText: "The recruiter replied.", step: 1, ms: 2200 },
      { notch: "speaking", notchText: "Want me to book it?", her: "The recruiter at Northwind replied. They can do Thursday at eleven. Want me to book it?", step: 1, ms: 2600 },
      { notch: "listening", you: "Yes, book it.", her: "The recruiter at Northwind replied. They can do Thursday at eleven. Want me to book it?", step: 1, ms: 1600 },
      { notch: "speaking", notchText: "Booked for Thursday.", you: "Yes, book it.", her: "Booked for Thursday at eleven, and I replied to confirm.", step: 2, ms: 3200 },
    ],
  },
];

function useReducedMotion(): boolean {
  const [reduce, setReduce] = useState(false);
  useEffect(() => {
    const mq = window.matchMedia("(prefers-reduced-motion: reduce)");
    const set = () => setReduce(mq.matches);
    set();
    mq.addEventListener("change", set);
    return () => mq.removeEventListener("change", set);
  }, []);
  return reduce;
}

function SceneWindow({ scene, step }: { scene: Scene["id"]; step: number }) {
  if (scene === "voice") {
    return (
      <div className="stage-win stage-cal">
        <div className="stage-win-bar"><span /><span /><span /><em>Calendar</em></div>
        <div className="cal-grid">
          {["Today", "Tomorrow"].map((day, d) => (
            <div key={day} className="cal-col">
              <p className="cal-day">{day}</p>
              <div className="cal-slot cal-slot--muted">10:00 · Standup</div>
              {d === 0 ? (
                <div className={`cal-slot cal-slot--move${step >= 1 ? " is-leaving" : ""}`}>15:00 · Priya / review</div>
              ) : (
                <div className={`cal-slot cal-slot--move cal-slot--arrive${step >= 2 ? " is-here" : ""}`}>15:00 · Priya / review</div>
              )}
            </div>
          ))}
        </div>
      </div>
    );
  }
  if (scene === "interrupt") {
    return (
      <div className="stage-win stage-mail">
        <div className="stage-win-bar"><span /><span /><span /><em>Mail</em></div>
        {["Contract, final version", "Launch date?", "Re: notes from Monday"].map((s, i) => (
          <div key={s} className={`mail-row${step >= 2 && i < 2 ? " is-picked" : ""}`}>
            <b>Lena</b>
            <span>{s}</span>
          </div>
        ))}
      </div>
    );
  }
  if (scene === "point") {
    return (
      <div className="stage-win stage-chart">
        <div className="stage-win-bar"><span /><span /><span /><em>Errors · last 7 days</em></div>
        <svg viewBox="0 0 300 120" className="chart" aria-hidden="true">
          <path className="chart-line" d="M0 98 L40 94 L80 96 L120 92 L150 90 L165 30 L180 88 L220 93 L260 90 L300 92" />
          <path
            className={`trail${step >= 1 ? " is-drawing" : ""}`}
            d="M250 112 C 210 104, 190 70, 172 52 C 160 40, 150 42, 152 54 C 154 66, 176 66, 178 50 C 180 36, 166 26, 160 34"
          />
          <circle className={`trail-dot${step >= 1 ? " is-on" : ""}`} cx="160" cy="34" r="4" />
        </svg>
        <div className={`chart-callout${step >= 3 ? " is-on" : ""}`}>Tuesday deploy · 12 min</div>
      </div>
    );
  }
  return (
    <div className="stage-win stage-monitors">
      <div className="stage-win-bar"><span /><span /><span /><em>Monitors</em></div>
      {[
        ["Replies from Northwind", "watching mail"],
        ["Price of the Lisbon flight", "every morning"],
        ["Staging server disk", "every hour"],
      ].map(([name, when], i) => (
        <div key={name} className={`mon-row${i === 0 && step >= 1 ? " is-firing" : ""}`}>
          <span className="mon-dot" />
          <span className="mon-name">{name}</span>
          <span className="mon-when">{i === 0 && step >= 2 ? "booked" : when}</span>
        </div>
      ))}
    </div>
  );
}

export default function HeroStage() {
  const reduce = useReducedMotion();
  const [sceneIdx, setSceneIdx] = useState(0);
  const [beatIdx, setBeatIdx] = useState(0);
  const timer = useRef<number | null>(null);
  const drag = useRef<{ x: number; y: number; id: number } | null>(null);

  const go = (i: number) => {
    setSceneIdx(((i % SCENES.length) + SCENES.length) % SCENES.length);
    setBeatIdx(0);
  };

  const onPointerDown = (e: React.PointerEvent) => {
    drag.current = { x: e.clientX, y: e.clientY, id: e.pointerId };
  };
  const onPointerUp = (e: React.PointerEvent) => {
    const d = drag.current;
    drag.current = null;
    if (!d || d.id !== e.pointerId) return;
    const dx = e.clientX - d.x;
    const dy = e.clientY - d.y;
    if (Math.abs(dx) < 40 || Math.abs(dx) < Math.abs(dy) * 1.2) return;
    go(sceneIdx + (dx < 0 ? 1 : -1));
  };

  const scene = SCENES[sceneIdx];
  const beat = reduce ? scene.beats[scene.beats.length - 1] : scene.beats[beatIdx];

  useEffect(() => {
    if (reduce) return;
    timer.current = window.setTimeout(() => {
      if (beatIdx + 1 < scene.beats.length) {
        setBeatIdx(beatIdx + 1);
      } else {
        setSceneIdx((sceneIdx + 1) % SCENES.length);
        setBeatIdx(0);
      }
    }, beat.ms);
    return () => {
      if (timer.current) window.clearTimeout(timer.current);
    };
  }, [reduce, sceneIdx, beatIdx, scene.beats.length, beat.ms]);

  return (
    <figure className="stage" aria-label="aanya at work: the notch at the top of your screen shows when she listens, thinks and answers">
      <div
        className="stage-screen"
        aria-hidden="true"
        onPointerDown={onPointerDown}
        onPointerUp={onPointerUp}
        onPointerCancel={() => (drag.current = null)}
      >
        <div className="stage-menubar">
          <span className="stage-apple" />
          <span>aanya</span>
          <span className="stage-menubar-r">Thu 9:41</span>
        </div>
        <Notch state={beat.notch} text={beat.notchText} />
        <SceneWindow scene={scene.id} step={beat.step} />
        <div className="stage-talk">
          {beat.you ? (
            <p className="talk talk--you" key={`y-${sceneIdx}-${beat.you}`}>
              <span>You</span>
              {beat.you}
            </p>
          ) : null}
          {beat.her ? (
            <p className="talk talk--her" key={`h-${sceneIdx}-${beat.her}`}>
              <span>aanya</span>
              {beat.her}
            </p>
          ) : null}
        </div>
      </div>
      <figcaption className="stage-caption">
        <button type="button" className="stage-arrow" aria-label="Previous scene" onClick={() => go(sceneIdx - 1)}>
          <svg viewBox="0 0 16 16" aria-hidden="true"><path d="M10 3 5 8l5 5" /></svg>
        </button>
        <span className="stage-dots" role="group" aria-label="Scenes">
          {SCENES.map((x, i) => (
            <button
              key={x.id}
              type="button"
              className={i === sceneIdx ? "is-on" : ""}
              aria-label={x.label}
              aria-current={i === sceneIdx ? "true" : undefined}
              onClick={() => go(i)}
            />
          ))}
        </span>
        <button type="button" className="stage-arrow" aria-label="Next scene" onClick={() => go(sceneIdx + 1)}>
          <svg viewBox="0 0 16 16" aria-hidden="true"><path d="M6 3l5 5-5 5" /></svg>
        </button>
        <span aria-live="polite">{scene.label}</span>
      </figcaption>
    </figure>
  );
}
