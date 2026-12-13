import { createContext, useCallback, useContext, useEffect, useMemo, useState, type ReactNode } from 'react';
import { api, loadToken, saveToken, setSignedOutHandler } from './api';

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
    const who = await api<{ user: User }>('/auth/whoami');
    setUser(who.user);
  }, []);

  useEffect(() => {
    setSignedOutHandler(() => setUser(null));
    (async () => {
      const token = await loadToken();
      if (token) {
        try {
          await refresh();
        } catch {
          // Offline at launch keeps the session; a refused one was cleared by api().
        }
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
        setUser(res.user);
      },
      signUp: async (name, email, password) => {
        const res = await api<{ user: User; token: string | null; requires_approval: boolean }>('/auth/signup', {
          body: { display_name: name, email, password },
          auth: false,
        });
        if (res.token) {
          await saveToken(res.token);
          setUser(res.user);
          return false;
        }
        return true;
      },
      signOut: async () => {
        try {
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
