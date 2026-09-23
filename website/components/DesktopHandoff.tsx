"use client";

import { useState } from "react";

type Props = {
  token: string;
};

/**
 * After signup/login: open the desktop app via aanya://auth?token=…,
 * with a copy-token fallback when the protocol handler is not installed.
 */
export default function DesktopHandoff({ token }: Props) {
  const [copied, setCopied] = useState(false);

  const deepLink = `aanya://auth?token=${encodeURIComponent(token)}`;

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
        <a className="btn btn-ghost" href="/download">
          Download the app
        </a>
      </div>
    </div>
  );
}
