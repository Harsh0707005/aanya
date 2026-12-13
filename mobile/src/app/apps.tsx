import * as Haptics from 'expo-haptics';
import { Image } from 'expo-image';
import * as WebBrowser from 'expo-web-browser';
import { useCallback, useEffect, useRef, useState } from 'react';
import { Alert, FlatList, TextInput, View } from 'react-native';
import { Empty, Press, T } from '@/components/ui';
import { api, plainError } from '@/lib/api';
import { radius, space, useTheme } from '@/theme';

type App = { slug: string; name: string; logo?: string; description?: string; status?: string; connect?: string; connect_hint?: string | null; accounts?: { id: string; name?: string; status?: string }[] };

const isOn = (a: App) => a.status === 'connected' || (a.accounts || []).some((x) => x.status === 'connected' || x.status === 'active');

export default function Apps() {
  const t = useTheme();
  const [apps, setApps] = useState<App[]>([]);
  const [q, setQ] = useState('');
  const [cursor, setCursor] = useState<string | null>(null);
  const [loaded, setLoaded] = useState(false);
  const [problem, setProblem] = useState('');
  const [pending, setPending] = useState<string | null>(null);
  const ask = useRef(0);

  const load = useCallback(async (search: string, after?: string | null) => {
    const mine = ++ask.current;
    try {
      const res = await api(`/connectors/apps?limit=30${search ? `&search=${encodeURIComponent(search)}` : ''}${after ? `&cursor=${encodeURIComponent(after)}` : ''}`);
      if (mine !== ask.current) return; // a newer search already answered
      setApps((cur) => (after ? [...cur, ...(res.apps || [])] : res.apps || []));
      setCursor(res.next_cursor || null);
      setProblem('');
    } catch (e) {
      if (mine === ask.current) setProblem(plainError(e));
    } finally {
      if (mine === ask.current) setLoaded(true);
    }
  }, []);

  useEffect(() => {
    const timer = setTimeout(() => load(q.trim()), q ? 250 : 0);
    return () => clearTimeout(timer);
  }, [q, load]);

  async function connect(app: App) {
    setPending(app.slug);
    try {
      const res = await api(`/connectors/apps/${app.slug}/connect`, { body: {} });
      if (res.redirect_url) {
        // The sign-in happens on that app's own page. aanya never sees the password.
        await WebBrowser.openAuthSessionAsync(res.redirect_url, 'aanya://connected');
        await load(q.trim());
        Haptics.selectionAsync().catch(() => {});
      }
    } catch (e) {
      Alert.alert("Couldn't start that", plainError(e));
    } finally {
      setPending(null);
    }
  }

  function manage(app: App) {
    Alert.alert(app.name, 'Connected. aanya can use it when you ask her to.', [
      { text: 'Keep', style: 'cancel' },
      {
        text: 'Disconnect',
        style: 'destructive',
        onPress: async () => {
          try {
            await api(`/connectors/apps/${app.slug}/disconnect`, { body: {} });
            Haptics.impactAsync(Haptics.ImpactFeedbackStyle.Medium).catch(() => {});
            load(q.trim());
          } catch (e) {
            Alert.alert("Couldn't disconnect", plainError(e));
          }
        },
      },
    ]);
  }

  return (
    <FlatList
      style={{ flex: 1, backgroundColor: t.bg }}
      data={apps}
      keyExtractor={(a) => a.slug}
      keyboardShouldPersistTaps="handled"
      keyboardDismissMode="on-drag"
      onEndReached={() => cursor && load(q.trim(), cursor)}
      onEndReachedThreshold={0.5}
      contentContainerStyle={{ paddingBottom: 40 }}
      ListHeaderComponent={
        <View style={{ padding: space.gutter, gap: space.md }}>
          <T tone="ink2">Connect the apps you already use and she can read, write and act in them for you.</T>
          <TextInput value={q} onChangeText={setQ} placeholder="Search apps" placeholderTextColor={t.ink3} autoCorrect={false} clearButtonMode="while-editing" returnKeyType="search"
            style={{ height: 46, borderRadius: radius.md, backgroundColor: t.surface, borderWidth: 1, borderColor: t.line, paddingHorizontal: space.lg, fontSize: 17, color: t.ink }} />
        </View>
      }
      ListEmptyComponent={loaded ? <Empty title={problem ? "Couldn't load apps" : 'No app by that name'} body={problem || 'Try a shorter search.'} /> : undefined}
      renderItem={({ item }) => {
        const on = isOn(item);
        return (
          <View style={{ paddingHorizontal: space.gutter, paddingVertical: 12, flexDirection: 'row', alignItems: 'center', gap: space.md }}>
            <View style={{ width: 44, height: 44, borderRadius: 11, backgroundColor: '#ffffff', alignItems: 'center', justifyContent: 'center', borderWidth: 1, borderColor: t.line }}>
              {item.logo ? <Image source={{ uri: item.logo }} style={{ width: 28, height: 28 }} contentFit="contain" /> : <T v="heading" style={{ color: '#15171c' }}>{item.name.charAt(0)}</T>}
            </View>
            <View style={{ flex: 1, gap: 1 }}>
              <T v="heading" numberOfLines={1}>{item.name}</T>
              <T v="caption" tone="ink3" numberOfLines={1}>{on ? 'Connected' : item.description || ''}</T>
            </View>
            <Press haptic="light" disabled={pending === item.slug} onPress={() => (on ? manage(item) : connect(item))} accessibilityLabel={on ? `Manage ${item.name}` : `Connect ${item.name}`}
              style={{ height: 36, paddingHorizontal: 16, borderRadius: 18, justifyContent: 'center', backgroundColor: on ? t.emberSoft : t.ink }}>
              <T v="callout" style={{ fontWeight: '600', color: on ? t.ember : t.bg }}>{pending === item.slug ? '…' : on ? 'On' : 'Connect'}</T>
            </Press>
          </View>
        );
      }}
    />
  );
}
