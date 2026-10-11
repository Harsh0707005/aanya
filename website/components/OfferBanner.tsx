"use client";

import { useEffect, useState } from "react";
import { AUTH_API } from "@/lib/auth";
import { FOUNDING } from "@/lib/launch";

/** The founding-member offer. Hidden once the server says the places are gone. */
export default function OfferBanner({ compact = false }: { compact?: boolean }) {
  const [open, setOpen] = useState(true);

  useEffect(() => {
    let live = true;
    fetch(`${AUTH_API}/waitlist/offer`)
      .then((r) => (r.ok ? r.json() : null))
      .then((b) => {
        if (live && b && b.open === false) setOpen(false);
      })
      .catch(() => {});
    return () => {
      live = false;
    };
  }, []);

  if (!open) return null;
  if (compact) {
    return (
      <p className="offer-pill">
        <span className="offer-dot" aria-hidden="true" />
        {FOUNDING.short}
      </p>
    );
  }
  return (
    <div className="offer-banner" role="note">
      <span className="offer-tag">Founding members</span>
      <p>
        <b>1 month free, then 30% off for life.</b> For the first {FOUNDING.limit} people on the
        list, starting when aanya is released.
      </p>
    </div>
  );
}
