"use client";

/**
 * Shared client helpers for signup / login against the live Aanya API,
 * plus a tiny session store so the header and pages stay in sync.
 */

import { useEffect, useSyncExternalStore } from "react";

export const AUTH_API = "https://api.doitaanya.com";
export const TOKEN_KEY = "aanya-token";
export const USER_KEY = "aanya-user";

export type AuthUser = {
  id: string;
  email: string;
  display_name: string;
  status: string;
  created_at?: string | null;
  is_admin?: boolean;
};

export type AuthSuccess = {
  user: AuthUser;
  token: string;
  expires_at?: string | null;
};

/** Signup may be pending (no token) or auto-active (token present). */
export type SignupSuccess = {
  user: AuthUser;
  status: string;
  requires_approval: boolean;
  message: string;
  token: string | null;
  expires_at: string | null;
};

const EMAIL_RE = /^[^@\s]+@[^@\s]+\.[^@\s]+$/;
export const MIN_PASSWORD_LENGTH = 8;

export function looksLikeEmail(value: string): boolean {
  return EMAIL_RE.test(value.trim());
}

/* --------------------------------------------------------------------------
   Session store — one place for token/user, whoami validation, logout.
   -------------------------------------------------------------------------- */

export type SessionState =
  | { status: "unknown" }
  | { status: "signed_out" }
  | { status: "signed_in"; user: AuthUser; token: string };

type Listener = () => void;

let session: SessionState = { status: "unknown" };
const listeners = new Set<Listener>();
let hydratePromise: Promise<SessionState> | null = null;
let storageBound = false;

function setDataAuth(value: "in" | "out" | "pending"): void {
  try {
    document.documentElement.setAttribute("data-auth", value);
  } catch {
    /* SSR / no document */
  }
}

function emit(): void {
  for (const listener of listeners) listener();
}

function readToken(): string | null {
  try {
    return localStorage.getItem(TOKEN_KEY);
  } catch {
    return null;
  }
}

function readStoredUser(): AuthUser | null {
  try {
    const raw = localStorage.getItem(USER_KEY);
    if (!raw) return null;
    const parsed = JSON.parse(raw) as unknown;
    if (
      parsed &&
      typeof parsed === "object" &&
      typeof (parsed as AuthUser).email === "string" &&
      typeof (parsed as AuthUser).id === "string"
    ) {
      return parsed as AuthUser;
    }
  } catch {
    /* ignore */
  }
  return null;
}

export function getSession(): SessionState {
  return session;
}

export function subscribe(listener: Listener): () => void {
  listeners.add(listener);
  bindStorageListener();
  return () => {
    listeners.delete(listener);
  };
}

function bindStorageListener(): void {
  if (storageBound || typeof window === "undefined") return;
  storageBound = true;
  window.addEventListener("storage", (event) => {
    if (event.key !== TOKEN_KEY && event.key !== USER_KEY && event.key !== null) {
      return;
    }
    // Another tab changed auth storage — re-validate from scratch.
    hydratePromise = null;
    void ensureHydrated();
  });
}

export function storeSession(data: AuthSuccess): void {
  try {
    localStorage.setItem(TOKEN_KEY, data.token);
    localStorage.setItem(USER_KEY, JSON.stringify(data.user));
  } catch {
    /* storage unavailable — still have the token in memory for handoff */
  }
  session = { status: "signed_in", user: data.user, token: data.token };
  setDataAuth("in");
  emit();
}

/** Drop local session without calling the API. */
export function clearSession(): void {
  try {
    localStorage.removeItem(TOKEN_KEY);
    localStorage.removeItem(USER_KEY);
  } catch {
    /* storage unavailable */
  }
  session = { status: "signed_out" };
  setDataAuth("out");
  emit();
}

/**
 * Revoke server-side once, then always clear local storage.
 * Never retries — the API locks an IP after repeated invalid-auth attempts.
 */
