import * as Haptics from 'expo-haptics';
import * as WebBrowser from 'expo-web-browser';
import { AppState, Platform } from 'react-native';
import { api } from './api';

export type Account = { id: string; name?: string; status?: string };
export type AppInfo = {
  slug: string;
  name: string;
  logo?: string | null;
  description?: string;
  category?: string | null;
  status?: string;
  connect?: string; // "sign_in" or "api_key"
  connect_hint?: string | null;
  accounts?: Account[];
  max_accounts?: number;
};
export type ConnectRequest = { slug: string; name: string; account?: string | null };

// Apps already seen in a list this session. An app's sheet opens with these
// details in place and only then checks the server, so nothing pops in late.
export const known = new Map<string, AppInfo>();
export const remember = (apps: AppInfo[]) => apps.forEach((a) => a?.slug && known.set(a.slug, a));

export const logoFor = (slug: string) => `https://logos.composio.dev/api/${encodeURIComponent(slug.toLowerCase())}`;

const live = (s?: string) => s === 'connected' || s === 'active';
export const liveAccounts = (a?: AppInfo | null) => (a?.accounts || []).filter((x) => live(x.status));
export const isConnected = (a?: AppInfo | null) => !!a && (live(a.status) || liveAccounts(a).length > 0);

// "connect app gmail: Gmail · Work" — the line aanya's work emits when she
// needs an app connected. The chat turns it into a Connect card.
export function parseConnectLine(text: string): ConnectRequest | null {
  const m = /connect app ([a-z0-9_-]+):\s*(.+?)\s*$/i.exec(String(text || '').replace(/\x1b\[[0-9;]*m/g, ''));
  if (!m) return null;
  const parts = m[2].split(/\s+·\s+/).map((p) => p.trim());
  return { slug: m[1].toLowerCase(), name: parts[0] || m[1], account: parts.slice(1).join(' · ') || null };
}

export type AppUse = { slug: string; name: string; action: string };

// "using app gmail: Gmail · Fetch emails · Work" — the line her work emits
// each time she reads from or acts in a connected app. The chat shows it as
// the app's logo beside what she is doing there.
export function parseUseLine(text: string): AppUse | null {
  const m = /using app ([a-z0-9_-]+):\s*(.+?)\s*$/i.exec(String(text || '').replace(/\x1b\[[0-9;]*m/g, ''));
  if (!m) return null;
  const parts = m[2].split(/\s+·\s+/).map((p) => p.trim());
  return { slug: m[1].toLowerCase(), name: parts[0] || m[1], action: parts[1] || '' };
}

const sleep = (ms: number) => new Promise((r) => setTimeout(r, ms));

// Connects an app without leaving aanya. The sign-in page belongs to the app
// being connected (Google, Slack…), so it opens in the system's in-app browser
// sheet: those sites refuse to sign people in inside an app's own web view,
// and this way aanya never sees the password. While the sheet is up we watch
// for the connection and close the sheet ourselves the moment it lands.
export async function connectApp(slug: string, opts: { name?: string; accountId?: string } = {}): Promise<'connected' | 'cancelled'> {
  const before = new Set(liveAccounts(await api<AppInfo>(`/connectors/apps/${slug}`).catch(() => null)).map((a) => a.id));
  const started = await api(`/connectors/apps/${slug}/connect`, { body: { ...(opts.name ? { name: opts.name } : {}), ...(opts.accountId ? { account_id: opts.accountId } : {}) } });
  const url = started?.redirect_url;
  const target = started?.account_id ? String(started.account_id) : null;
  if (!url) return 'cancelled';

  let done = false;
  let open = true;
  const landed = async () => {
    const app = await api<AppInfo>(`/connectors/apps/${slug}`).catch(() => null);
    const now = liveAccounts(app);
    return target ? now.some((a) => a.id === target) : now.some((a) => !before.has(a.id)) || (before.size === 0 && isConnected(app));
  };
  const watch = (async () => {
    while (open && !done) {
      await sleep(1800);
      if (AppState.currentState !== 'active' && Platform.OS === 'ios') continue;
      if (await landed()) {
        done = true;
        if (Platform.OS === 'ios') WebBrowser.dismissBrowser();
      }
    }
  })();

  await WebBrowser.openBrowserAsync(url, {
    presentationStyle: WebBrowser.WebBrowserPresentationStyle.PAGE_SHEET,
    dismissButtonStyle: 'cancel',
    enableBarCollapsing: true,
  }).catch(() => null);

  // iOS resolves when the sheet closes. Android returns at once and the person
  // comes back on their own, so give the connection a little longer to show.
  const tries = Platform.OS === 'ios' ? 3 : 40;
  for (let i = 0; i < tries && !done; i++) {
    if (await landed()) done = true;
    else await sleep(1500);
  }
  open = false;
  await watch.catch(() => {});
  if (done) Haptics.notificationAsync(Haptics.NotificationFeedbackType.Success).catch(() => {});
  else if (target) api(`/connectors/apps/${slug}/disconnect`, { body: { account_id: target } }).catch(() => {}); // don't leave a half-made account behind
  return done ? 'connected' : 'cancelled';
}
