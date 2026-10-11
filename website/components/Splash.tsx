"use client";

import { useEffect, useRef, useState } from "react";
import { LogoMark } from "@/components/Logo";

/**
 * Homepage splash, under two seconds: the mark draws itself (tile, then the
 * waves sweep in, then the dot), then flies into its place beside "aanya" in
 * the header while the cover fades.
 *
 * Whether it plays is decided before paint by the script in app/layout.tsx
 * (html.splash-on): once per tab session, never with reduced motion. If the
 * script never runs, the CSS fades the cover out on its own.
 */
export default function Splash() {
  const [gone, setGone] = useState(false);
  const cover = useRef<HTMLDivElement | null>(null);
  const mark = useRef<HTMLDivElement | null>(null);

  useEffect(() => {
    const html = document.documentElement;
    if (!html.classList.contains("splash-on")) {
      setGone(true);
      return;
    }
    try {
      sessionStorage.setItem("aanya-splash", "1");
    } catch {
      /* storage unavailable */
    }
    const finish = () => {
      html.classList.remove("splash-on");
      setGone(true);
    };
    const fly = window.setTimeout(() => {
      const from = mark.current;
      const to = document.querySelector<SVGElement>(".site-header .brand-mark");
      const el = cover.current;
      if (!from || !to || !el) return finish();
      const a = from.getBoundingClientRect();
      const b = to.getBoundingClientRect();
      const dx = b.left + b.width / 2 - (a.left + a.width / 2);
      const dy = b.top + b.height / 2 - (a.top + a.height / 2);
      const s = b.width / a.width;
      const ease = "cubic-bezier(.65,0,.2,1)";
      from.animate(
        [{ transform: "translate(0,0) scale(1)" }, { transform: `translate(${dx}px,${dy}px) scale(${s})` }],
        { duration: 560, easing: ease, fill: "forwards" },
      );
      const bg = el.querySelector<HTMLElement>(".splash-bg") || el;
      bg.animate([{ opacity: 1 }, { opacity: 0 }], {
        duration: 520,
        easing: "ease-out",
        fill: "forwards",
      }).finished.then(() => window.setTimeout(finish, 60), finish);
    }, 1150);
    const safety = window.setTimeout(finish, 2000);
    return () => {
      window.clearTimeout(fly);
      window.clearTimeout(safety);
    };
  }, []);

  if (gone) return null;
  return (
    <div className="splash" ref={cover} aria-hidden="true">
      <div className="splash-bg" />
      <div className="splash-mark" ref={mark}>
        <LogoMark className="splash-logo" />
      </div>
    </div>
  );
}
