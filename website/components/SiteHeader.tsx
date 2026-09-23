"use client";

import { useState } from "react";
import { logout, useSession } from "@/lib/auth";

export type SiteHeaderLink = {
  href: string;
  label: string;
  external?: boolean;
  className?: string;
};

const DEFAULT_LINKS: SiteHeaderLink[] = [
  { href: "/", label: "Home" },
  { href: "/download", label: "Download" },
  { href: "/login", label: "Log in" },
  { href: "/signup", label: "Sign up" },
];

const AUTH_HREFS = new Set(["/login", "/signup"]);

type SiteHeaderProps = {
  brandHref?: string;
  navLabel?: string;
  links?: SiteHeaderLink[];
};

function displayLabel(user: { display_name: string; email: string }): string {
  const name = (user.display_name || "").trim();
  if (name) return name;
  return user.email;
}

/** Shared sticky header for the whole site. Matches homepage markup so
 * SiteEnhancements (theme toggle + mobile nav) keeps working. */
export default function SiteHeader({
  brandHref = "/",
  navLabel = "Site",
  links = DEFAULT_LINKS,
}: SiteHeaderProps) {
  const session = useSession();
  const [signingOut, setSigningOut] = useState(false);

  // The homepage's nav carries both the section links and the site links, so
  // it runs out of row width well before the 4-link navs on the app pages —
  // fold it into the menu button at a wider viewport threshold.
  const dense = links.length > 6;

  const contentLinks = links.filter((link) => !AUTH_HREFS.has(link.href));
  const guestLinks = links.filter((link) => AUTH_HREFS.has(link.href));

  const onSignOut = async () => {
    if (signingOut) return;
    setSigningOut(true);
    try {
      await logout();
    } finally {
      setSigningOut(false);
    }
  };

  return (
    <header className={dense ? "site-header site-header--dense" : "site-header"}>
      <div className="wrap nav-row">
        <a className="brand" href={brandHref} aria-label="aanya, home">
          <span className="brand-name">aanya</span>
        </a>

        <button
          className="nav-toggle"
          type="button"
          aria-expanded="false"
          aria-controls="site-nav"
        >
          <span className="nav-toggle-bar"></span>
          <span className="nav-toggle-bar"></span>
          <span className="visually-hidden">Menu</span>
        </button>

        <nav
          id="site-nav"
          className={dense ? "site-nav site-nav--dense" : "site-nav"}
          aria-label={navLabel}
        >
          {contentLinks.map((link) =>
            link.external ? (
              <a
                key={link.href + link.label}
                href={link.href}
                className={link.className}
                target="_blank"
                rel="me noopener"
              >
                {link.label}
              </a>
            ) : (
              <a
                key={link.href + link.label}
                href={link.href}
                className={link.className}
              >
                {link.label}
              </a>
            ),
          )}

          {/* Auth slot: guest links / skeleton / signed-in. CSS + data-auth
              hide the wrong state before paint for returning visitors. */}
          {session.status === "signed_in" ? (
            <span className="nav-auth nav-auth-in">
              <a href="/account" className="nav-account">
                {displayLabel(session.user)}
              </a>
              <button
                type="button"
                className="nav-sign-out"
                onClick={onSignOut}
                disabled={signingOut}
              >
                {signingOut ? "Signing out…" : "Sign out"}
              </button>
            </span>
          ) : session.status === "signed_out" ? (
            guestLinks.map((link) => (
              <a
                key={link.href + link.label}
                href={link.href}
                className={`nav-auth-guest${link.className ? ` ${link.className}` : ""}`}
              >
                {link.label}
              </a>
            ))
          ) : (
            <>
              {guestLinks.map((link) => (
                <a
                  key={link.href + link.label}
                  href={link.href}
                  className={`nav-auth-guest${link.className ? ` ${link.className}` : ""}`}
                >
                  {link.label}
                </a>
              ))}
              <span
                className="nav-auth-slot"
                aria-hidden="true"
              >
                <span className="nav-auth-slot-bar" />
                <span className="nav-auth-slot-bar nav-auth-slot-bar--short" />
              </span>
            </>
          )}

          <button
            className="theme-toggle"
            type="button"
            aria-label="Switch colour scheme"
            title="Switch colour scheme"
          >
            <svg
              className="icon-sun"
              viewBox="0 0 24 24"
              aria-hidden="true"
              focusable="false"
            >
              <circle
                cx="12"
                cy="12"
                r="4"
                fill="none"
                stroke="currentColor"
                strokeWidth="1.6"
              />
              <path
                d="M12 2.5v3M12 18.5v3M2.5 12h3M18.5 12h3M5.3 5.3l2.1 2.1M16.6 16.6l2.1 2.1M5.3 18.7l2.1-2.1M16.6 7.4l2.1-2.1"
                stroke="currentColor"
                strokeWidth="1.6"
                strokeLinecap="round"
              />
            </svg>
            <svg
              className="icon-moon"
              viewBox="0 0 24 24"
              aria-hidden="true"
              focusable="false"
            >
              <path
                d="M20 14.5A8.5 8.5 0 0 1 9.5 4a8.5 8.5 0 1 0 10.5 10.5Z"
                fill="none"
                stroke="currentColor"
                strokeWidth="1.6"
                strokeLinejoin="round"
              />
            </svg>
          </button>
        </nav>
      </div>
    </header>
  );
}
