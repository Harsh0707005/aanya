"use client";

import { PRELAUNCH } from "@/lib/launch";

import { FormEvent, useEffect, useState } from "react";
import { useRouter } from "next/navigation";
import SiteHeader from "@/components/SiteHeader";
import { rememberDesktopState } from "@/components/DesktopHandoff";
import { looksLikeEmail, login, storeSession, useSession } from "@/lib/auth";

type FieldErrors = {
  email?: string;
  password?: string;
};

export default function LoginPage() {
  const session = useSession();
  const router = useRouter();
  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const [fieldErrors, setFieldErrors] = useState<FieldErrors>({});
  const [formError, setFormError] = useState<string | null>(null);
  const [hint, setHint] = useState<string | null>(null);
  const [pending, setPending] = useState(false);

  useEffect(() => {
    rememberDesktopState();
  }, []);

  useEffect(() => {
    if (session.status === "signed_in") {
      router.replace("/account");
    }
  }, [session.status, router]);

  const validate = (): boolean => {
    const next: FieldErrors = {};
    if (!looksLikeEmail(email)) {
      next.email = "Enter a valid email address.";
    }
    if (!password) {
      next.password = "Enter your password.";
    }
    setFieldErrors(next);
    return Object.keys(next).length === 0;
  };

  const onSubmit = async (e: FormEvent) => {
    e.preventDefault();
    setFormError(null);
    setHint(null);
    if (!validate()) return;

    setPending(true);
    try {
      const result = await login({ email, password });
      if (result.ok) {
        storeSession(result.data);
        router.replace("/account");
        return;
      }
      setFormError(result.message);
      if (result.kind === "unauthorized") {
        setHint(
          "For your privacy, aanya does not say whether the email or the password was wrong.",
        );
      }
      // 403 (pending/declined/inactive): show the server's sentence only —
      // the "we don't say which was wrong" hint is misleading there.
    } finally {
      setPending(false);
    }
  };

  const showForm = session.status === "signed_out";

  return (
    <>
      <a className="skip" href="#main">
        Skip to content
      </a>
      <SiteHeader />

      <main id="main" className="auth-page">
        <div className="wrap auth-wrap">
          {session.status === "unknown" || session.status === "signed_in" ? (
            <div className="auth-card auth-card-quiet">
              <p className="eyebrow">Log in</p>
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
          ) : null}

          {showForm ? (
            <div className="auth-card">
              <p className="eyebrow">Log in</p>
              <h1>Welcome back.</h1>
              <p className="auth-lede">
                Sign in with the email you used for aanya.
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
                  <span className="field-label">Password</span>
                  <input
                    className="field-input"
                    type="password"
                    autoComplete="current-password"
                    value={password}
                    onChange={(e) => setPassword(e.target.value)}
                    disabled={pending}
                    required
                  />
                  {fieldErrors.password ? (
                    <span className="field-error">{fieldErrors.password}</span>
                  ) : null}
                </label>

                {formError ? (
                  <p className="form-notice form-notice-error" role="alert">
                    {formError}
                  </p>
                ) : null}
                {hint ? <p className="form-notice form-notice-hint">{hint}</p> : null}

                <button
                  className="btn btn-primary auth-submit"
                  type="submit"
                  disabled={pending}
                >
                  {pending ? "Signing in…" : "Log in"}
                </button>
              </form>

              <p className="auth-switch">
                <a href="/forgot-password">Forgot your password?</a>
              </p>

              {PRELAUNCH ? null : (
                <p className="auth-switch">
                  New here? <a href="/signup">Create an account</a>
                </p>
              )}
            </div>
          ) : null}
        </div>
      </main>
    </>
  );
}
