"use client";

import { useEffect } from "react";

/** The waitlist is closed: anyone can create an account now. Old links and
 * emails that point here land on sign-up. */
export default function WaitlistPage() {
  useEffect(() => {
    window.location.replace("/signup/");
  }, []);
  return (
    <main className="wl-page">
      <div className="wrap">
        <p>
          No waitlist anymore. <a href="/signup/">Create your account</a> and download aanya.
        </p>
      </div>
    </main>
  );
}
