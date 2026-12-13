import * as Haptics from 'expo-haptics';
import { useFocusEffect, useRouter } from 'expo-router';
import { useCallback, useState } from 'react';
import { Alert, ScrollView, Switch, TextInput, View } from 'react-native';
import { RowsSkeleton } from '@/components/Skeleton';
import { Card, Empty, Press, T, useTopPad } from '@/components/ui';
import { api, plainError } from '@/lib/api';
import { ago } from '@/lib/time';
import { EASE_OUT, radius, space, useTheme } from '@/theme';

type Item = { id: number; text: string; created_at: string; source?: { label?: string } | null };
type Interest = { id: number; topic: string; detail?: string; strength: number; fading?: boolean; times_acted: number };
type Tab = { key: string; label: string; count?: number };

const HER = 'radar';

function howOften(strength: number, fading?: boolean) {
  if (fading) return 'Fading. She will let it go soon';
  if (strength >= 0.6) return 'On your mind a lot lately';
  if (strength >= 0.3) return 'Comes up now and then';
  return 'Fading. She will let it go soon';
}

export default function Memory() {
  const t = useTheme();
  const topPad = useTopPad();
  const router = useRouter();
  const [tabs, setTabs] = useState<Tab[]>([]);
  const [tab, setTab] = useState('about');
  const [items, setItems] = useState<Item[]>([]);
  const [interests, setInterests] = useState<Interest[]>([]);
  const [looking, setLooking] = useState(true);
  const [available, setAvailable] = useState(true);
  const [topic, setTopic] = useState('');
  const [loaded, setLoaded] = useState(false);
  const [problem, setProblem] = useState('');

  const load = useCallback(async (which: string) => {
    try {
      const head = await api('/memory');
      const list: Tab[] = (head.sections || []).map((s: any) => ({ key: s.key, label: s.label, count: s.count }));
      if (head.needs_review) list.unshift({ key: 'review', label: 'Needs a look', count: head.needs_review });
      list.push({ key: HER, label: 'Looking out for' });
      setTabs(list);
      if (which === HER) {
        const r = await api('/initiative');
        setInterests(r.interests || []);
        setLooking(!!r.enabled);
        setAvailable(r.available !== false);
      } else {
        const r = await api(`/memory/items?section=${which}&limit=60`);
        setItems(r.items || []);
      }
      setProblem('');
    } catch (e) {
      setProblem(plainError(e));
    } finally {
      setLoaded(true);
    }
  }, []);

  useFocusEffect(
    useCallback(() => {
      load(tab);
    }, [load, tab]),
  );

  async function addInterest() {
    const text = topic.trim();
    if (!text) return;
    setTopic('');
    try {
      await api('/initiative/interests', { body: { topic: text } });
      Haptics.selectionAsync().catch(() => {});
      load(HER);
    } catch (e) {
      setProblem(plainError(e));
    }
  }

  function dropInterest(i: Interest) {
    Alert.alert('Stop looking out for this?', i.topic, [
      { text: 'Cancel', style: 'cancel' },
      {
        text: 'Stop',
        style: 'destructive',
        onPress: async () => {
          setInterests((x) => x.filter((y) => y.id !== i.id));
          try {
            await api(`/initiative/interests/${i.id}`, { method: 'DELETE' });
          } catch {
            load(HER);
          }
        },
      },
    ]);
  }

  return (
    <ScrollView style={{ flex: 1, backgroundColor: t.bg }} contentInsetAdjustmentBehavior="automatic" automaticallyAdjustKeyboardInsets keyboardShouldPersistTaps="handled" contentContainerStyle={{ paddingTop: topPad, paddingBottom: 48, gap: space.xl }}>
      <View style={{ paddingHorizontal: space.gutter, gap: 6 }}>
        <T v="display" accessibilityRole="header">Memory</T>
        <T tone="ink2">What aanya knows about you. Fix anything she got wrong.</T>
      </View>

      <ScrollView horizontal showsHorizontalScrollIndicator={false} contentContainerStyle={{ paddingHorizontal: space.gutter, gap: 8 }}>
        {tabs.map((x) => {
          const on = x.key === tab;
          return (
            <Press key={x.key} haptic="select" onPress={() => { setLoaded(false); setTab(x.key); }} accessibilityRole="tab" accessibilityState={{ selected: on }}
              style={{ height: 38, paddingHorizontal: 14, borderRadius: radius.pill, justifyContent: 'center', backgroundColor: on ? t.ink : t.surface, borderWidth: 1, borderColor: on ? t.ink : t.line,
                transitionProperty: ['backgroundColor'], transitionDuration: 160, transitionTimingFunction: EASE_OUT } as any}>
              <T v="callout" style={{ color: on ? t.bg : t.ink2, fontWeight: on ? '600' : '400' }}>
                {x.label}
                {x.key === 'review' && x.count ? `  ${x.count}` : ''}
              </T>
            </Press>
          );
        })}
      </ScrollView>

      {problem ? (
        <T v="callout" tone="ink3" style={{ paddingHorizontal: space.gutter }}>{problem}</T>
      ) : null}

      {tab === HER ? (
        <View style={{ paddingHorizontal: space.gutter, gap: space.lg }}>
          <Card style={{ padding: space.lg, flexDirection: 'row', alignItems: 'center', gap: space.md }}>
            <View style={{ flex: 1, gap: 2 }}>
              <T v="heading">Let her look into things</T>
              <T v="caption" tone="ink3">
                She notices what you care about and checks on it on her own. She only looks things up. She never sends, books or buys.
              </T>
            </View>
            <Switch
              value={looking}
              disabled={!available}
              trackColor={{ true: t.ember }}
              onValueChange={async (v) => {
                setLooking(v);
                Haptics.selectionAsync().catch(() => {});
                try {
                  await api('/initiative', { method: 'PATCH', body: { enabled: v } });
                } catch {
                  setLooking(!v);
                }
              }}
            />
          </Card>
          <View style={{ flexDirection: 'row', gap: 8 }}>
            <TextInput value={topic} onChangeText={setTopic} onSubmitEditing={addInterest} returnKeyType="done" placeholder="Something to keep an eye out for" placeholderTextColor={t.ink3}
              style={{ flex: 1, height: 48, borderRadius: radius.md, backgroundColor: t.surface, borderWidth: 1, borderColor: t.line, paddingHorizontal: space.lg, fontSize: 16, color: t.ink }} />
            {topic.trim() ? (
              <Press haptic="light" onPress={addInterest} style={{ height: 48, paddingHorizontal: 18, borderRadius: radius.md, backgroundColor: t.ink, justifyContent: 'center' }}>
                <T v="callout" style={{ color: t.bg, fontWeight: '600' }}>Add</T>
              </Press>
            ) : null}
          </View>
          {interests.length ? (
            <Card>
              {interests.map((i, n) => (
                <Press key={i.id} dim onPress={() => dropInterest(i)} accessibilityHint="Opens the choice to stop">
                  <View style={{ padding: space.lg, gap: 3, borderTopWidth: n ? 1 : 0, borderColor: t.line }}>
                    <T v="heading">{i.topic}</T>
                    {i.detail ? <T v="callout" tone="ink2">{i.detail}</T> : null}
                    <T v="caption" tone="ink3">
                      {howOften(i.strength, i.fading)}
                      {i.times_acted ? ` · looked into ${i.times_acted} time${i.times_acted === 1 ? '' : 's'}` : ''}
                    </T>
                  </View>
                </Press>
              ))}
            </Card>
          ) : loaded ? (
            <Empty title="Nothing yet" body="As you ask for things, she works out what you care about and lists it here." />
          ) : null}
        </View>
      ) : items.length ? (
        <View style={{ paddingHorizontal: space.gutter }}>
          <Card>
            {items.map((m, n) => (
              <Press key={m.id} dim onPress={() => router.push({ pathname: '/edit-memory', params: { id: String(m.id), text: m.text, review: tab === 'review' ? '1' : '' } })}>
                <View style={{ padding: space.lg, gap: 4, borderTopWidth: n ? 1 : 0, borderColor: t.line }}>
                  <T v="callout">{m.text}</T>
                  <T v="caption" tone="ink3">
                    {[m.source?.label, ago(m.created_at)].filter(Boolean).join(' · ')}
                  </T>
                </View>
              </Press>
            ))}
          </Card>
        </View>
      ) : !loaded ? (
        <RowsSkeleton rows={5} />
      ) : !problem ? (
        <Empty title="Nothing here yet" body="She fills this in as you talk. You can always tell her something to remember." />
      ) : null}
    </ScrollView>
  );
}
