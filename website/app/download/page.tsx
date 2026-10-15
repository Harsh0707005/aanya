"use client";

import { PRELAUNCH } from "@/lib/launch";

import { useEffect, useState } from "react";
import SiteHeader from "@/components/SiteHeader";
import { useSession } from "@/lib/auth";
import releaseNotes from "@/data/release-notes.json";

const MANIFEST_URL =
  "https://aanya-releases-014490262341.s3.ap-south-1.amazonaws.com/desktop/latest.json";
const FETCH_TIMEOUT_MS = 8000;

type Manifest = {
  version: string;
  dmg_url: string;
  sha256: string;
  size_bytes: number;
  released_at: string;
  min_macos: string;
};

type ReleaseKind = "feature" | "improvement" | "fix" | "maintenance";

type ReleaseEntry = {
  date: string;
  kind: ReleaseKind;
  notes: string[];
};

type LoadState =
  | { status: "loading" }
  | { status: "ready"; data: Manifest }
  | { status: "unavailable" };

const VERSION_ENTRIES = Object.entries(
  releaseNotes.versions as Record<string, ReleaseEntry>,
);
const LATEST_FROM_NOTES = VERSION_ENTRIES[0]?.[0] ?? null;

function isManifest(value: unknown): value is Manifest {
  if (!value || typeof value !== "object") return false;
  const m = value as Record<string, unknown>;
  return (
    typeof m.version === "string" &&
    m.version.length > 0 &&
    typeof m.dmg_url === "string" &&
    m.dmg_url.startsWith("https://") &&
    typeof m.sha256 === "string" &&
    m.sha256.length > 0 &&
    typeof m.size_bytes === "number" &&
    Number.isFinite(m.size_bytes) &&
    m.size_bytes > 0 &&
    typeof m.released_at === "string" &&
    typeof m.min_macos === "string"
  );
}

function formatBytes(n: number): string {
  if (n < 1024) return `${n} B`;
  const kb = n / 1024;
  if (kb < 1024) return `${kb < 10 ? kb.toFixed(1) : Math.round(kb)} KB`;
  const mb = kb / 1024;
  if (mb < 1024) return `${mb < 10 ? mb.toFixed(1) : mb.toFixed(1)} MB`;
  const gb = mb / 1024;
  return `${gb.toFixed(2)} GB`;
}

const DATE_LOCALE = "en-US";

function formatReleaseDate(iso: string): string {
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return iso;
  return d.toLocaleDateString(DATE_LOCALE, {
    year: "numeric",
    month: "long",
    day: "numeric",
  });
}

function formatNoteDate(ymd: string): string {
  const d = new Date(`${ymd}T00:00:00Z`);
  if (Number.isNaN(d.getTime())) return ymd;
  return d.toLocaleDateString(DATE_LOCALE, {
    year: "numeric",
    month: "long",
    day: "numeric",
    timeZone: "UTC",
  });
}

function resolveFeaturedVersion(manifestVersion: string | null): {
  version: string;
  entry: ReleaseEntry;
} | null {
  if (!VERSION_ENTRIES.length) return null;
  if (manifestVersion && releaseNotes.versions[manifestVersion as keyof typeof releaseNotes.versions]) {
    return {
      version: manifestVersion,
      entry: releaseNotes.versions[
        manifestVersion as keyof typeof releaseNotes.versions
      ] as ReleaseEntry,
    };
  }
  if (!LATEST_FROM_NOTES) return null;
  return {
    version: LATEST_FROM_NOTES,
    entry: VERSION_ENTRIES[0][1],
  };
}

function KindPill({ kind }: { kind: ReleaseKind }) {
  return <span className={`download-kind download-kind-${kind}`}>{kind}</span>;
}

// Public by direct link even before launch (people we invite are sent here);
// the header leaves it out while PRELAUNCH is on.
export default function DownloadPageGate() {
  return <DownloadPage />;
}

