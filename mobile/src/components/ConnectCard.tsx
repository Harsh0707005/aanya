import { Image } from 'expo-image';
import { useEffect, useState } from 'react';
import { View } from 'react-native';
import Animated, { FadeIn, useReducedMotion } from 'react-native-reanimated';
import { api, plainError } from '@/lib/api';
import { connectApp, isConnected, liveAccounts, logoFor, type AppInfo, type ConnectRequest } from '@/lib/apps';
import { EASE_OUT, radius, space, useTheme } from '@/theme';
import { Icon } from './Icon';
import { Press, T } from './ui';

export function AppLogo({ slug, logo, size = 44 }: { slug: string; logo?: string | null; size?: number }) {
  const t = useTheme();
  return (
    <View style={{ width: size, height: size, borderRadius: size * 0.26, backgroundColor: '#ffffff', alignItems: 'center', justifyContent: 'center', borderWidth: 1, borderColor: t.line }}>
      <Image source={{ uri: logo || logoFor(slug) }} style={{ width: size * 0.62, height: size * 0.62 }} contentFit="contain" transition={120} />
    </View>
  );
}

// Shown under a reply when aanya needs an app connected to carry on. One tap
// signs in inside the app; when it lands, the card says so and she continues.
export function ConnectCard({ req, onConnected }: { req: ConnectRequest; onConnected?: (name: string) => void }) {
  const t = useTheme();
  const reduced = useReducedMotion();
  const [phase, setPhase] = useState<'idle' | 'waiting' | 'done'>('idle');
  const [note, setNote] = useState('');

  // A card drawn from an older message may already be connected.
  useEffect(() => {
    let alive = true;
    api<AppInfo>(`/connectors/apps/${req.slug}`)
      .then((app) => {
        if (!alive) return;
        const names = liveAccounts(app).map((a) => String(a.name || '').toLowerCase());
        if (req.account ? names.includes(req.account.toLowerCase()) : isConnected(app)) setPhase('done');
      })
      .catch(() => {});
    return () => {
      alive = false;
    };
  }, [req.slug, req.account]);

  async function go() {
    setPhase('waiting');
    setNote('');
    try {
      const result = await connectApp(req.slug, req.account ? { name: req.account } : {});
      if (result === 'connected') {
        setPhase('done');
        onConnected?.(req.account ? `${req.name} (${req.account})` : req.name);
      } else {
        setPhase('idle');
        setNote("That didn't finish. Try again when you're ready.");
      }
    } catch (e) {
      setPhase('idle');
      setNote(plainError(e));
    }
  }

  const done = phase === 'done';
  return (
    <Animated.View entering={reduced ? undefined : FadeIn.duration(220)} style={{ backgroundColor: t.surface, borderRadius: radius.lg, borderWidth: 1, borderColor: t.line, padding: space.md, gap: space.sm }}>
      <View style={{ flexDirection: 'row', alignItems: 'center', gap: space.md }}>
        <AppLogo slug={req.slug} />
        <View style={{ flex: 1, gap: 1 }}>
          <T v="heading" numberOfLines={1}>
            {done ? `${req.name} is connected` : `Connect ${req.name}`}
          </T>
          <T v="caption" tone="ink3" numberOfLines={2}>
            {done ? 'I can use it for you now.' : phase === 'waiting' ? 'Finish signing in. I will pick it up from there.' : req.account ? `Your ${req.account} account. Sign in once and I can carry on.` : 'Sign in once and I can carry on.'}
          </T>
        </View>
        <Press
          haptic="light"
          disabled={phase !== 'idle'}
          onPress={go}
          accessibilityLabel={done ? `${req.name} connected` : `Connect ${req.name}`}
          style={
            {
              height: 38,
              minWidth: 38,
              paddingHorizontal: done ? 0 : 16,
              borderRadius: 19,
              alignItems: 'center',
              justifyContent: 'center',
              backgroundColor: done ? t.emberSoft : t.ink,
              opacity: 1,
              transitionProperty: ['backgroundColor'],
              transitionDuration: 200,
              transitionTimingFunction: EASE_OUT,
            } as any
          }>
          {done ? <Icon name="check" color={t.ember} size={18} weight={2.6} /> : <T v="callout" style={{ color: t.bg, fontWeight: '600' }}>{phase === 'waiting' ? 'Waiting…' : 'Connect'}</T>}
        </Press>
      </View>
      {note ? (
        <T v="caption" tone="ink3">
          {note}
        </T>
      ) : null}
    </Animated.View>
  );
}
