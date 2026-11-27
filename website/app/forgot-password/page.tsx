"use client";

import { FormEvent, useState } from "react";
import SiteHeader from "@/components/SiteHeader";
import { looksLikeEmail, requestPasswordReset } from "@/lib/auth";

export default function ForgotPasswordPage() {
  const [email, setEmail] = useState("");
  const [fieldError, setFieldError] = useState<string | null>(null);
  const [formError, setFormError] = useState<string | null>(null);
  const [sent, setSent] = useState<string | null>(null);
  const [pending, setPending] = useState(false);

  const onSubmit = async (e: FormEvent) => {
    e.preventDefault();
    setFormError(null);
    if (!looksLikeEmail(email)) {
      setFieldError("Enter a valid email address.");
      return;
    }
    setFieldError(null);
    setPending(true);
    try {
      const result = await requestPasswordReset(email);
      if (result.ok) setSent(result.message);
      else setFormError(result.message);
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
          <div className="auth-card">
            {sent ? (
              <>
                <h1>Check your email.</h1>
                <p className="auth-lede" role="status">
                  {sent}
                </p>
                <p className="auth-lede">
                  The link works once and expires in an hour. If nothing arrives, check
                  your spam folder, then try again.
                </p>
                <p className="auth-switch">
                  <a href="/login">Back to log in</a>
                </p>
              </>
            ) : (
              <>
                <h1>Forgot your password?</h1>
                <p className="auth-lede">
                  Enter the email you use for aanya and we&apos;ll send you a link to
                  choose a new one.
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
                    {fieldError ? <span className="field-error">{fieldError}</span> : null}
                  </label>

                  {formError ? (
                    <p className="form-notice form-notice-error" role="alert">
                      {formError}
                    </p>
                  ) : null}

                  <button className="btn btn-primary auth-submit" type="submit" disabled={pending}>
                    {pending ? "Sending…" : "Send the link"}
                  </button>
                </form>

                <p className="auth-switch">
                  <a href="/login">Back to log in</a>
                </p>
              </>
            )}
          </div>
        </div>
      </main>
    </>
  );
}
