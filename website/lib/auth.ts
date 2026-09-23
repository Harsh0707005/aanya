/** Shared client helpers for signup / login against the live Aanya API. */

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
