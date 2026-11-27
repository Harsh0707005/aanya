"use client";

import { FormEvent, useEffect, useRef, useState } from "react";
import SiteHeader from "@/components/SiteHeader";
import { MIN_PASSWORD_LENGTH, checkPasswordLink, setPasswordWithLink } from "@/lib/auth";

type Stage =
  | { name: "checking" }
  | { name: "invalid" }
  | { name: "unreachable"; message: string }
  | { name: "ready"; emailHint: string; welcome: boolean }
  | { name: "done"; welcome: boolean };

/** The token lives in the URL fragment (#t=...), which a browser never sends to
 * a server, so it is not in access logs or Referer headers. Read it once, then
 * take it out of the address bar and the history. */
function takeTokenFromUrl(): string {
  const raw = window.location.hash.replace(/^#/, "");
  const token = new URLSearchParams(raw).get("t") || "";
  if (raw) {
    try {
      window.history.replaceState(null, "", window.location.pathname);
    } catch {
      /* the page works without it */
    }
  }
  return token.trim();
}

export default function ResetPasswordPage() {
  const token = useRef<string>("");
  // The address-bar fragment can only be read once (we remove it), and React may
  // run an effect twice in development, so remember that it has been read.
  const tokenRead = useRef(false);
  const [stage, setStage] = useState<Stage>({ name: "checking" });
  const [password, setPassword] = useState("");
  const [confirm, setConfirm] = useState("");
  const [show, setShow] = useState(false);
  const [fieldError, setFieldError] = useState<string | null>(null);
  const [formError, setFormError] = useState<string | null>(null);
  const [pending, setPending] = useState(false);

  useEffect(() => {
    if (!tokenRead.current) {
      tokenRead.current = true;
      token.current = takeTokenFromUrl();
    }
    if (!token.current) {
      setStage({ name: "invalid" });
      return;
    }
    let live = true;
    (async () => {
      const info = await checkPasswordLink(token.current);
      if (!live) return;
      if (!info.ok) setStage({ name: "unreachable", message: info.message });
      else if (!info.valid) setStage({ name: "invalid" });
      else
        setStage({
          name: "ready",
          emailHint: info.emailHint || "your account",
          welcome: info.purpose === "welcome",
        });
    })();
    return () => {
      live = false;
    };
  }, []);

  const onSubmit = async (e: FormEvent) => {
    e.preventDefault();
    if (stage.name !== "ready") return;
    setFormError(null);
    if (password.length < MIN_PASSWORD_LENGTH) {
      setFieldError(`Use at least ${MIN_PASSWORD_LENGTH} characters.`);
      return;
    }
    if (password !== confirm) {
      setFieldError("The two passwords don't match.");
      return;
    }
    setFieldError(null);
    setPending(true);
    try {
      const result = await setPasswordWithLink(token.current, password);
      if (result.ok) {
        token.current = "";
        setPassword("");
        setConfirm("");
        setStage({ name: "done", welcome: stage.welcome });
      } else if (result.code === "invalid_link") {
        setStage({ name: "invalid" });
      } else {
        setFormError(result.message);
      }
    } finally {
      setPending(false);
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
          {stage.name === "checking" ? (
            <div className="auth-card auth-card-quiet">
              <h1>Checking your link…</h1>
              <p className="auth-lede">One moment.</p>
            </div>
          ) : null}

          {stage.name === "invalid" ? (
            <div className="auth-card">
              <h1>This link doesn&apos;t work.</h1>
              <p className="auth-lede">
                It has expired or has already been used. Links work once, so ask for a
                new one and we&apos;ll email it to you.
              </p>
              <div className="download-actions">
                <a className="btn btn-primary" href="/forgot-password">
                  Get a new link
                </a>
              </div>
            </div>
          ) : null}

          {stage.name === "unreachable" ? (
            <div className="auth-card">
              <h1>Can&apos;t check your link.</h1>
              <p className="auth-lede" role="alert">
                {stage.message}
              </p>
              <div className="download-actions">
                <button className="btn btn-primary" type="button" onClick={() => window.location.reload()}>
                  Try again
                </button>
              </div>
            </div>
          ) : null}

          {stage.name === "ready" ? (
            <div className="auth-card">
              <h1>{stage.welcome ? "Choose your password." : "Choose a new password."}</h1>
              <p className="auth-lede">
                For {stage.emailHint}. Use at least {MIN_PASSWORD_LENGTH} characters.
              </p>

              <form className="auth-form" onSubmit={onSubmit} noValidate>
                <label className="field">
                  <span className="field-label">New password</span>
                  <input
                    className="field-input"
                    type={show ? "text" : "password"}
                    autoComplete="new-password"
                    value={password}
                    onChange={(e) => setPassword(e.target.value)}
                    disabled={pending}
                    required
                  />
                </label>

                <label className="field">
                  <span className="field-label">Type it again</span>
                  <input
                    className="field-input"
                    type={show ? "text" : "password"}
                    autoComplete="new-password"
                    value={confirm}
                    onChange={(e) => setConfirm(e.target.value)}
                    disabled={pending}
                    required
                  />
                  {fieldError ? <span className="field-error">{fieldError}</span> : null}
                </label>

                <label className="field-check">
                  <input type="checkbox" checked={show} onChange={(e) => setShow(e.target.checked)} />
                  <span>Show the password</span>
                </label>

                {formError ? (
                  <p className="form-notice form-notice-error" role="alert">
                    {formError}
                  </p>
                ) : null}

                <button className="btn btn-primary auth-submit" type="submit" disabled={pending}>
                  {pending ? "Saving…" : stage.welcome ? "Set my password" : "Save the password"}
                </button>
              </form>
            </div>
          ) : null}

          {stage.name === "done" ? (
            <div className="auth-card">
              <h1>Your password is set.</h1>
              <p className="auth-lede" role="status">
                Sign in to the aanya app with your email and this password.
                {stage.welcome ? " If you haven't installed the app yet, the download page has the steps." : ""}
              </p>
              <div className="download-actions">
                {stage.welcome ? (
                  <a className="btn btn-primary" href="/download">
                    Download aanya
                  </a>
                ) : (
                  <a className="btn btn-primary" href="/login">
                    Log in
                  </a>
                )}
              </div>
              {stage.welcome ? (
                <p className="auth-switch">
                  <a href="/login">Log in on the website</a>
                </p>
              ) : null}
            </div>
          ) : null}
        </div>
      </main>
    </>
  );
}
