import { useFocusEffect, useRouter } from 'expo-router';
import { useCallback, useEffect, useRef, useState } from 'react';
import { FlatList, TextInput, View } from 'react-native';
import { AppLogo } from '@/components/ConnectCard';
import { Icon } from '@/components/Icon';
import { RowsSkeleton } from '@/components/Skeleton';
import { Empty, Press, T } from '@/components/ui';
import { api, plainError } from '@/lib/api';
import { isConnected, liveAccounts, remember, type AppInfo } from '@/lib/apps';
import { radius, space, useTheme } from '@/theme';

// Connected apps first, as a short list you manage; everything else below it,
// found by search. Tapping any app slides up its own sheet, where connecting
// and disconnecting happen.
export default function Apps() {
  const t = useTheme();
  const router = useRouter();
  const [apps, setApps] = useState<AppInfo[]>([]);
  const [q, setQ] = useState('');
  const [cursor, setCursor] = useState<string | null>(null);
  const [loaded, setLoaded] = useState(false);
  const [problem, setProblem] = useState('');
  const ask = useRef(0);

  const load = useCallback(async (search: string, after?: string | null) => {
    const mine = ++ask.current;
    try {
      const res = await api(`/connectors/apps?limit=30${search ? `&search=${encodeURIComponent(search)}` : ''}${after ? `&cursor=${encodeURIComponent(after)}` : ''}`);
      if (mine !== ask.current) return; // a newer search already answered
      remember(res.apps || []);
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

  // Coming back from an app's sheet: its state may have changed.
  const first = useRef(true);
  useFocusEffect(
    useCallback(() => {
      if (first.current) first.current = false;
      else load(q.trim());
      // eslint-disable-next-line react-hooks/exhaustive-deps
    }, [load]),
  );

  const mine = apps.filter(isConnected);
  const rest = apps.filter((a) => !isConnected(a));
  const open = (a: AppInfo) => router.push({ pathname: '/app-detail', params: { slug: a.slug, name: a.name } });

  return (
    <FlatList
      style={{ flex: 1, backgroundColor: t.bg }}
      data={rest}
      keyExtractor={(a) => a.slug}
      keyboardShouldPersistTaps="handled"
      keyboardDismissMode="on-drag"
      onEndReached={() => cursor && load(q.trim(), cursor)}
      onEndReachedThreshold={0.5}
      contentContainerStyle={{ paddingBottom: 40 }}
      ListHeaderComponent={
        <View style={{ paddingHorizontal: space.gutter, paddingTop: space.md, gap: space.lg }}>
          <View style={{ height: 46, borderRadius: radius.md, backgroundColor: t.surface, borderWidth: 1, borderColor: t.line, paddingHorizontal: space.md, flexDirection: 'row', alignItems: 'center', gap: 8 }}>
            <Icon name="search" color={t.ink3} size={18} />
            <TextInput value={q} onChangeText={setQ} placeholder="Search 1,000+ apps" placeholderTextColor={t.ink3} autoCorrect={false} clearButtonMode="while-editing" returnKeyType="search" style={{ flex: 1, fontSize: 17, color: t.ink, height: 44 }} />
          </View>
          {mine.length ? (
            <View style={{ gap: space.sm }}>
              <T v="caption" tone="ink3" style={{ fontWeight: '600' }}>Connected</T>
              <View style={{ backgroundColor: t.surface, borderRadius: radius.lg, borderWidth: 1, borderColor: t.line }}>
                {mine.map((a, i) => {
                  const n = liveAccounts(a).length;
                  return (
                    <Press key={a.slug} dim onPress={() => open(a)}>
                      <View style={{ flexDirection: 'row', alignItems: 'center', gap: space.md, padding: space.md, borderTopWidth: i ? 1 : 0, borderColor: t.line }}>
                        <AppLogo slug={a.slug} logo={a.logo} size={40} />
                        <View style={{ flex: 1 }}>
                          <T v="heading" numberOfLines={1}>{a.name}</T>
                          <T v="caption" tone="ink3" numberOfLines={1}>{n > 1 ? `${n} accounts` : liveAccounts(a)[0]?.name || 'Connected'}</T>
                        </View>
                        <Icon name="chevron" color={t.ink3} size={16} />
                      </View>
                    </Press>
                  );
                })}
              </View>
            </View>
          ) : null}
          {rest.length ? <T v="caption" tone="ink3" style={{ fontWeight: '600' }}>{q ? 'Results' : mine.length ? 'Add another' : 'Popular'}</T> : null}
        </View>
      }
      ListEmptyComponent={!loaded ? <RowsSkeleton tile rows={8} /> : !mine.length ? <Empty title={problem ? "Couldn't load apps" : 'No app by that name'} body={problem || 'Try a shorter search.'} /> : undefined}
      renderItem={({ item }) => (
        <Press dim onPress={() => open(item)}>
          <View style={{ paddingHorizontal: space.gutter, paddingVertical: 10, flexDirection: 'row', alignItems: 'center', gap: space.md }}>
            <AppLogo slug={item.slug} logo={item.logo} size={40} />
            <View style={{ flex: 1, gap: 1 }}>
              <T v="heading" numberOfLines={1}>{item.name}</T>
              <T v="caption" tone="ink3" numberOfLines={1}>{item.description || item.category || ''}</T>
            </View>
            <View style={{ width: 30, height: 30, borderRadius: 15, backgroundColor: t.sunken, alignItems: 'center', justifyContent: 'center' }}>
              <Icon name="plus" color={t.ink2} size={16} />
            </View>
          </View>
        </Press>
      )}
    />
  );
}
