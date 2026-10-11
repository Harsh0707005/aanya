"use client";

import { useEffect } from "react";

/** Stand-in for pages that are closed before launch: send people to the waitlist. */
export default function ToWaitlist() {
  useEffect(() => {
    window.location.replace("/waitlist/");
  }, []);
  return (
    <main className="wl-page">
      <div className="wrap">
        <p>
          aanya isn&apos;t out yet. <a href="/waitlist/">Join the waitlist</a> to get her first.
        </p>
      </div>
    </main>
  );
}
