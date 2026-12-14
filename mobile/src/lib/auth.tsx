import { createContext, useCallback, useContext, useEffect, useMemo, useState, type ReactNode } from 'react';
import { stopPush } from './push';
import { api, loadSavedUser, loadToken, saveToken, saveUser, setSignedOutHandler } from './api';

export type User = { id: string; email: string; display_name: string; status: string; is_admin?: boolean };

type Auth = {
  ready: boolean;
  user: User | null;
  signIn: (email: string, password: string) => Promise<void>;
  // Returns true when the account still has to be approved before sign-in.
  signUp: (name: string, email: string, password: string) => Promise<boolean>;
  signOut: () => Promise<void>;
  refresh: () => Promise<void>;
};

const Ctx = createContext<Auth | null>(null);

export function AuthProvider({ children }: { children: ReactNode }) {
  const [ready, setReady] = useState(false);
  const [user, setUser] = useState<User | null>(null);

  const refresh = useCallback(async () => {
    const who = await api<{ user: User }>('/auth/whoami', { timeoutMs: 8000 });
    setUser(who.user);
    saveUser(who.user);
  }, []);

  useEffect(() => {
    setSignedOutHandler(() => setUser(null));
    (async () => {
      // Never hold the launch screen on the network. With a saved session the
      // app opens at once as the person it last knew, and the check with the
      // server runs behind it: a refused session signs them out (api() does
      // that), a slow or missing connection changes nothing.
      const token = await loadToken();
      const saved = token ? await loadSavedUser<User>() : null;
      if (saved) setUser(saved);
      if (token && !saved) {
        try {
          await refresh();
        } catch {
          // No saved identity and no answer: the sign-in screen is the honest place to be.
        }
      } else if (token) {
        refresh().catch(() => {});
      }
      setReady(true);
    })();
    return () => setSignedOutHandler(null);
  }, [refresh]);

  const value = useMemo<Auth>(
    () => ({
      ready,
      user,
      refresh,
      signIn: async (email, password) => {
        const res = await api<{ user: User; token: string }>('/auth/login', { body: { email, password }, auth: false });
        await saveToken(res.token);
        await saveUser(res.user);
        setUser(res.user);
      },
      signUp: async (name, email, password) => {
        const res = await api<{ user: User; token: string | null; requires_approval: boolean }>('/auth/signup', {
          body: { display_name: name, email, password },
          auth: false,
        });
        if (res.token) {
          await saveToken(res.token);
          await saveUser(res.user);
          setUser(res.user);
          return false;
        }
        return true;
      },
      signOut: async () => {
        try {
          await stopPush();
          await api('/auth/logout', { method: 'POST' });
        } catch {
          // Signing out locally is what matters.
        }
        await saveToken(null);
        setUser(null);
      },
    }),
    [ready, user, refresh],
  );
  return <Ctx.Provider value={value}>{children}</Ctx.Provider>;
}

export function useAuth() {
  const v = useContext(Ctx);
  if (!v) throw new Error('useAuth outside AuthProvider');
  return v;
}

export function firstName(user: User | null) {
  const n = (user?.display_name || '').trim().split(/\s+/)[0];
  return n || '';
}
