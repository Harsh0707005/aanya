"use client";

import { useSession } from "@/lib/auth";
import { PRELAUNCH } from "@/lib/launch";
import { LogoMark } from "@/components/Logo";

export type SiteHeaderLink = {
  href: string;
  label: string;
  external?: boolean;
  className?: string;
};

const DEFAULT_LINKS: SiteHeaderLink[] = PRELAUNCH
  ? [
      { href: "/", label: "Home" },
      { href: "/waitlist", label: "Join the waitlist", className: "nav-cta" },
    ]
  : [
      { href: "/", label: "Home" },
      { href: "/download", label: "Download" },
    ];

/** The bar carries exactly one auth control (added by the header itself, not
 * passed in `links`): "Sign in" for guests, a compact account item once signed
 * in. /login links on to /signup, so both stay one click apart. Sign-out lives
 * on /account. */
const AUTH_CONTROLS = 1;

/** Signed-in admins get ONE extra plain link ("Admin" -> /admin). It is not an
 * auth control (the bar still has exactly one of those); it only changes how
 * many controls the row has to fit, so it is counted into `dense` below. */
const ADMIN_LINK: SiteHeaderLink = { href: "/admin", label: "Admin" };

/** Homepage-sized navs (4 section anchors + Download + auth = 6 controls) run
 * out of row width well before the 3-control navs on the app pages, so they
 * fold into the menu button at a wider viewport (see the 1030px block in
 * globals.css). Keyed on the real number of rendered controls. */
const DENSE_ABOVE = 4;

type SiteHeaderProps = {
  brandHref?: string;
  navLabel?: string;
  links?: SiteHeaderLink[];
};

/** Short label for the bar: display name, else the email local-part (never the
 * full address, so the row stays short). */
function displayLabel(user: { display_name: string; email: string }): string {
  const name = (user.display_name || "").trim();
  if (name) return name;
  const email = (user.email || "").trim();
  const local = email.split("@")[0] || email;
  return local || "Account";
}

function initialOf(label: string): string {
  const first = Array.from(label.trim())[0];
  return first ? first.toUpperCase() : "A";
}

/** Shared sticky header for the whole site. Matches homepage markup so
 * SiteEnhancements (theme toggle + mobile nav) keeps working. */
export default function SiteHeader({
  brandHref = "/",
  navLabel = "Site",
  links = DEFAULT_LINKS,
}: SiteHeaderProps) {
  const session = useSession();

  // Admin-only: nothing at all is rendered for guests / non-admins (no
  // placeholder, no reserved width), so their header is byte-for-byte unchanged.
  const showAdmin = session.status === "signed_in" && session.user.is_admin === true;

  const shown = PRELAUNCH ? links.filter((l) => !/^\/(download|signup|login)\b/.test(l.href)) : links;
  const contentLinks = showAdmin ? [...shown, ADMIN_LINK] : shown;
  // Before launch guests get no "Sign in" (admins use /login directly).
  const hideGuestAuth = PRELAUNCH && session.status !== "signed_in";
  const dense = contentLinks.length + (hideGuestAuth ? 0 : AUTH_CONTROLS) > DENSE_ABOVE;

  const headerClass = [
    "site-header",
    dense ? "site-header--dense" : "",
    showAdmin ? "site-header--admin" : "",
  ]
    .filter(Boolean)
    .join(" ");

  return (
    <header className={headerClass}>
      <div className="wrap nav-row">
        <a className="brand" href={brandHref} aria-label="aanya, home">
          <LogoMark className="brand-mark" />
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

          {/* Auth slot: ONE control. CSS + data-auth hide the wrong state
              before paint for returning visitors (data-auth="pending" shows
              the skeleton instead of a flash of "Sign in"). */}
          {session.status === "signed_in" ? (
            <a
              href="/account"
              className="nav-account"
              aria-label={`Account: ${displayLabel(session.user)}`}
            >
              <span className="nav-avatar" aria-hidden="true">
                {initialOf(displayLabel(session.user))}
              </span>
              <span className="nav-account-name">
                {displayLabel(session.user)}
              </span>
            </a>
          ) : hideGuestAuth ? null : session.status === "signed_out" ? (
            <a href="/login" className="nav-auth-guest nav-signin">
              Sign in
            </a>
          ) : (
            <>
              <a href="/login" className="nav-auth-guest nav-signin">
                Sign in
              </a>
              <span className="nav-auth-slot" aria-hidden="true">
                <span className="nav-avatar nav-avatar--skeleton" />
                <span className="nav-auth-slot-bar" />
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