export async function logout(): Promise<void> {
  const token =
    session.status === "signed_in" ? session.token : readToken();
  if (token) {
    try {
      await fetch(`${AUTH_API}/auth/logout`, {
        method: "POST",
        headers: { Authorization: `Bearer ${token}` },
      });
    } catch {
      /* network / already-invalid — still clear locally */
    }
  }
  clearSession();
}

async function runHydrate(): Promise<SessionState> {
  const token = readToken();
  if (!token) {
    session = { status: "signed_out" };
    setDataAuth("out");
    emit();
    return session;
  }

  setDataAuth("pending");

  let res: Response;
  try {
    res = await fetch(`${AUTH_API}/auth/whoami`, {
      method: "GET",
      headers: { Authorization: `Bearer ${token}` },
      cache: "no-store",
    });
  } catch {
    // Transient network failure: keep a stored user if we have one so a
    // blip doesn't flip the header to "Log in".
    const cached = readStoredUser();
    if (cached) {
      session = { status: "signed_in", user: cached, token };
      setDataAuth("in");
      emit();
      return session;
    }
    session = { status: "signed_out" };
    setDataAuth("out");
    emit();
    return session;
  }

  if (res.status === 401) {
    clearSession();
    return session;
  }

  if (!res.ok) {
    const cached = readStoredUser();
    if (cached) {
      session = { status: "signed_in", user: cached, token };
      setDataAuth("in");
      emit();
      return session;
    }
    clearSession();
    return session;
  }

  let payload: unknown = null;
  try {
    payload = await res.json();
  } catch {
    payload = null;
  }

  const user =
    payload &&
    typeof payload === "object" &&
    "user" in payload &&
    (payload as { user: unknown }).user &&
    typeof (payload as { user: unknown }).user === "object"
      ? ((payload as { user: AuthUser }).user as AuthUser)
      : null;

  if (
    !user ||
    typeof user.id !== "string" ||
    typeof user.email !== "string"
  ) {
    clearSession();
    return session;
  }

  storeSession({ user, token });
  return session;
}

/** Validate the stored token once; subsequent callers share the same promise. */
export function ensureHydrated(): Promise<SessionState> {
  if (typeof window === "undefined") {
    return Promise.resolve(session);
  }
  if (!hydratePromise) {
    hydratePromise = runHydrate().finally(() => {
      /* keep the resolved promise so later mounts don't re-fetch immediately */
    });
  }
  return hydratePromise;
}

const serverSnapshot: SessionState = { status: "unknown" };

/** React hook — rehydrates on mount and stays in sync across components/tabs. */
export function useSession(): SessionState {
  const state = useSyncExternalStore(subscribe, getSession, () => serverSnapshot);
  useEffect(() => {
    void ensureHydrated();
  }, []);
  return state;
}

/** Map FastAPI / pydantic 422 detail into one short line. */
export function friendlyValidationDetail(detail: unknown): string {
  if (typeof detail === "string") return detail;
  if (Array.isArray(detail) && detail.length > 0) {
    const first = detail[0];
    if (first && typeof first === "object" && "msg" in first) {
      const msg = String((first as { msg: unknown }).msg || "");
      const loc = Array.isArray((first as { loc?: unknown }).loc)
        ? (first as { loc: unknown[] }).loc.filter((x) => x !== "body").join(" ")
        : "";
      if (msg.toLowerCase().includes("password")) {
        return `Password must be at least ${MIN_PASSWORD_LENGTH} characters.`;
      }
      if (msg.toLowerCase().includes("email")) {
        return "Please enter a valid email address.";
      }
      return loc ? `${loc}: ${msg}` : msg;
    }
  }
  return "Please check what you entered and try again.";
}

export type AuthErrorKind =
  | "network"
  | "conflict"
  | "validation"
  | "unauthorized"
  | "forbidden"
  | "rate_limit"
  | "unavailable"
  | "unknown";

export type AuthResult =
  | { ok: true; data: AuthSuccess }
  | { ok: false; kind: AuthErrorKind; message: string; detail?: string };

