import { Platform } from 'react-native';
import { api } from './api';

// Notifications from aanya when the app is closed. Android only for now: an
// iPhone needs Apple's push service, which needs the paid developer account.
// The native module is missing in Expo Go, so everything here is guarded and
// simply does nothing there.
let N: any = null;
try {
  N = require('expo-notifications');
} catch {
  N = null;
}

const CHANNEL = 'aanya';
let registered: string | null = null;
let started = false;

async function sendToken(token: string) {
  if (!token || token === registered) return;
  try {
    await api('/push/register', { method: 'POST', body: { token, platform: Platform.OS } });
    registered = token;
  } catch {
    // Tried again on the next launch.
  }
}

// Called once the person is signed in. Asks for permission the first time.
export async function startPush(onOpen: (conversationId: string) => void): Promise<() => void> {
  if (!N || Platform.OS !== 'android') return () => {};
  const subs: { remove: () => void }[] = [];
  try {
    if (!started) {
      started = true;
      // While she is on screen the chat itself shows what arrived.
      N.setNotificationHandler({
        handleNotification: async () => ({ shouldShowBanner: false, shouldShowList: false, shouldPlaySound: false, shouldSetBadge: false }),
      });
    }
    // Android only shows its permission prompt once a channel exists.
    await N.setNotificationChannelAsync(CHANNEL, { name: 'From aanya', importance: N.AndroidImportance.HIGH, lightColor: '#C2542D' });
    let perm = await N.getPermissionsAsync();
    if (!perm.granted && perm.canAskAgain !== false) perm = await N.requestPermissionsAsync();
    const open = (response: any) => {
      const id = response?.notification?.request?.content?.data?.conversation_id;
      if (id) onOpen(String(id));
    };
    subs.push(N.addNotificationResponseReceivedListener(open));
    // Opened from a notification while the app was closed.
    N.getLastNotificationResponseAsync?.()
      .then((r: any) => {
        if (r) {
          open(r);
          N.clearLastNotificationResponseAsync?.().catch?.(() => {});
        }
      })
      .catch(() => {});
    if (perm.granted) {
      const token = await N.getDevicePushTokenAsync();
      if (token?.data) await sendToken(String(token.data));
      subs.push(N.addPushTokenListener((t: any) => t?.data && sendToken(String(t.data))));
    }
  } catch {
    // No Google services on this phone, or the build has no Firebase file: no notifications, nothing else changes.
  }
  return () => subs.forEach((s) => s.remove());
}

// On sign out this phone stops getting that account's notifications.
export async function stopPush() {
  const token = registered;
  registered = null;
  if (!token) return;
  try {
    await api('/push/unregister', { method: 'POST', body: { token } });
  } catch {}
}
