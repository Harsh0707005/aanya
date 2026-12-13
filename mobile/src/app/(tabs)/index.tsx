import { useFocusEffect, useRouter } from 'expo-router';
import { useCallback, useState } from 'react';
import { RefreshControl, ScrollView, View } from 'react-native';
import Animated, { FadeIn, FadeInDown, useReducedMotion } from 'react-native-reanimated';
import { QuestionCard, toQuestion, type Question } from '@/components/QuestionCard';
import { Icon } from '@/components/Icon';
import { RowsSkeleton } from '@/components/Skeleton';
import { Spark } from '@/components/Spark';
import { Card, Press, T, useTopPad } from '@/components/ui';
import { api } from '@/lib/api';
import { prefetch } from '@/lib/chatData';
import { firstName, useAuth } from '@/lib/auth';
import { ago, greeting } from '@/lib/time';
import { radius, space, useTheme } from '@/theme';

type Note = { id: number; title: string; message?: string | null; topic: string | null; created_at: string; status?: string };
type Convo = { id: string; title: string; updated_at: string; source?: string };

export default function Today() {
  const t = useTheme();
  const topPad = useTopPad();
  const router = useRouter();
  const reduced = useReducedMotion();
  const { user } = useAuth();
  const [notes, setNotes] = useState<Note[]>([]);
  const [noteChat, setNoteChat] = useState<string | null>(null);
  const [ideas, setIdeas] = useState<string[]>([]);
  const [questions, setQuestions] = useState<Question[]>([]);
  const [recent, setRecent] = useState<Convo[]>([]);
  const [loaded, setLoaded] = useState(false);
  const [refreshing, setRefreshing] = useState(false);

  const load = useCallback(async () => {
    const [init, sugg, inputs, convos] = await Promise.allSettled([
      api('/initiative'),
      api('/suggestions'),
      api('/inputs'),
      api('/conversations?limit=4'),
    ]);
    if (init.status === 'fulfilled') {
      setNotes(((init.value.recent || []) as Note[]).filter((n) => n.status === 'delivered').slice(0, 3));
      setNoteChat(init.value.conversation_id || null);
    }
    if (sugg.status === 'fulfilled') setIdeas(((sugg.value.suggestions || []) as any[]).map((s) => String(s.text || '')).filter(Boolean).slice(0, 4));
    if (inputs.status === 'fulfilled') setQuestions(((inputs.value.inputs || []) as any[]).map(toQuestion));
    if (convos.status === 'fulfilled') setRecent(((convos.value.conversations || []) as Convo[]).filter((c) => c.source !== 'initiative').slice(0, 3));
    setLoaded(true);
  }, []);

  useFocusEffect(
    useCallback(() => {
      load();
    }, [load]),
  );

  const enter = (i: number) => (reduced ? FadeIn.duration(180) : FadeInDown.duration(380).delay(i * 50));
  const name = firstName(user);

  return (
    <ScrollView
      style={{ flex: 1, backgroundColor: t.bg }}
      contentInsetAdjustmentBehavior="automatic"
      refreshControl={<RefreshControl refreshing={refreshing} tintColor={t.ink3} onRefresh={async () => { setRefreshing(true); await load(); setRefreshing(false); }} />}
      contentContainerStyle={{ paddingTop: topPad, paddingHorizontal: space.gutter, paddingBottom: 48, gap: space.xxl }}>
      <View style={{ gap: space.xl }}>
        <View style={{ gap: space.md }}>
          <Spark size={26} />
          <T v="display" accessibilityRole="header">
            {greeting()}
            {name ? `,\n${name}.` : '.'}
          </T>
        </View>
        <Press haptic="light" onPress={() => router.push('/chat/new')} accessibilityRole="button" accessibilityLabel="Ask aanya" style={{ height: 56, borderRadius: radius.xl, backgroundColor: t.surface, borderWidth: 1, borderColor: t.line, paddingHorizontal: space.xl, flexDirection: 'row', alignItems: 'center', justifyContent: 'space-between' }}>
          <T tone="ink3">Ask aanya anything</T>
          <View style={{ width: 34, height: 34, borderRadius: 17, backgroundColor: t.ember, alignItems: 'center', justifyContent: 'center' }}>
            <Icon name="up" color={t.onEmber} size={18} weight={2.4} />
          </View>
        </Press>
      </View>

      {!loaded ? <RowsSkeleton rows={4} inset={0} /> : null}

      {questions.length ? (
        <Animated.View entering={enter(0)} style={{ gap: space.md }}>
          {questions.map((q) => (
            <QuestionCard key={q.id} q={q} onDone={load} />
          ))}
        </Animated.View>
      ) : null}

      {notes.length ? (
        <Animated.View entering={enter(1)} style={{ gap: space.md }}>
          <View style={{ gap: 2 }}>
            <T v="title">She looked into this</T>
            <T v="callout" tone="ink3">
              Things aanya checked for you without being asked.
            </T>
          </View>
          {notes.map((n) => (
            <Press key={n.id} onPressIn={() => noteChat && prefetch(noteChat)} onPress={() => noteChat && router.push({ pathname: '/chat/[id]', params: { id: noteChat, title: 'From aanya' } })}>
              <Card style={{ padding: space.lg, gap: space.sm }}>
                <View style={{ flexDirection: 'row', alignItems: 'center', gap: 6 }}>
                  <Spark size={12} />
                  <T v="caption" tone="ember" style={{ fontWeight: '600', flex: 1 }} numberOfLines={1}>
                    {n.message ? n.topic || n.title : n.topic || 'For you'}
                  </T>
                  <T v="caption" tone="ink3">
                    {ago(n.created_at)}
                  </T>
                </View>
                <T v="callout" tone="ink" numberOfLines={5}>
                  {(n.message || n.title || '').replace(/[*_`#]/g, '')}
                </T>
              </Card>
            </Press>
          ))}
        </Animated.View>
      ) : null}

      {ideas.length ? (
        <Animated.View entering={enter(2)} style={{ gap: space.md }}>
          <T v="title">{notes.length ? 'Or start here' : 'Start here'}</T>
          <Card>
            {ideas.map((text, i) => (
              <Press key={text} dim onPress={() => router.push({ pathname: '/chat/[id]', params: { id: 'new', q: text } })}>
                <View style={{ paddingVertical: 14, paddingHorizontal: space.lg, borderTopWidth: i ? 1 : 0, borderColor: t.line, flexDirection: 'row', gap: space.md, alignItems: 'center' }}>
                  <T v="callout" style={{ flex: 1 }}>{text}</T>
                  <Icon name="chevron" color={t.ink3} size={16} />
                </View>
              </Press>
            ))}
          </Card>
        </Animated.View>
      ) : null}

      {recent.length ? (
        <Animated.View entering={enter(3)} style={{ gap: space.md }}>
          <T v="title">Pick up where you left off</T>
          <Card>
            {recent.map((c, i) => (
              <Press key={c.id} dim onPressIn={() => prefetch(c.id)} onPress={() => router.push({ pathname: '/chat/[id]', params: { id: c.id, title: c.title } })}>
                <View style={{ paddingVertical: 14, paddingHorizontal: space.lg, borderTopWidth: i ? 1 : 0, borderColor: t.line, gap: 2 }}>
                  <T v="callout" numberOfLines={1}>{c.title}</T>
                  <T v="caption" tone="ink3">{ago(c.updated_at)}</T>
                </View>
              </Press>
            ))}
          </Card>
        </Animated.View>
      ) : null}

      {loaded && !notes.length && !ideas.length && !recent.length ? (
        <T v="callout" tone="ink3">
          Nothing waiting for you. Ask her something and she will start keeping track.
        </T>
      ) : null}
    </ScrollView>
  );
}