export type SignupResult =
  | { ok: true; data: SignupSuccess }
  | { ok: false; kind: AuthErrorKind; message: string; detail?: string };

/** Prefer payload.error (server HTTPException handler), then payload.detail. */
function extractServerMessage(payload: unknown): {
  message: string;
  code?: string;
  detail: unknown;
} {
  if (!payload || typeof payload !== "object") {
    return { message: "", detail: undefined };
  }
  const obj = payload as Record<string, unknown>;
  const code = typeof obj.code === "string" ? obj.code : undefined;
  if (typeof obj.error === "string" && obj.error.trim()) {
    return { message: obj.error, code, detail: obj.error };
  }
  const detail = obj.detail;
  if (typeof detail === "string" && detail.trim()) {
    return { message: detail, code, detail };
  }
  if (Array.isArray(detail)) {
    return { message: friendlyValidationDetail(detail), code, detail };
  }
  return { message: "", code, detail };
}

async function postAuth(
  path: "/auth/signup" | "/auth/login",
  body: Record<string, string>,
): Promise<AuthResult | SignupResult> {
  let res: Response;
  try {
    res = await fetch(`${AUTH_API}${path}`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
  } catch {
    return {
      ok: false,
      kind: "network",
      message: "Could not reach aanya. Check your connection and try again.",
    };
  }

  let payload: unknown = null;
  try {
    payload = await res.json();
  } catch {
    payload = null;
  }

  const { message: serverMsg, code, detail } = extractServerMessage(payload);
  const detailStr =
    typeof detail === "string" ? detail : detail != null ? String(detail) : "";

  if (res.ok && payload && typeof payload === "object") {
    if (path === "/auth/signup") {
      const p = payload as Record<string, unknown>;
      if ("user" in p && "requires_approval" in p) {
        return {
          ok: true,
          data: {
            user: p.user as AuthUser,
            status: String(p.status || ""),
            requires_approval: Boolean(p.requires_approval),
            message: String(p.message || ""),
            token: (p.token as string | null) ?? null,
            expires_at: (p.expires_at as string | null) ?? null,
          },
        };
      }
    }
    if ("token" in payload && (payload as { token: unknown }).token) {
      return { ok: true, data: payload as AuthSuccess };
    }
  }

  if (res.status === 409) {
    return {
      ok: false,
      kind: "conflict",
      message: "That email already has an account.",
      detail: detailStr,
    };
  }
  if (res.status === 422) {
    return {
      ok: false,
      kind: "validation",
      message: friendlyValidationDetail(detail),
      detail: detailStr,
    };
  }
  if (res.status === 401) {
    return {
      ok: false,
      kind: "unauthorized",
      message: "That email and password do not match.",
      detail: detailStr,
    };
  }
  if (res.status === 403) {
    let message: string;
    if (code === "pending" || code === "declined" || code === "inactive") {
      message = serverMsg || "This account is not active.";
    } else if (serverMsg) {
      message = serverMsg;
    } else {
      message = "This account is not active.";
    }
    return {
      ok: false,
      kind: "forbidden",
      message,
      detail: detailStr,
    };
  }
  if (res.status === 429) {
    return {
      ok: false,
      kind: "rate_limit",
      message: "Too many attempts. Wait a few minutes and try again.",
      detail: detailStr,
    };
  }
  if (res.status === 503) {
    return {
      ok: false,
      kind: "unavailable",
      message: "Accounts are unavailable right now, try again shortly.",
      detail: detailStr,
    };
  }

  return {
    ok: false,
    kind: "unknown",
    message: "Could not reach aanya. Check your connection and try again.",
  };
}

export function signup(input: {
  email: string;
  password: string;
  display_name?: string;
}): Promise<SignupResult> {
  const body: Record<string, string> = {
    email: input.email.trim(),
    password: input.password,
  };
  const name = (input.display_name || "").trim();
  if (name) body.display_name = name;
  return postAuth("/auth/signup", body) as Promise<SignupResult>;
}

export function login(input: {
  email: string;
  password: string;
}): Promise<AuthResult> {
  return postAuth("/auth/login", {
    email: input.email.trim(),
    password: input.password,
  }) as Promise<AuthResult>;
}

/* ----------------------------------------------------------------------
   Setting / resetting a password through an emailed link
   ---------------------------------------------------------------------- */

export type PasswordLinkInfo =
  | { ok: true; valid: boolean; emailHint?: string; purpose?: string }
  | { ok: false; kind: AuthErrorKind; message: string };

export type PasswordStepResult =
  | { ok: true; message: string }
  | { ok: false; kind: AuthErrorKind; message: string; code?: string };

async function postPassword(
  path: "/auth/password/forgot" | "/auth/password/check" | "/auth/password/reset",
  body: Record<string, string>,
): Promise<
  | { status: number; payload: Record<string, unknown> }
  | { network: true }
> {
  try {
    const res = await fetch(`${AUTH_API}${path}`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
      cache: "no-store",
      // The link's token must never travel in a Referer header.
      referrerPolicy: "no-referrer",
    });
    let payload: Record<string, unknown> = {};
    try {
      const json: unknown = await res.json();
      if (json && typeof json === "object") payload = json as Record<string, unknown>;
    } catch {
      /* no body */
    }
    return { status: res.status, payload };
  } catch {
    return { network: true };
  }
}

