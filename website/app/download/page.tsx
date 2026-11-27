"use client";

import { PRELAUNCH } from "@/lib/launch";

import { useCallback, useEffect, useRef, useState } from "react";
import type { KeyboardEvent, ReactNode } from "react";
import SiteHeader from "@/components/SiteHeader";
import { useSession } from "@/lib/auth";
import releaseNotes from "@/data/release-notes.json";

const RELEASES =
  "https://aanya-releases-014490262341.s3.ap-south-1.amazonaws.com/desktop";
const FETCH_TIMEOUT_MS = 8000;

type Platform = "mac" | "windows";
const ORDER: Platform[] = ["mac", "windows"];

type Build = {
  version: string;
  url: string;
  sha256: string;
  size: number;
  releasedAt: string;
  requirement: string;
};

type Load = { status: "loading" } | { status: "ready"; build: Build } | { status: "missing" };

type ReleaseKind = "feature" | "improvement" | "fix" | "maintenance";
type ReleaseEntry = { date: string; kind: ReleaseKind; notes: string[] };

const VERSION_ENTRIES = Object.entries(
  releaseNotes.versions as Record<string, ReleaseEntry>,
);

/* ---------- what each platform is, and how it is published ---------- */

const META: Record<
  Platform,
  {
    name: string;
    manifest: string;
    urlField: string;
    button: string;
    checkCommand: (file: string) => string;
    requirement: (m: Record<string, unknown>) => string;
  }
> = {
  mac: {
    name: "Mac",
    manifest: `${RELEASES}/latest.json`,
    urlField: "dmg_url",
    button: "Download for Mac",
    checkCommand: (f) => `shasum -a 256 ${f}`,
    requirement: (m) => `Apple silicon, macOS ${String(m.min_macos ?? "13.0")} or later`,
  },
  windows: {
    name: "Windows",
    manifest: `${RELEASES}/latest-win.json`,
    urlField: "exe_url",
    button: "Download for Windows",
    checkCommand: (f) => `Get-FileHash ${f} -Algorithm SHA256`,
    requirement: (m) => `64-bit, Windows ${String(m.min_windows ?? "10")} or later`,
  },
};

function parseBuild(p: Platform, json: unknown): Build | null {
  if (!json || typeof json !== "object") return null;
  const m = json as Record<string, unknown>;
  const url = m[META[p].urlField];
  if (
    typeof m.version !== "string" ||
    !m.version ||
    typeof url !== "string" ||
    !url.startsWith("https://") ||
    typeof m.sha256 !== "string" ||
    !m.sha256 ||
    typeof m.size_bytes !== "number" ||
    !(m.size_bytes > 0) ||
    typeof m.released_at !== "string"
  ) {
    return null;
  }
  return {
    version: m.version,
    url,
    sha256: m.sha256,
    size: m.size_bytes,
    releasedAt: m.released_at,
    requirement: META[p].requirement(m),
  };
}

function formatBytes(n: number): string {
  const mb = n / (1024 * 1024);
  if (mb < 1024) return `${Math.round(mb)} MB`;
  return `${(mb / 1024).toFixed(2)} GB`;
}

function formatDate(iso: string, utc = false): string {
  const d = new Date(utc ? `${iso}T00:00:00Z` : iso);
  if (Number.isNaN(d.getTime())) return iso;
  return d.toLocaleDateString("en-US", {
    year: "numeric",
    month: "long",
    day: "numeric",
    ...(utc ? { timeZone: "UTC" } : {}),
  });
}

function fileName(url: string): string {
  return decodeURIComponent(url.split("/").pop() || "aanya");
}

/** Which computer this visitor is on, from what the browser says. */
function detect(): Platform | null {
  const nav = navigator as Navigator & { userAgentData?: { platform?: string } };
  const p = `${nav.userAgentData?.platform || ""} ${navigator.platform || ""} ${navigator.userAgent || ""}`;
  if (/android|iphone|ipad|ipod/i.test(p)) return null;
  if (/win/i.test(p)) return "windows";
  if (/mac/i.test(p)) return "mac";
  return null;
}

/* ---------- small pieces ---------- */

const ICONS: Record<Platform, ReactNode> = {
  mac: (
    <path d="M5 6.5A1.5 1.5 0 0 1 6.5 5h11A1.5 1.5 0 0 1 19 6.5V14H5V6.5ZM3 17h18l-1.2 2H4.2L3 17Z" />
  ),
  windows: (
    <path d="M4 5.5 11 4.5v6.5H4V5.5ZM12.5 4.3 20 3.2V11h-7.5V4.3ZM4 12.5h7V19l-7-1V12.5ZM12.5 12.5H20v8.3l-7.5-1.1v-7.2Z" />
  ),
};

