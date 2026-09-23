"use client";

/** Shared sticky header for signup / login / download. Matches homepage
 * markup so SiteEnhancements (theme toggle + mobile nav) keeps working. */
export default function SiteHeader() {
  return (
    <header className="site-header">
      <div className="wrap nav-row">
        <a className="brand" href="/" aria-label="aanya, home">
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

        <nav id="site-nav" className="site-nav" aria-label="Site">
          <a href="/">Home</a>
          <a href="/download">Download</a>
          <a href="/login">Log in</a>
          <a href="/signup">Sign up</a>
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
