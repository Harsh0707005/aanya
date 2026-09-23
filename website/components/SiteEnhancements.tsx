"use client";

import { useEffect } from "react";

/**
 * Ports js/site.js 1:1 — colour scheme toggle, mobile nav, scroll reveal.
 * Page works without this; it only enhances.
 */
export default function SiteEnhancements() {
  useEffect(() => {
    const html = document.documentElement;

    /* ---- colour scheme toggle ---- */
    /* Light is the site default. Dark is opt-in: with no data-theme the answer
       is "light", never the OS preference. */
    const themeMeta = document.querySelector('meta[name="theme-color"]');
    const applyThemeColor = (mode: string) => {
      if (themeMeta)
        themeMeta.setAttribute(
          "content",
          mode === "dark" ? "#0e0d0b" : "#f5f2ea",
        );
    };
    /* keep the browser-chrome colour honest for a saved dark preference too */
    applyThemeColor(
      html.getAttribute("data-theme") === "dark" ? "dark" : "light",
    );

    const toggle = document.querySelector(".theme-toggle");
    const onThemeClick = () => {
      const current =
        html.getAttribute("data-theme") === "dark" ? "dark" : "light";
      const next = current === "light" ? "dark" : "light";
      html.setAttribute("data-theme", next);
      applyThemeColor(next);
      try {
        localStorage.setItem("aanya-theme", next);
      } catch {
        /* storage unavailable */
      }
    };
    if (toggle) toggle.addEventListener("click", onThemeClick);

    /* ---- mobile nav ---- */
    const navToggle = document.querySelector(".nav-toggle");
    const nav = document.getElementById("site-nav");
    let onNavToggle: (() => void) | undefined;
    let onNavClick: ((e: Event) => void) | undefined;
    let onKeyDown: ((e: KeyboardEvent) => void) | undefined;

    if (navToggle && nav) {
      const setOpen = (open: boolean) => {
        nav.classList.toggle("is-open", open);
        navToggle.setAttribute("aria-expanded", open ? "true" : "false");
      };
      onNavToggle = () => {
        setOpen(navToggle.getAttribute("aria-expanded") !== "true");
      };
      onNavClick = (e: Event) => {
        if ((e.target as Element).closest("a")) setOpen(false);
      };
      onKeyDown = (e: KeyboardEvent) => {
        if (e.key === "Escape") setOpen(false);
      };
      navToggle.addEventListener("click", onNavToggle);
      nav.addEventListener("click", onNavClick);
      document.addEventListener("keydown", onKeyDown);
    }

    /* ---- scroll reveal ---- */
    const items = document.querySelectorAll(".reveal");
    const reduce = window.matchMedia("(prefers-reduced-motion: reduce)").matches;
    let io: IntersectionObserver | undefined;

    if (items.length) {
      if (reduce || !("IntersectionObserver" in window)) {
        items.forEach((el) => el.classList.add("is-visible"));
      } else {
        io = new IntersectionObserver(
          (entries) => {
            entries.forEach((entry) => {
              if (entry.isIntersecting) {
                entry.target.classList.add("is-visible");
                io!.unobserve(entry.target);
              }
            });
          },
          { rootMargin: "0px 0px -8% 0px", threshold: 0.08 },
        );
        items.forEach((el) => io!.observe(el));
      }
    }

    return () => {
      if (toggle) toggle.removeEventListener("click", onThemeClick);
      if (navToggle && onNavToggle)
        navToggle.removeEventListener("click", onNavToggle);
      if (nav && onNavClick) nav.removeEventListener("click", onNavClick);
      if (onKeyDown) document.removeEventListener("keydown", onKeyDown);
      if (io) io.disconnect();
    };
  }, []);

  return null;
}
