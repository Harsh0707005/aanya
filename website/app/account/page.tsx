"use client";

import { PRELAUNCH } from "@/lib/launch";

import { useState } from "react";
import SiteHeader from "@/components/SiteHeader";
import DesktopHandoff from "@/components/DesktopHandoff";
import { logout, useSession } from "@/lib/auth";

export default function AccountPage() {
  const session = useSession();
  const [signingOut, setSigningOut] = useState(false);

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
    <>
      <a className="skip" href="#main">
        Skip to content
      </a>
      <SiteHeader />

      <main id="main" className="auth-page">
        <div className="wrap auth-wrap">
          {session.status === "unknown" ? (
            <div className="auth-card auth-card-quiet">
              <p className="eyebrow">Account</p>
              <h1>Checking your session…</h1>
              <p className="auth-lede">One moment.</p>
            </div>
          ) : null}

          {session.status === "signed_out" ? (
            <div className="auth-card">
              <p className="eyebrow">Account</p>
              <h1>You are not signed in.</h1>
              <p className="auth-lede">
                Log in or create an account to manage your aanya session and
                open the desktop app.
              </p>
              <div className="handoff-actions account-cta">
                <a className="btn btn-primary" href="/login">
                  Log in
                </a>
                {PRELAUNCH ? null : (
                  <a className="btn btn-ghost" href="/signup">
                    Sign up
                  </a>
                )}
              </div>
            </div>
          ) : null}

          {session.status === "signed_in" ? (
            <div className="auth-card">
              <p className="eyebrow">Account</p>
              <h1>
                {(session.user.display_name || "").trim() || "Your account"}
              </h1>
              <p className="auth-lede">
                Signed in as {session.user.email}
                {session.user.status ? (
                  <>
                    {" "}
                    ·{" "}
                    <span className="account-status">
                      {session.user.status}
                    </span>
                  </>
                ) : null}
              </p>

              <dl className="account-meta">
                <div>
                  <dt>Email</dt>
                  <dd>{session.user.email}</dd>
                </div>
                {(session.user.display_name || "").trim() ? (
                  <div>
                    <dt>Display name</dt>
                    <dd>{session.user.display_name}</dd>
                  </div>
                ) : null}
                <div>
                  <dt>Status</dt>
                  <dd className="account-status">{session.user.status}</dd>
                </div>
              </dl>

              <DesktopHandoff token={session.token} />

              <div className="account-actions">
                {session.user.is_admin ? (
                  <a className="btn btn-ghost" href="/admin">
                    Admin panel
                  </a>
                ) : null}
                {PRELAUNCH ? null : (
                  <a className="btn btn-ghost" href="/download">
                    Download
                  </a>
                )}
                <button
                  className="btn btn-ghost account-signout"
                  type="button"
                  onClick={onSignOut}
                  disabled={signingOut}
                >
                  {signingOut ? "Signing out…" : "Sign out"}
                </button>
              </div>
              <p className="account-signout-note">
                Signing out ends this session on aanya&apos;s servers and in
                this browser.
              </p>
            </div>
          ) : null}
        </div>
      </main>
    </>
  );
}
