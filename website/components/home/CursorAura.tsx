"use client";

import { useEffect, useRef } from "react";

/**
 * A soft amber ring that trails the pointer a beat behind, like the trail
 * aanya draws while she listens. It swells over anything you can click.
 * Fine pointers only; off with reduced motion. The real cursor stays.
 */
export default function CursorAura() {
  const ring = useRef<HTMLDivElement | null>(null);

  useEffect(() => {
    const fine = window.matchMedia("(pointer: fine)").matches;
    const calm = window.matchMedia("(prefers-reduced-motion: reduce)").matches;
    const el = ring.current;
    if (!fine || calm || !el) return;
    let x = -100, y = -100, rx = -100, ry = -100, raf = 0, seen = false;
    const move = (e: PointerEvent) => {
      x = e.clientX;
      y = e.clientY;
      if (!seen) {
        seen = true;
        rx = x;
        ry = y;
        el.classList.add("is-on");
      }
      const hot = (e.target as Element | null)?.closest("a, button, [role=tab], [role=switch], label, input, textarea");
      el.classList.toggle("is-hot", Boolean(hot));
    };
    const leave = () => {
      seen = false;
      el.classList.remove("is-on");
    };
    const loop = () => {
      rx += (x - rx) * 0.18;
      ry += (y - ry) * 0.18;
      el.style.transform = `translate3d(${rx}px, ${ry}px, 0)`;
      raf = requestAnimationFrame(loop);
    };
    window.addEventListener("pointermove", move, { passive: true });
    document.documentElement.addEventListener("pointerleave", leave);
    raf = requestAnimationFrame(loop);
    return () => {
      cancelAnimationFrame(raf);
      window.removeEventListener("pointermove", move);
      document.documentElement.removeEventListener("pointerleave", leave);
    };
  }, []);

  return <div className="aura" ref={ring} aria-hidden="true" />;
}
