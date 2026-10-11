"use client";

import { PRELAUNCH } from "@/lib/launch";
import ToWaitlist from "@/components/ToWaitlist";

import { FormEvent, useEffect, useState } from "react";
import { useRouter } from "next/navigation";
import SiteHeader from "@/components/SiteHeader";
import { rememberDesktopState } from "@/components/DesktopHandoff";
import {
  MIN_PASSWORD_LENGTH,
  looksLikeEmail,
  signup,
  storeSession,
  useSession,
} from "@/lib/auth";

type FieldErrors = {
  email?: string;
  password?: string;
  confirm?: string;
};

type DoneState = { kind: "pending"; message: string };

export default function SignupPageGate() {
  return PRELAUNCH ? <ToWaitlist /> : <SignupPage />;
}

function SignupPage() {
  const session = useSession();
  const router = useRouter();
  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const [confirm, setConfirm] = useState("");
  const [displayName, setDisplayName] = useState("");
  const [fieldErrors, setFieldErrors] = useState<FieldErrors>({});
  const [formError, setFormError] = useState<string | null>(null);
  const [pending, setPending] = useState(false);
  const [done, setDone] = useState<DoneState | null>(null);

  useEffect(() => {
    rememberDesktopState();
  }, []);

  useEffect(() => {
    if (session.status === "signed_in" && !done) {
      router.replace("/account");
    }
  }, [session.status, router, done]);

  const validate = (): boolean => {
    const next: FieldErrors = {};
    if (!looksLikeEmail(email)) {
      next.email = "Enter a valid email address.";
    }
    if (password.length < MIN_PASSWORD_LENGTH) {
      next.password = `Password must be at least ${MIN_PASSWORD_LENGTH} characters.`;
    }
    if (password !== confirm) {
      next.confirm = "Passwords do not match.";
    }
    setFieldErrors(next);
    return Object.keys(next).length === 0;
  };

  const onSubmit = async (e: FormEvent) => {
    e.preventDefault();
    setFormError(null);
    if (!validate()) return;

    setPending(true);
    try {
      const result = await signup({
        email,
        password,
        display_name: displayName,
      });
      if (result.ok) {
        if (result.data.token) {
          storeSession({
            user: result.data.user,
            token: result.data.token,
            expires_at: result.data.expires_at,
          });
          router.replace("/account");
        } else {
          setDone({
            kind: "pending",
            message: result.data.message,
          });
        }
        return;
      }
      setFormError(result.message);
    } finally {
      setPending(false);
    }
  };

  const showForm =
    session.status === "signed_out" && done === null;

  return (
    <>
      <a className="skip" href="#main">
        Skip to content
      </a>
      <SiteHeader />

      <main id="main" className="auth-page">
        <div className="wrap auth-wrap">
          {done?.kind === "pending" ? (
            <div className="auth-card">
              <p className="eyebrow">Invitation received</p>
              <h1>Thank you — your invitation is in.</h1>
              <p className="auth-lede">
                We&apos;ve got your details. aanya is invite-only right now, so
                we&apos;ll be in touch as soon as your account is approved.
                Nothing else to do for now.
              </p>
              <p className="form-notice">{done.message}</p>
            </div>
          ) : null}

          {(session.status === "unknown" ||
            (session.status === "signed_in" && !done)) && (
            <div className="auth-card auth-card-quiet">
              <p className="eyebrow">Sign up</p>
              <h1>
                {session.status === "signed_in"
                  ? "You are already signed in."
                  : "Checking your session…"}
              </h1>
              <p className="auth-lede">
                {session.status === "signed_in"
                  ? "Taking you to your account."
                  : "One moment."}
              </p>
            </div>
          )}

          {showForm ? (
            <div className="auth-card">
              <p className="eyebrow">Sign up</p>
              <h1>Create your aanya account.</h1>
              <p className="auth-lede">
                One account for the website and the desktop app.
              </p>

              <form className="auth-form" onSubmit={onSubmit} noValidate>
                <label className="field">
                  <span className="field-label">Email</span>
                  <input
                    className="field-input"
                    type="email"
                    autoComplete="email"
                    value={email}
                    onChange={(e) => setEmail(e.target.value)}
                    disabled={pending}
                    required
                  />
                  {fieldErrors.email ? (
                    <span className="field-error">{fieldErrors.email}</span>
                  ) : null}
                </label>

                <label className="field">
                  <span className="field-label">
                    Display name{" "}
                    <span className="field-optional">(optional)</span>
                  </span>
                  <input
                    className="field-input"
                    type="text"
                    autoComplete="nickname"
                    value={displayName}
                    onChange={(e) => setDisplayName(e.target.value)}
                    disabled={pending}
                  />
                </label>

                <label className="field">
                  <span className="field-label">Password</span>
                  <input
                    className="field-input"
                    type="password"
                    autoComplete="new-password"
                    value={password}
                    onChange={(e) => setPassword(e.target.value)}
                    disabled={pending}
                    required
                    minLength={MIN_PASSWORD_LENGTH}
                  />
                  {fieldErrors.password ? (
                    <span className="field-error">{fieldErrors.password}</span>
                  ) : null}
                </label>

                <label className="field">
                  <span className="field-label">Confirm password</span>
                  <input
                    className="field-input"
                    type="password"
                    autoComplete="new-password"
                    value={confirm}
                    onChange={(e) => setConfirm(e.target.value)}
                    disabled={pending}
                    required
                  />
                  {fieldErrors.confirm ? (
                    <span className="field-error">{fieldErrors.confirm}</span>
                  ) : null}
                </label>

                {formError ? (
                  <p className="form-notice form-notice-error" role="alert">
                    {formError}
                    {formError.includes("already has an account") ? (
                      <>
                        {" "}
                        <a href="/login">Log in instead</a>.
                      </>
                    ) : null}
                  </p>
                ) : null}

                <button
                  className="btn btn-primary auth-submit"
                  type="submit"
                  disabled={pending}
                >
                  {pending ? "Creating account…" : "Create account"}
                </button>
              </form>

              <p className="auth-switch">
                Already have an account? <a href="/login">Log in</a>
              </p>
            </div>
          ) : null}
        </div>
      </main>
    </>
  );
}
