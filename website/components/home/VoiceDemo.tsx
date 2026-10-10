"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import Notch, { type NotchState } from "./Notch";

/**
 * Talk to her: hold Space (or the button) and she listens. Let go and she
 * answers. Press again while she is talking and she stops to listen, the way
 * saying "aanya" over her works in the app.
 */

const ASKS = [
  { you: "what's on my calendar today?", her: "Three things: standup at ten, lunch with Sam, and the design review at four." },
  { you: "remind me to call mum at six", her: "Done. I'll nudge you at six." },
  { you: "how much did I spend on cloud this month?", her: "$412. Most of it is the GPU server, it ran all weekend." },
  { you: "reply to Lena and say Friday works", her: "Sent. I told her Friday works and kept your usual sign-off." },
];
const INTERRUPT = { you: "actually, make it Thursday", her: "Changed it. Lena now has Thursday." };

export default function VoiceDemo() {
  const [state, setState] = useState<NotchState>("idle");
  const [you, setYou] = useState("");
  const [her, setHer] = useState("");
  const [typed, setTyped] = useState(0);
  const [interrupted, setInterrupted] = useState(false);
  const next = useRef(0);
  const holding = useRef(false);
  const timers = useRef<number[]>([]);
  const root = useRef<HTMLDivElement | null>(null);
  const visible = useRef(false);
  const pickRef = useRef<{ you: string; her: string } | null>(null);
  const stateRef = useRef<NotchState>("idle");
  stateRef.current = state;

  const clear = () => {
    timers.current.forEach((t) => window.clearTimeout(t));
    timers.current = [];
  };

  const start = useCallback(() => {
    if (holding.current) return;
    holding.current = true;
    clear();
    const wasTalking = stateRef.current === "speaking";
    const pick = wasTalking && her && !interrupted ? INTERRUPT : ASKS[next.current % ASKS.length];
    if (!(wasTalking && !interrupted)) next.current += 1;
    setInterrupted(wasTalking);
    setYou(pick.you);
    setHer("");
    setTyped(0);
    setState("listening");
    // the words appear as you "say" them
    for (let i = 1; i <= pick.you.length; i++) {
      timers.current.push(window.setTimeout(() => setTyped(i), i * 32));
    }
    pickRef.current = pick;
  }, [her, interrupted]);

  const stop = useCallback(() => {
    if (!holding.current) return;
    holding.current = false;
    const pick = pickRef.current;
    if (!pick) return;
    clear();
    setTyped(pick.you.length);
    setState("thinking");
    timers.current.push(
      window.setTimeout(() => {
        setState("speaking");
        setHer(pick.her);
      }, 900),
    );
    timers.current.push(window.setTimeout(() => setState("idle"), 9000));
  }, []);

  useEffect(() => {
    const el = root.current;
    if (!el) return;
    const io = new IntersectionObserver(([e]) => (visible.current = e.isIntersecting), { threshold: 0.4 });
    io.observe(el);
    const typing = (t: EventTarget | null) =>
      t instanceof HTMLElement && (t.isContentEditable || /INPUT|TEXTAREA|SELECT|BUTTON/.test(t.tagName));
    const down = (e: KeyboardEvent) => {
      if (e.code !== "Space" || e.repeat || !visible.current || typing(e.target)) return;
      e.preventDefault();
      start();
    };
    const up = (e: KeyboardEvent) => {
      if (e.code !== "Space" || !visible.current) return;
      e.preventDefault();
      stop();
    };
    window.addEventListener("keydown", down);
    window.addEventListener("keyup", up);
    return () => {
      io.disconnect();
      window.removeEventListener("keydown", down);
      window.removeEventListener("keyup", up);
      clear();
    };
  }, [start, stop]);

  return (
    <div className="vd" ref={root}>
      <div className="vd-screen">
        <Notch state={state} text={state === "speaking" ? (interrupted ? "Changed it." : "Here you go.") : ""} />
        <div className="vd-talk" aria-live="polite">
          {you ? (
            <p className="talk talk--you"><span>You</span>aanya, {you.slice(0, typed)}{state === "listening" ? <i className="caret" /> : null}</p>
          ) : (
            <p className="pd-hint">Hold <kbd>Space</kbd> to talk. Let go when you're done.</p>
          )}
          {her ? <p className="talk talk--her"><span>aanya</span>{her}</p> : null}
          {state === "speaking" && !interrupted ? (
            <p className="vd-tip">Press <kbd>Space</kbd> again while she talks to cut in.</p>
          ) : null}
        </div>
      </div>
      <button
        type="button"
        className={`vd-hold${state === "listening" ? " is-on" : ""}`}
        onPointerDown={(e) => {
          e.preventDefault();
          start();
        }}
        onPointerUp={stop}
        onPointerLeave={stop}
        onKeyDown={(e) => {
          if ((e.key === "Enter" || e.key === " ") && !e.repeat) {
            e.preventDefault();
            start();
          }
        }}
        onKeyUp={(e) => {
          if (e.key === "Enter" || e.key === " ") stop();
        }}
      >
        <span className="vd-mic" aria-hidden="true" />
        {state === "listening" ? "Listening… let go to send" : "Hold to talk"}
      </button>
    </div>
  );
}
