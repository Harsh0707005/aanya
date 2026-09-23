"use client";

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

type SiteHeaderProps = {
  brandHref?: string;
  navLabel?: string;
  links?: SiteHeaderLink[];
};

/** Shared sticky header for the whole site. Matches homepage markup so
 * SiteEnhancements (theme toggle + mobile nav) keeps working. */
export default function SiteHeader({
  brandHref = "/",
  navLabel = "Site",
  links = DEFAULT_LINKS,
}: SiteHeaderProps) {
  return (
    <header className="site-header">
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

        <nav id="site-nav" className="site-nav" aria-label={navLabel}>
          {links.map((link) =>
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
            )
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
