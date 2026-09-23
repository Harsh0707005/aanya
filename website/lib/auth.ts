/** Shared client helpers for signup / login against the live Aanya API. */

export const AUTH_API = "https://aanya.examplecorp.com";
export const TOKEN_KEY = "aanya-token";
export const USER_KEY = "aanya-user";

export type AuthUser = {
  id: string;
  email: string;
  display_name: string;
  status: string;
  created_at?: string | null;
};

export type AuthSuccess = {
  user: AuthUser;
  token: string;
  expires_at?: string | null;
};

const EMAIL_RE = /^[^@\s]+@[^@\s]+\.[^@\s]+$/;
export const MIN_PASSWORD_LENGTH = 8;

export function looksLikeEmail(value: string): boolean {
  return EMAIL_RE.test(value.trim());
}

export function storeSession(data: AuthSuccess): void {
  try {
    localStorage.setItem(TOKEN_KEY, data.token);
    localStorage.setItem(USER_KEY, JSON.stringify(data.user));
  } catch {
    /* storage unavailable — still have the token in memory for handoff */
  }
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

async function postAuth(
  path: "/auth/signup" | "/auth/login",
  body: Record<string, string>,
): Promise<AuthResult> {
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

  const detail =
    payload && typeof payload === "object" && "detail" in payload
      ? (payload as { detail: unknown }).detail
      : undefined;
  const detailStr =
    typeof detail === "string" ? detail : detail != null ? String(detail) : "";

  if (res.ok && payload && typeof payload === "object" && "token" in payload) {
    return { ok: true, data: payload as AuthSuccess };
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
    const inviteOnly =
      detailStr.toLowerCase().includes("invite") || path === "/auth/signup";
    return {
      ok: false,
      kind: "forbidden",
      message: inviteOnly
        ? "aanya is invite-only right now. Ask for an invite and you will get a link."
        : "This account is not active.",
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
}): Promise<AuthResult> {
  const body: Record<string, string> = {
    email: input.email.trim(),
    password: input.password,
  };
  const name = (input.display_name || "").trim();
  if (name) body.display_name = name;
  return postAuth("/auth/signup", body);
}

export function login(input: {
  email: string;
  password: string;
}): Promise<AuthResult> {
  return postAuth("/auth/login", {
    email: input.email.trim(),
    password: input.password,
  });
}