function PlatformIcon({ p }: { p: Platform }) {
  const stroke = p === "mac";
  return (
    <svg
      className="dl-icon"
      viewBox="0 0 24 24"
      aria-hidden="true"
      focusable="false"
      fill={stroke ? "none" : "currentColor"}
      stroke={stroke ? "currentColor" : "none"}
      strokeWidth="1.6"
      strokeLinecap="round"
      strokeLinejoin="round"
    >
      {ICONS[p]}
    </svg>
  );
}

function Mono({ children }: { children: ReactNode }) {
  return <code className="dl-code">{children}</code>;
}

function KindPill({ kind }: { kind: ReleaseKind }) {
  return <span className={`download-kind download-kind-${kind}`}>{kind}</span>;
}

/* ---------- opening it for the first time ---------- */

type Copy = (text: string, key: string) => void;

function steps(p: Platform, copy: Copy, copied: string | null): ReactNode[] {
  const cmd = (text: string, key: string) => (
    <span className="dl-cmd">
      <Mono>{text}</Mono>
      <button className="dl-copy" type="button" onClick={() => copy(text, key)}>
        {copied === key ? "Copied" : "Copy"}
      </button>
    </span>
  );
  if (p === "mac") {
    return [
      <>
        Open the downloaded file and drag <strong>aanya</strong> into your
        Applications folder.
      </>,
      <>
        Open aanya. macOS will say it can&apos;t check the app, because aanya
        isn&apos;t notarized with Apple yet. Close that warning.
      </>,
      <>
        Open System Settings, go to Privacy &amp; Security, scroll down and choose{" "}
        <strong>Open Anyway</strong> next to aanya. You only do this once. If macOS
        says the app is damaged instead, run{" "}
        {cmd("xattr -dr com.apple.quarantine /Applications/aanya.app", "mac-xattr")}
      </>,
      <>Sign in, and say hello.</>,
    ];
  }
  return [
    <>Run the installer you downloaded. It installs for your account only.</>,
    <>
      If Windows says <strong>Windows protected your PC</strong>, that&apos;s because
      the installer isn&apos;t signed yet. Choose <strong>More info</strong>, then{" "}
      <strong>Run anyway</strong>.
    </>,
    <>Open aanya from the Start menu, sign in, and say hello.</>,
  ];
}

/* ---------- the page ---------- */

