"use client";

import { FormEvent, useEffect, useRef, useState } from "react";
import Notch from "@/components/home/Notch";
import { looksLikeEmail } from "@/lib/auth";
import { OS_OPTIONS, joinWaitlist, type OsId } from "@/lib/waitlist";

/* Little line drawings, not company logos. */
function OsGlyph({ id }: { id: OsId }) {
  if (id === "mac")
    return (
      <svg viewBox="0 0 40 40" aria-hidden="true">
        <rect x="7" y="9" width="26" height="17" rx="2.5" />
        <path d="M4 30h32l-2 2.5H6Z" />
        <path d="M17 9.5c0 1.6 1.3 2.8 3 2.8s3-1.2 3-2.8" />
      </svg>
    );
  if (id === "windows")
    return (
      <svg viewBox="0 0 40 40" aria-hidden="true">
        <path d="M7 10.5 18.5 9v10H7ZM21.5 8.6 33 7v12H21.5ZM7 21h11.5v10L7 29.5ZM21.5 21H33v12l-11.5-1.6Z" />
      </svg>
    );
  return (
    <svg viewBox="0 0 40 40" aria-hidden="true">
      <path d="M20 6c-4 0-6 3.4-6 7.5 0 2.4-.6 4-2 6-2 2.8-3.4 6-3.4 9 0 2 1.7 3.5 4 3.5h14.8c2.3 0 4-1.5 4-3.5 0-3-1.4-6.2-3.4-9-1.4-2-2-3.6-2-6C26 9.4 24 6 20 6Z" />
      <circle cx="17.4" cy="13" r=".9" />
      <circle cx="22.6" cy="13" r=".9" />
      <path d="m18.4 16 1.6 1.4 1.6-1.4" />
    </svg>
  );
}

type Errors = { name?: string; email?: string; os?: string };