const NETWORK_MESSAGE = "Could not reach aanya. Check your connection and try again.";

function passwordFailure(
  status: number,
  payload: Record<string, unknown>,
): { kind: AuthErrorKind; message: string; code?: string } {
  const code = typeof payload.code === "string" ? payload.code : undefined;
  if (status === 429) {
    return { kind: "rate_limit", message: "Too many attempts. Wait a while and try again." };
  }
  if (status === 503) {
    return { kind: "unavailable", message: "Accounts are unavailable right now, try again shortly." };
  }
  if (status === 422) {
    return { kind: "validation", message: friendlyValidationDetail(payload.detail) };
  }
  if (typeof payload.error === "string" && payload.error) {
    return { kind: "unknown", message: payload.error, code };
  }
  return { kind: "unknown", message: NETWORK_MESSAGE };
}

/** Ask for a link. The answer is the same whether or not the email has an account. */
export async function requestPasswordReset(email: string): Promise<PasswordStepResult> {
  const r = await postPassword("/auth/password/forgot", { email: email.trim() });
  if ("network" in r) return { ok: false, kind: "network", message: NETWORK_MESSAGE };
  if (r.status === 200) {
    return {
      ok: true,
      message:
        typeof r.payload.message === "string"
          ? r.payload.message
          : "If that email has an aanya account, we've sent a link.",
    };
  }
  return { ok: false, ...passwordFailure(r.status, r.payload) };
}

/** Is this link still good? Does not use it up. */
export async function checkPasswordLink(token: string): Promise<PasswordLinkInfo> {
  const r = await postPassword("/auth/password/check", { token });
  if ("network" in r) return { ok: false, kind: "network", message: NETWORK_MESSAGE };
  if (r.status === 200) {
    return {
      ok: true,
      valid: r.payload.valid === true,
      emailHint: typeof r.payload.email_hint === "string" ? r.payload.email_hint : undefined,
      purpose: typeof r.payload.purpose === "string" ? r.payload.purpose : undefined,
    };
  }
  const f = passwordFailure(r.status, r.payload);
  return { ok: false, kind: f.kind, message: f.message };
}

/** Set the new password with the link's token. */
export async function setPasswordWithLink(
  token: string,
  password: string,
): Promise<PasswordStepResult> {
  const r = await postPassword("/auth/password/reset", { token, password });
  if ("network" in r) return { ok: false, kind: "network", message: NETWORK_MESSAGE };
  if (r.status === 200 && r.payload.ok === true) {
    return {
      ok: true,
      message: typeof r.payload.message === "string" ? r.payload.message : "Your password is set.",
    };
  }
  return { ok: false, ...passwordFailure(r.status, r.payload) };
}
