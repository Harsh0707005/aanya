import * as Haptics from 'expo-haptics';
import { useFocusEffect, useRouter } from 'expo-router';
import { useCallback, useState } from 'react';
import { Alert, ScrollView, Switch, View } from 'react-native';
import { Button, Card, Empty, Press, T } from '@/components/ui';
import { api, plainError } from '@/lib/api';
import { ago, until } from '@/lib/time';
import { space, useTheme } from '@/theme';

type Item = { key: string; id: string | number; scheduled: boolean; name: string; cadence: string; on: boolean; next?: string; last?: string; summary?: string };

export default function Watching() {
  const t = useTheme();
  const router = useRouter();
  const [items, setItems] = useState<Item[]>([]);
  const [loaded, setLoaded] = useState(false);
  const [problem, setProblem] = useState('');

  const load = useCallback(async () => {
    try {
      const r = await api('/monitors');
      const sched: Item[] = ((r.scheduled || []) as any[]).map((s) => ({ key: `s${s.id}`, id: s.id, scheduled: true, name: s.name, cadence: s.cadence || '', on: s.status !== 'disabled' && s.status !== 'paused', next: s.next_run_at, last: s.last_run_at, summary: s.last_summary || '' }));
      const live: Item[] = ((r.monitors || []) as any[]).map((m) => ({ key: `m${m.id}`, id: m.id, scheduled: false, name: m.name || m.type || 'Watching', cadence: 'As it happens', on: m.status === 'running' || m.status === 'active', last: m.last_event_at, summary: m.last_summary || '' }));
      setItems([...live, ...sched]);
      setProblem(r.note && !sched.length && !live.length ? '' : '');
    } catch (e) {
      setProblem(plainError(e));
    } finally {
      setLoaded(true);
    }
  }, []);

  useFocusEffect(useCallback(() => { load(); }, [load]));

  async function toggle(it: Item, value: boolean) {
    setItems((x) => x.map((y) => (y.key === it.key ? { ...y, on: value } : y)));
    Haptics.selectionAsync().catch(() => {});
    try {
      await api(it.scheduled ? `/monitors/scheduled/${it.id}/${value ? 'enable' : 'disable'}` : `/monitors/${it.id}/${value ? 'start' : 'stop'}`, { method: 'POST' });
    } catch {
      load();
    }
  }

  function remove(it: Item) {
    Alert.alert('Stop this for good?', it.name, [
      { text: 'Cancel', style: 'cancel' },
      {
        text: 'Stop',
        style: 'destructive',
        onPress: async () => {
          setItems((x) => x.filter((y) => y.key !== it.key));
          try {
            await api(it.scheduled ? `/monitors/scheduled/${it.id}/cancel` : `/monitors/${it.id}/remove`, { method: 'POST' });
          } catch {
            load();
          }
        },
      },
    ]);
  }

  return (
    <ScrollView style={{ flex: 1, backgroundColor: t.bg }} contentContainerStyle={{ padding: space.gutter, gap: space.lg, paddingBottom: 48 }}>
      <T tone="ink2">Things she checks for you on her own time, and tells you about when something changes.</T>
      {items.length ? (
        <Card>
          {items.map((it, n) => (
            <Press key={it.key} dim onLongPress={() => remove(it)} accessibilityHint="Hold to stop for good">
              <View style={{ padding: space.lg, gap: 4, borderTopWidth: n ? 1 : 0, borderColor: t.line, flexDirection: 'row', alignItems: 'center' }}>
                <View style={{ flex: 1, gap: 3, paddingRight: space.md }}>
                  <T v="heading">{it.name}</T>
                  <T v="caption" tone="ink3">
                    {[it.cadence, it.on && it.next ? `next ${until(it.next)}` : !it.on ? 'paused' : '', it.last ? `last ${ago(it.last)}` : ''].filter(Boolean).join(' · ')}
                  </T>
                  {it.summary ? <T v="callout" tone="ink2" numberOfLines={3}>{it.summary}</T> : null}
                </View>
                <Switch value={it.on} trackColor={{ true: t.ember }} onValueChange={(v) => toggle(it, v)} />
              </View>
            </Press>
          ))}
        </Card>
      ) : loaded ? (
        <Empty title={problem ? "Couldn't load this" : 'Nothing yet'} body={problem || 'Ask her to watch a price, an inbox, a page or anything else that changes.'} />
      ) : null}
      <Button label="Ask her to watch something" onPress={() => router.push({ pathname: '/chat/[id]', params: { id: 'new' } })} />
      {items.length ? <T v="caption" tone="ink3" style={{ textAlign: 'center' }}>Hold one to stop it for good.</T> : null}
    </ScrollView>
  );
}
