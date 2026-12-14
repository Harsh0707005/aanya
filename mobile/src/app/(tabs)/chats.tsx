import * as Haptics from 'expo-haptics';
import { useFocusEffect, useRouter } from 'expo-router';
import { useCallback, useMemo, useRef, useState } from 'react';
import { Alert, FlatList, RefreshControl, View } from 'react-native';
import { Icon } from '@/components/Icon';
import { RowsSkeleton } from '@/components/Skeleton';
import { Spark } from '@/components/Spark';
import { Empty, Press, T, useTopPad } from '@/components/ui';
import { api, plainError } from '@/lib/api';
import { prefetch } from '@/lib/chatData';
import { ago } from '@/lib/time';
import { space, useTheme } from '@/theme';

type Convo = { id: string; title: string; updated_at: string; source?: string; message_count?: number };

export default function Chats() {
  const t = useTheme();
  const topPad = useTopPad();
  const router = useRouter();
  const [items, setItems] = useState<Convo[]>([]);
  const [more, setMore] = useState(false);
  const [loaded, setLoaded] = useState(false);
  const [refreshing, setRefreshing] = useState(false);
  const [problem, setProblem] = useState('');
  const fetching = useRef(false);

  const load = useCallback(async (offset = 0) => {
    if (fetching.current) return;
    fetching.current = true;
    try {
      const res = await api(`/conversations?limit=30&offset=${offset}`);
      const rows = (res.conversations || []) as Convo[];
      setItems((cur) => (offset ? [...cur, ...rows.filter((r) => !cur.some((c) => c.id === r.id))] : rows));
      setMore(!!res.has_more);
      // The chats most likely to be opened next are fetched now, so they open at once.
      if (!offset) rows.slice(0, 4).forEach((r) => prefetch(r.id));
      setProblem('');
    } catch (e) {
      // Keep what is already on screen; only say so when there is nothing.
      setProblem(plainError(e));
    } finally {
      fetching.current = false;
      setLoaded(true);
    }
  }, []);

  useFocusEffect(
    useCallback(() => {
      load(0);
    }, [load]),
  );

  function remove(c: Convo) {
    Alert.alert('Delete this chat?', `"${c.title}" will be removed. What aanya remembers about you stays.`, [
      { text: 'Cancel', style: 'cancel' },
      {
        text: 'Delete',
        style: 'destructive',
        onPress: async () => {
          Haptics.impactAsync(Haptics.ImpactFeedbackStyle.Medium).catch(() => {});
          const before = items;
          setItems((x) => x.filter((y) => y.id !== c.id));
          try {
            await api(`/conversations/${c.id}`, { method: 'DELETE' });
          } catch {
            setItems(before);
          }
        },
      },
    ]);
  }

  // Her own chat stays at the top; everything else is newest first below it.
  const shown = useMemo(() => [...items.filter((c) => c.source === 'initiative'), ...items.filter((c) => c.source !== 'initiative')], [items]);

  return (
    <FlatList
      style={{ flex: 1, backgroundColor: t.bg }}
      contentInsetAdjustmentBehavior="automatic"
      data={shown}
      keyExtractor={(c) => c.id}
      onEndReached={() => more && load(items.length)}
      onEndReachedThreshold={0.4}
      refreshControl={<RefreshControl refreshing={refreshing} tintColor={t.ink3} onRefresh={async () => { setRefreshing(true); await load(0); setRefreshing(false); }} />}
      contentContainerStyle={{ paddingTop: topPad, paddingBottom: 40 }}
      ListHeaderComponent={
        <View style={{ paddingHorizontal: space.gutter, paddingBottom: space.lg, flexDirection: 'row', alignItems: 'flex-end', justifyContent: 'space-between' }}>
          <T v="display" accessibilityRole="header">Chats</T>
          <Press haptic="light" onPress={() => router.push('/chat/new')} accessibilityLabel="New chat" style={{ width: 44, height: 44, borderRadius: 22, backgroundColor: t.ink, alignItems: 'center', justifyContent: 'center' }}>
            <Icon name="plus" color={t.bg} size={22} weight={2.2} />
          </Press>
        </View>
      }
      ListEmptyComponent={loaded ? <Empty title={problem ? "Couldn't load your chats" : 'No chats yet'} body={problem || 'Start one and it will be kept here.'} /> : <RowsSkeleton />}
      renderItem={({ item }) => {
        const hers = item.source === 'initiative';
        return (
          <Press dim onPressIn={() => prefetch(item.id)} onPress={() => router.push({ pathname: '/chat/[id]', params: { id: item.id, title: item.title } })} onLongPress={() => remove(item)} accessibilityHint="Hold to delete">
            <View style={{ paddingHorizontal: space.gutter, paddingVertical: 14, flexDirection: 'row', alignItems: 'center', gap: space.md }}>
              {hers ? <Spark size={24} /> : null}
              <View style={{ flex: 1, gap: 2, borderBottomWidth: 0 }}>
                <T numberOfLines={1} style={hers ? { fontWeight: '600' } : undefined}>{item.title}</T>
                <T v="caption" tone="ink3">{hers ? 'Things she looked into for you' : ago(item.updated_at)}</T>
              </View>
            </View>
            <View style={{ height: 1, backgroundColor: t.line, marginLeft: space.gutter }} />
          </Press>
        );
      }}
    />
  );
}