export default function DownloadPage() {
  const session = useSession();
  const [loads, setLoads] = useState<Record<Platform, Load>>({
    mac: { status: "loading" },
    windows: { status: "loading" },
  });
  const [selected, setSelected] = useState<Platform>("mac");
  const [yours, setYours] = useState<Platform | null>(null);
  const [mobile, setMobile] = useState(false);
  const [copied, setCopied] = useState<string | null>(null);
  const [done, setDone] = useState<Record<string, boolean>>({});
  const [started, setStarted] = useState<Record<string, boolean>>({});
  const tabRefs = useRef<Record<Platform, HTMLButtonElement | null>>({
    mac: null,
    windows: null,
  });

  // What this computer is, unless the link says otherwise (#mac, #windows).
  useEffect(() => {
    const found = detect();
    setYours(found);
    setMobile(found === null && /android|iphone|ipad|ipod/i.test(navigator.userAgent));
    const hash = window.location.hash.replace("#", "") as Platform;
    setSelected(ORDER.includes(hash) ? hash : found ?? "mac");
  }, []);

  // The three release files, all at once.
  useEffect(() => {
    const controller = new AbortController();
    const timer = window.setTimeout(() => controller.abort(), FETCH_TIMEOUT_MS);
    ORDER.forEach(async (p) => {
      let next: Load = { status: "missing" };
      try {
        const res = await fetch(META[p].manifest, {
          signal: controller.signal,
          cache: "no-store",
        });
        if (res.ok) {
          const build = parseBuild(p, await res.json());
          if (build) next = { status: "ready", build };
        }
      } catch {
        /* stays missing */
      }
      setLoads((cur) => ({ ...cur, [p]: next }));
    });
    return () => {
      controller.abort();
      window.clearTimeout(timer);
    };
  }, []);

  const choose = useCallback((p: Platform) => {
    setSelected(p);
    try {
      window.history.replaceState(null, "", `#${p}`);
    } catch {
      /* the page works without a hash */
    }
  }, []);

  const onKey = (e: KeyboardEvent<HTMLButtonElement>, p: Platform) => {
    const i = ORDER.indexOf(p);
    let to: Platform | null = null;
    if (e.key === "ArrowRight" || e.key === "ArrowDown") to = ORDER[(i + 1) % ORDER.length];
    if (e.key === "ArrowLeft" || e.key === "ArrowUp") to = ORDER[(i + ORDER.length - 1) % ORDER.length];
    if (e.key === "Home") to = ORDER[0];
    if (e.key === "End") to = ORDER[ORDER.length - 1];
    if (to) {
      e.preventDefault();
      choose(to);
      tabRefs.current[to]?.focus();
    }
  };

  const copy = async (text: string, key: string) => {
    try {
      if (navigator.clipboard?.writeText) {
        await navigator.clipboard.writeText(text);
      } else {
        const ta = document.createElement("textarea");
        ta.value = text;
        ta.setAttribute("readonly", "");
        ta.style.position = "absolute";
        ta.style.left = "-9999px";
        document.body.appendChild(ta);
        ta.select();
        document.execCommand("copy");
        document.body.removeChild(ta);
      }
      setCopied(key);
      window.setTimeout(() => setCopied((c) => (c === key ? null : c)), 2000);
    } catch {
      setCopied(null);
    }
  };

  const load = loads[selected];
  const meta = META[selected];
  let featuredVersion: string | undefined = VERSION_ENTRIES[0]?.[0];
  for (const p of ORDER) {
    const l = loads[p];
    if (l.status === "ready") {
      featuredVersion = l.build.version;
      break;
    }
  }
  const featured =
    VERSION_ENTRIES.find(([v]) => v === featuredVersion) ?? VERSION_ENTRIES[0];

  return (
    <>
      <a className="skip" href="#main">
        Skip to content
      </a>
      <SiteHeader />

      <main id="main" className="dl-page">
        <div className="wrap">
          <header className="dl-hero">
            <h1>Get aanya on your computer.</h1>
            <p className="dl-lede">
              One app for Mac and Windows. Sign in and your chats, memory and
              connected apps are already there.
            </p>
          </header>

          {mobile ? (
            <p className="dl-mobile" role="note">
              aanya&apos;s app is for computers. Open this page on your Mac or
              Windows computer to download it.
            </p>
          ) : null}

          <section className="dl-chooser" aria-label="Download aanya">
            <div className="dl-tabs" role="tablist" aria-label="Your computer">
              {ORDER.map((p) => (
                <button
                  key={p}
                  ref={(el) => {
                    tabRefs.current[p] = el;
                  }}
                  type="button"
                  role="tab"
                  id={`tab-${p}`}
                  aria-selected={selected === p}
                  aria-controls="dl-panel"
                  tabIndex={selected === p ? 0 : -1}
                  className="dl-tab"
                  onClick={() => choose(p)}
                  onKeyDown={(e) => onKey(e, p)}
                >
                  <PlatformIcon p={p} />
                  <span className="dl-tab-name">{META[p].name}</span>
                  {yours === p ? <span className="dl-tab-you">your computer</span> : null}
                </button>
              ))}
            </div>

            <div
              className="dl-panel"
              id="dl-panel"
              role="tabpanel"
              aria-labelledby={`tab-${selected}`}
              key={selected}
            >
              <div className="dl-get">
                {load.status === "loading" ? (
                  <>
                    <h2 className="dl-panel-title">aanya for {meta.name}</h2>
                    <p className="dl-facts">Checking for the latest version…</p>
                  </>
                ) : null}

                {load.status === "ready" ? (
                  <>
                    <h2 className="dl-panel-title">aanya for {meta.name}</h2>
                    <p className="dl-facts">{load.build.requirement}</p>
                    <a
                      className="btn btn-primary dl-button"
                      href={load.build.url}
                      rel="noopener"
                      onClick={() => setStarted((st) => ({ ...st, [selected]: true }))}
                    >
                      {meta.button}
                    </a>
                    <dl className="dl-details">
                      <div>
                        <dt>Version</dt>
                        <dd>{load.build.version}</dd>
                      </div>
                      <div>
                        <dt>Size</dt>
                        <dd>{formatBytes(load.build.size)}</dd>
                      </div>
                      <div>
                        <dt>Released</dt>
                        <dd>{formatDate(load.build.releasedAt)}</dd>
                      </div>
                    </dl>
                    {started[selected] ? (
                      <p className="dl-started" role="status">
                        Your download should be starting. Follow the steps on the right
                        when it finishes.
                      </p>
                    ) : null}
                    <details className="dl-verify">
                      <summary>Check the download</summary>
                      <p>
                        The file&apos;s SHA-256 checksum, if you want to compare it with
                        what you downloaded.
                      </p>
                      <div className="dl-sha-row">
                        <Mono>{load.build.sha256}</Mono>
                        <button
                          className="dl-copy"
                          type="button"
                          onClick={() => copy(load.build.sha256, `sha-${selected}`)}
                        >
                          {copied === `sha-${selected}` ? "Copied" : "Copy"}
                        </button>
                      </div>
                      <p className="dl-verify-how">
                        To get yours:{" "}
                        <Mono>{meta.checkCommand(fileName(load.build.url))}</Mono>
                      </p>
                    </details>
                  </>
                ) : null}

                {load.status === "missing" ? (
                  <>
                    <h2 className="dl-panel-title">aanya for {meta.name}</h2>
                    <p className="dl-facts">
                      The {meta.name} build isn&apos;t available right now.
                    </p>
                    <p className="dl-missing">
                      It may be mid-release. Try again in a few minutes, or follow{" "}
                      <a href="https://x.com/sheisaanya" rel="me noopener" target="_blank">
                        @sheisaanya
                      </a>{" "}
                      for when it lands.
                    </p>
                  </>
                ) : null}
              </div>

              <div className="dl-first">
                <h3>Opening it for the first time</h3>
                {(() => {
                  const list = steps(selected, copy, copied);
                  const count = list.filter((_, i) => done[`${selected}-${i}`]).length;
                  const next = list.findIndex((_, i) => !done[`${selected}-${i}`]);
                  return (
                    <>
                      <div className="dl-progress" role="status" aria-live="polite">
                        <span className="dl-progress-bar" aria-hidden="true">
                          <span style={{ width: `${(count / list.length) * 100}%` }} />
                        </span>
                        <span className="dl-progress-text">
                          {count === list.length
                            ? "All set. aanya is ready."
                            : `${count} of ${list.length} done`}
                        </span>
                      </div>
                      <ol className="dl-steps">
                        {list.map((node, i) => {
                          const key = `${selected}-${i}`;
                          const isNext = started[selected] && i === next;
                          return (
                            <li
                              key={key}
                              className={`dl-step${done[key] ? " is-done" : ""}${isNext ? " is-next" : ""}`}
                            >
                              <button
                                type="button"
                                className="dl-check"
                                role="checkbox"
                                aria-checked={!!done[key]}
                                aria-label={`Step ${i + 1}: mark ${done[key] ? "not done" : "done"}`}
                                onClick={() => setDone((d) => ({ ...d, [key]: !d[key] }))}
                              >
                                <span aria-hidden="true">{done[key] ? "✓" : i + 1}</span>
                              </button>
                              <div className="dl-step-body">{node}</div>
                            </li>
                          );
                        })}
                      </ol>
                    </>
                  );
                })()}
              </div>
            </div>
          </section>

          <section className="dl-know" aria-label="Good to know">
            <p>
              <strong>It updates itself.</strong> aanya checks for new versions and
              offers a restart when one is ready.
            </p>
            <p>
              <strong>Your chats come with you.</strong> Sign in on any computer and
              your chats, memory and apps are there.
            </p>
            <p>
              <strong>Voice is on Mac first.</strong> Saying &ldquo;aanya&rdquo; out
              loud and the notch work on Mac for now. On Windows you type.
            </p>
          </section>

          {featured ? (
            <section className="dl-notes" aria-labelledby="whats-new">
              <div className="dl-notes-head">
                <h2 id="whats-new">What&apos;s new</h2>
                <p className="dl-notes-meta">
                  <span className="dl-notes-version">Version {featured[0]}</span>
                  <KindPill kind={featured[1].kind} />
                  <time dateTime={featured[1].date}>{formatDate(featured[1].date, true)}</time>
                </p>
              </div>
              <ul className="dl-notes-list">
                {featured[1].notes.map((line) => (
                  <li key={line}>
                    <span className="dl-notes-dot" aria-hidden="true" />
                    <span>{line.charAt(0).toUpperCase() + line.slice(1)}</span>
                  </li>
                ))}
              </ul>
            </section>
          ) : null}

          <p className="dl-account">
            {session.status === "signed_in" ? (
              <>
                Signed in as{" "}
                {(session.user.display_name || "").trim() || session.user.email}
                {" · "}
                <a href="/account">Your account</a>
              </>
            ) : session.status === "signed_out" && PRELAUNCH ? (
              <>
                Not invited yet? <a href="/waitlist">Join the waitlist</a>
              </>
            ) : session.status === "signed_out" ? (
              <>
                Already have an account? <a href="/login">Log in</a>
                {" · "}
                New here? <a href="/signup">Sign up</a>
              </>
            ) : (
              <span className="auth-switch-slot" aria-hidden="true" />
            )}
          </p>
        </div>
      </main>

      <footer className="site-footer">
        <div className="wrap footer-row">
          <div className="footer-brand">
            <span className="brand-name">aanya</span>
            <p>Your personal assistant. She has her own account, and her own voice.</p>
          </div>
          <ul className="footer-links">
            <li>
              <a href="/">Home</a>
            </li>
            <li>
              <a href="/privacy-policy/">Privacy</a>
            </li>
            <li>
              <a href="https://x.com/sheisaanya" rel="me noopener" target="_blank">
                @sheisaanya on X
              </a>
            </li>
          </ul>
        </div>
      </footer>
    </>
  );
}
