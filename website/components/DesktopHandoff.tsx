"use client";

import { PRELAUNCH } from "@/lib/launch";

import { useEffect, useState } from "react";

const STATE_KEY = "aanya_desktop_state";

/** Remember the one-time state the desktop app put on the URL that opened this
 *  site, so the hand-back link can carry it: the app then signs in without
 *  asking "Sign in to aanya as …?". Safe to call on any page. */
export function rememberDesktopState(): void {
  try {
    const s = new URLSearchParams(window.location.search).get("desktop_state");
    if (s && /^[A-Za-z0-9_-]{8,128}$/.test(s)) window.sessionStorage.setItem(STATE_KEY, s);
  } catch {
    /* storage unavailable: the app falls back to asking */
  }
}

function desktopState(): string | null {
  try {
    return window.sessionStorage.getItem(STATE_KEY);
  } catch {
    return null;
  }
}

type Props = {
  token: string;
};

/**
 * After signup/login: open the desktop app via aanya://auth?token=…,
 * with a copy-token fallback when the protocol handler is not installed.
 */
export default function DesktopHandoff({ token }: Props) {
  const [copied, setCopied] = useState(false);
  const [state, setState] = useState<string | null>(null);

  useEffect(() => {
    rememberDesktopState();
    setState(desktopState());
  }, []);

  const deepLink = `aanya://auth?token=${encodeURIComponent(token)}`
    + (state ? `&state=${encodeURIComponent(state)}` : "");

  const openDesktop = () => {
    window.location.href = deepLink;
  };

  const copyToken = async () => {
    try {
      if (navigator.clipboard?.writeText) {
        await navigator.clipboard.writeText(token);
      } else {
        const ta = document.createElement("textarea");
        ta.value = token;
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

  return (
    <div className="handoff">
      <p className="handoff-line">
        Open the aanya desktop app to finish signing in.
      </p>
      <div className="handoff-actions">
        <button className="btn btn-primary" type="button" onClick={openDesktop}>
          Open desktop app
        </button>
        <button className="btn btn-ghost" type="button" onClick={copyToken}>
          {copied ? "Copied" : "Copy token"}
        </button>
        {PRELAUNCH ? null : (
          <a className="btn btn-ghost" href="/download">
            Download the app
          </a>
        )}
      </div>
    </div>
  );
}
