"use client";

import { useEffect, useRef } from "react";

const DURATION_MS = 900;
const easeOut = (t: number) => 1 - Math.pow(1 - t, 3);

/**
 * Renders a formatted integer, server-rendered so it's correct with no JS.
 * On scroll into view it counts up from 0 to the value once, unless the
 * visitor prefers reduced motion (then the final value is shown as-is).
 * Mirrors the IntersectionObserver settings SiteEnhancements uses for
 * scroll-reveal, so both trigger at the same point on the page.
 */
export default function StatValue({ value }: { value: number }) {
  const ref = useRef<HTMLSpanElement>(null);

  useEffect(() => {
    const el = ref.current;
    if (!el) return;

    const reduce = window.matchMedia(
      "(prefers-reduced-motion: reduce)",
    ).matches;
    if (reduce || !("IntersectionObserver" in window)) return;

    let done = false;
    const io = new IntersectionObserver(
      (entries) => {
        entries.forEach((entry) => {
          if (!entry.isIntersecting || done) return;
          done = true;
          io.unobserve(entry.target);

          const start = performance.now();
          const tick = (now: number) => {
            const progress = Math.min((now - start) / DURATION_MS, 1);
            const current = Math.round(value * easeOut(progress));
            el.textContent = current.toLocaleString("en-US");
            if (progress < 1) requestAnimationFrame(tick);
          };
          el.textContent = "0";
          requestAnimationFrame(tick);
        });
      },
      { rootMargin: "0px 0px -8% 0px", threshold: 0.08 },
    );
    io.observe(el);

    return () => io.disconnect();
  }, [value]);

  return <span ref={ref}>{value.toLocaleString("en-US")}</span>;
}