export default function WaitlistForm() {
  const [name, setName] = useState("");
  const [email, setEmail] = useState("");
  const [os, setOs] = useState<OsId[]>([]);
  const [hp, setHp] = useState("");
  const [errors, setErrors] = useState<Errors>({});
  const [formError, setFormError] = useState<string | null>(null);
  const [pending, setPending] = useState(false);
  const [done, setDone] = useState<{ name: string; already: boolean; email: string; founding: boolean } | null>(null);
  const nameRef = useRef<HTMLInputElement | null>(null);
  const doneRef = useRef<HTMLHeadingElement | null>(null);

  useEffect(() => {
    try {
      const want = new URLSearchParams(window.location.search).get("os");
      if (want === "mac" || want === "windows" || want === "linux") setOs([want]);
      else if (/Mac/i.test(navigator.platform || navigator.userAgent)) setOs(["mac"]);
      else if (/Win/i.test(navigator.platform || navigator.userAgent)) setOs(["windows"]);
      else if (/Linux/i.test(navigator.platform || navigator.userAgent)) setOs(["linux"]);
    } catch {
      /* no window */
    }
  }, []);

  useEffect(() => {
    if (done) doneRef.current?.focus();
  }, [done]);

  const toggle = (id: OsId) => {
    setOs((cur) => (cur.includes(id) ? cur.filter((x) => x !== id) : [...cur, id]));
    setErrors((e) => ({ ...e, os: undefined }));
  };

  const validate = (): boolean => {
    const next: Errors = {};
    if (!name.trim()) next.name = "Tell us what to call you.";
    if (!looksLikeEmail(email)) next.email = "That doesn't look like an email address.";
    if (!os.length) next.os = "Pick at least one.";
    setErrors(next);
    if (next.name) nameRef.current?.focus();
    return Object.keys(next).length === 0;
  };

  const onSubmit = async (e: FormEvent) => {
    e.preventDefault();
    setFormError(null);
    if (!validate() || pending) return;
    setPending(true);
    const res = await joinWaitlist({ name: name.trim(), email: email.trim(), os, website: hp });
    setPending(false);
    if (res.ok) {
      setDone({ name: res.name.split(" ")[0] || res.name, already: res.already, email: email.trim(), founding: res.founding });
      return;
    }
    if (res.field) setErrors({ [res.field]: res.message });
    else setFormError(res.message);
  };

  if (done) {
    return (
      <div className="wl-card wl-done" aria-live="polite">
        <div className="wl-done-screen">
          <Notch state="speaking" text={done.already ? "Still on the list." : "You're on the list."} />
          <svg className="wl-check" viewBox="0 0 52 52" aria-hidden="true">
            <circle cx="26" cy="26" r="23" />
            <path d="m16 27 7 7 14-15" />
          </svg>
        </div>
        <h1 ref={doneRef} tabIndex={-1}>Thank you, {done.name}.</h1>
        <p className="wl-lede">
          {done.already
            ? "You were already on the list, so we just updated your details."
            : "We'll reach out as soon as we release."}
        </p>
        {done.founding ? (
          <p className="wl-founding">
            <b>You&apos;re a founding member.</b> When aanya is released you get your first month free and 30% off for life.
          </p>
        ) : null}
        {!done.already ? (
          <p className="wl-sent">
            We sent a note to <b>{done.email}</b>. If it's not there, check your spam folder.
          </p>
        ) : null}
        <div className="wl-done-actions">
          <a className="btn btn-primary" href="/">Back to the homepage</a>
          <a className="btn btn-ghost" href="https://x.com/sheisaanya" rel="me noopener" target="_blank">Follow her on X</a>
        </div>
      </div>
    );
  }

  return (
    <form className="wl-card" onSubmit={onSubmit} noValidate>
      <p className="eyebrow">Waitlist</p>
      <h1>Get aanya early.</h1>
      <p className="wl-lede">We're letting people in a few at a time. Leave your details and you'll hear from us first.</p>

      <div className="wl-fields">
        <label className={`wl-field${name ? " has-value" : ""}${errors.name ? " has-error" : ""}`}>
          <input
            ref={nameRef}
            value={name}
            onChange={(e) => {
              setName(e.target.value);
              setErrors((x) => ({ ...x, name: undefined }));
            }}
            autoComplete="name"
            maxLength={80}
            aria-invalid={Boolean(errors.name)}
            aria-describedby={errors.name ? "wl-name-err" : undefined}
          />
          <span className="wl-label">Your name</span>
          <span className={`wl-ok${name.trim() ? " is-on" : ""}`} aria-hidden="true" />
        </label>
        {errors.name ? <p className="wl-err" id="wl-name-err">{errors.name}</p> : null}

        <label className={`wl-field${email ? " has-value" : ""}${errors.email ? " has-error" : ""}`}>
          <input
            type="email"
            inputMode="email"
            value={email}
            onChange={(e) => {
              setEmail(e.target.value);
              setErrors((x) => ({ ...x, email: undefined }));
            }}
            autoComplete="email"
            maxLength={254}
            aria-invalid={Boolean(errors.email)}
            aria-describedby={errors.email ? "wl-email-err" : undefined}
          />
          <span className="wl-label">Email</span>
          <span className={`wl-ok${looksLikeEmail(email) ? " is-on" : ""}`} aria-hidden="true" />
        </label>
        {errors.email ? <p className="wl-err" id="wl-email-err">{errors.email}</p> : null}
      </div>

      <fieldset className="wl-os" aria-describedby={errors.os ? "wl-os-err" : "wl-os-hint"}>
        <legend>What do you use?</legend>
        <p className="wl-hint" id="wl-os-hint">Pick all that apply.</p>
        <div className="wl-os-grid">
          {OS_OPTIONS.map((o) => {
            const on = os.includes(o.id);
            return (
              <label key={o.id} className={`wl-os-card${on ? " is-on" : ""}`}>
                <input type="checkbox" className="visually-hidden" checked={on} onChange={() => toggle(o.id)} />
                <span className="wl-os-tick" aria-hidden="true">
                  <svg viewBox="0 0 16 16"><path d="m3.5 8.5 3 3 6-7" /></svg>
                </span>
                <OsGlyph id={o.id} />
                <span className="wl-os-name">{o.label}</span>
                <span className="wl-os-note">{o.note}</span>
              </label>
            );
          })}
        </div>
        {errors.os ? <p className="wl-err" id="wl-os-err">{errors.os}</p> : null}
      </fieldset>

      {/* Hidden from people; bots fill it. */}
      <div className="wl-trap" aria-hidden="true">
        <label>
          Website
          <input tabIndex={-1} autoComplete="off" value={hp} onChange={(e) => setHp(e.target.value)} />
        </label>
      </div>

      {formError ? <p className="form-notice form-notice-error" role="alert">{formError}</p> : null}

      <button type="submit" className={`wl-submit${pending ? " is-busy" : ""}`} disabled={pending}>
        <span>{pending ? "Adding you…" : "Join the waitlist"}</span>
        <span className="wl-submit-icon" aria-hidden="true">
          {pending ? <i className="wl-spin" /> : (
            <svg viewBox="0 0 24 24"><path d="M5 12h13M13 6l6 6-6 6" /></svg>
          )}
        </span>
      </button>
      <p className="wl-fine">One email when you're in. No spam, no sharing.</p>
    </form>
  );
}