function DownloadPage() {
  const session = useSession();
  const [state, setState] = useState<LoadState>({ status: "loading" });
  const [copied, setCopied] = useState(false);

  useEffect(() => {
    const controller = new AbortController();
    const timer = window.setTimeout(() => controller.abort(), FETCH_TIMEOUT_MS);

    (async () => {
      try {
        const res = await fetch(MANIFEST_URL, {
          signal: controller.signal,
          cache: "no-store",
        });
        if (!res.ok) {
          setState({ status: "unavailable" });
          return;
        }
        const json: unknown = await res.json();
        if (!isManifest(json)) {
          setState({ status: "unavailable" });
          return;
        }
        setState({ status: "ready", data: json });
      } catch {
        setState({ status: "unavailable" });
      } finally {
        window.clearTimeout(timer);
      }
    })();

    return () => {
      controller.abort();
      window.clearTimeout(timer);
    };
  }, []);

  const copySha = async (sha: string) => {
    try {
      if (navigator.clipboard?.writeText) {
        await navigator.clipboard.writeText(sha);
      } else {
        const ta = document.createElement("textarea");
        ta.value = sha;
        ta.setAttribute("readonly", "");
        ta.style.position = "absolute";
        ta.style.left = "-9999px";
        document.body.appendChild(ta);
        ta.select();
        document.execCommand("copy");
        document.body.removeChild(ta);
      }
      setCopied(true);
      window.setTimeout(() => setCopied(false), 2000);
    } catch {
      setCopied(false);
    }
  };

  const manifestVersion = state.status === "ready" ? state.data.version : null;
  const featured = resolveFeaturedVersion(manifestVersion);
  const pastVersions = VERSION_ENTRIES.filter(([v]) =>
    featured ? v !== featured.version : true,
  );

  return (
    <>
      <a className="skip" href="#main">
        Skip to content
      </a>
      <SiteHeader />

      <main id="main" className="auth-page">
        <div className="wrap auth-wrap">
          <div className="auth-card download-card">
            <p className="eyebrow">Desktop</p>
            <h1>Download aanya for Mac.</h1>

            {state.status === "loading" ? (
              <p className="auth-lede">Checking for the latest build…</p>
            ) : null}

            {state.status === "ready" ? (
              <>
                <p className="auth-lede">
                  Version {state.data.version}
                  {" · "}
                  {formatBytes(state.data.size_bytes)}
                  {" · "}
                  Released {formatReleaseDate(state.data.released_at)}
                </p>
                <div className="download-actions">
                  <a
                    className="btn btn-primary"
                    href={state.data.dmg_url}
                    rel="noopener"
                  >
                    Download for macOS
                  </a>
                </div>
                <p className="download-note">
                  Apple silicon. Requires macOS {state.data.min_macos} or later.
                </p>
                <p className="download-note">
                  macOS will ask you to confirm the first time you open it. That
                  is expected, since aanya is not notarized with Apple yet.
                </p>
                <details className="download-firstrun">
                  <summary>First time opening on macOS</summary>
                  <p className="download-firstrun-intro">
                    macOS warns simply because the app is not notarized with
                    Apple yet. That is normal and only happens once.
                  </p>
                  <ol className="download-firstrun-steps">
                    <li>
                      Open aanya from your Applications folder once, then
                      dismiss the warning.
                    </li>
                    <li>
                      Open System Settings, go to Privacy &amp; Security and
                      scroll down. You will see a line about aanya being
                      blocked. Choose Open Anyway and confirm.
                    </li>
                    <li>
                      If macOS says the app is damaged, right click aanya in
                      Applications and choose Open. You can also run this in
                      Terminal:{" "}
                      <code>
                        xattr -dr com.apple.quarantine /Applications/aanya.app
                      </code>
                    </li>
                  </ol>
                </details>
                <details className="download-verify">
                  <summary>SHA-256</summary>
                  <p className="download-sha-lede">
                    The download&apos;s checksum, if you want to check it.
                  </p>
                  <div className="download-sha-row">
                    <code className="download-sha">{state.data.sha256}</code>
                    <button
                      className="btn btn-ghost"
                      type="button"
                      onClick={() => copySha(state.data.sha256)}
                    >
                      {copied ? "Copied" : "Copy"}
                    </button>
                  </div>
                </details>
              </>
            ) : null}

            {state.status === "unavailable" ? (
              <>
                <p className="auth-lede">
                  The Mac build is not available yet. It is coming soon.
                </p>
                <p className="download-soon-note">
                  Follow{" "}
                  <a
                    href="https://x.com/sheisaanya"
                    rel="me noopener"
                    target="_blank"
                  >
                    @sheisaanya
                  </a>{" "}
                  on X for when it ships.
                </p>
              </>
            ) : null}

            {featured ? (
              <section className="download-whats-new" aria-labelledby="whats-new-heading">
                <h2 id="whats-new-heading">What&apos;s new in this version</h2>
                <p className="download-whats-new-meta">
                  <span className="download-whats-new-version">
                    {featured.version}
                  </span>
                  <KindPill kind={featured.entry.kind} />
                  <span className="download-whats-new-date">
                    {formatNoteDate(featured.entry.date)}
                  </span>
                </p>
                <ul className="download-notes-list">
                  {featured.entry.notes.map((line) => (
                    <li key={line}>{line}</li>
                  ))}
                </ul>
              </section>
            ) : null}

            <p className="auth-switch">
              {session.status === "signed_in" ? (
                <>
                  Signed in as{" "}
                  {(session.user.display_name || "").trim() ||
                    session.user.email}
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

          {pastVersions.length > 0 ? (
            <section
              className="download-changelog"
              aria-labelledby="changelog-heading"
            >
              <h2 id="changelog-heading">Earlier releases</h2>
              <ol className="download-changelog-list">
                {pastVersions.map(([version, entry]) => (
                  <li key={version} className="download-changelog-item">
                    <div className="download-changelog-head">
                      <span className="download-changelog-version">
                        {version}
                      </span>
                      <KindPill kind={entry.kind} />
                      <time
                        className="download-changelog-date"
                        dateTime={entry.date}
                      >
                        {formatNoteDate(entry.date)}
                      </time>
                    </div>
                    <ul className="download-notes-list">
                      {entry.notes.map((line) => (
                        <li key={line}>{line}</li>
                      ))}
                    </ul>
                  </li>
                ))}
              </ol>
            </section>
          ) : null}
        </div>
      </main>
    </>
  );
}
