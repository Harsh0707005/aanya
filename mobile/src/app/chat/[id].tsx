import * as Haptics from 'expo-haptics';
import { Image } from 'expo-image';
import { useLocalSearchParams, useNavigation } from 'expo-router';
import { useCallback, useEffect, useRef, useState } from 'react';
import { AppState, FlatList, View } from 'react-native';
import Animated, { FadeIn, FadeInDown, useReducedMotion } from 'react-native-reanimated';
import { useSafeAreaInsets } from 'react-native-safe-area-context';
import { Composer } from '@/components/Composer';
import { KeyboardLift, useKeyboardOpen } from '@/components/KeyboardLift';
import { Markdown } from '@/components/Markdown';
import { QuestionCard, toQuestion, type Question } from '@/components/QuestionCard';
import { Spark } from '@/components/Spark';
import { T } from '@/components/ui';
import { API_URL, api, authHeaders, plainError, type Upload } from '@/lib/api';
import { askStream } from '@/lib/stream';
import { radius, space, useTheme } from '@/theme';

type Msg = {
  key: string;
  who: 'you' | 'aanya';
  text: string;
  images?: string[];
  fresh?: boolean; // arrived in this session: gets an entrance
  problem?: boolean;
};

// What the person sees while she works. No steps, tools or task names: only
// that she is on it, and for how long it has been.
function waitingLine(seconds: number, background: boolean) {
  if (background) return 'Still working on this. The answer will appear here.';
  if (seconds < 4) return 'Thinking';
  if (seconds < 14) return 'Working on it';
  if (seconds < 40) return 'Still on it';
  return 'This one takes a little longer';
}

const DONE = new Set(['done', 'failed', 'cancelled', 'interrupted']);

function imageIds(list: any[] | null | undefined) {
  return (list || []).filter((a) => String(a?.content_type || '').startsWith('image/') && a?.id).map((a) => String(a.id));
}

export default function Chat() {
  const t = useTheme();
  const insets = useSafeAreaInsets();
  const nav = useNavigation();
  const reduced = useReducedMotion();
  const keyboardOpen = useKeyboardOpen();
  const params = useLocalSearchParams<{ id: string; q?: string; title?: string }>();
  const [cid, setCid] = useState<string | null>(params.id && params.id !== 'new' ? String(params.id) : null);
  const [msgs, setMsgs] = useState<Msg[]>([]);
  const [busy, setBusy] = useState(false);
  const [background, setBackground] = useState(0);
  const [seconds, setSeconds] = useState(0);
  const [questions, setQuestions] = useState<Question[]>([]);
  // Work started on an earlier visit that is still going on the server.
  const [remote, setRemote] = useState(false);
  const [loading, setLoading] = useState(!!cid);
  const abort = useRef<AbortController | null>(null);
  const started = useRef(false);
  const seq = useRef(0);
  const key = () => `m${Date.now()}-${seq.current++}`;

  useEffect(() => {
    nav.setOptions({ title: params.title && params.title !== 'New chat' ? String(params.title) : '' });
  }, [nav, params.title]);

  const loadQuestions = useCallback(async (id: string | null) => {
    if (!id) return;
    try {
      const res = await api(`/inputs?conversation_id=${encodeURIComponent(id)}`);
      setQuestions(((res.inputs || []) as any[]).map(toQuestion));
    } catch {}
  }, []);

  // Reads the saved conversation. Also tells us whether she is still working
  // on something from an earlier visit, so the chat can wait for it.
  const loadHistory = useCallback(async (id: string, quiet = false) => {
    try {
      const res = await api(`/conversations/${id}/messages?include_pending=true`);
      const out: Msg[] = [];
      let working = !!res.processing;
      const recent = Date.now() - 3 * 3600 * 1000;
      for (const m of (res.messages || []) as any[]) {
        const q = String(m.query || '').trim();
        if (q) out.push({ key: `q${m.id}`, who: 'you', text: q, images: imageIds(m.user_attachments) });
        if (m.pending) {
          working = true;
          continue;
        }
        const a = String(m.response || '').trim();
        if (a) out.push({ key: `a${m.id}`, who: 'aanya', text: a, images: imageIds(m.attachments) });
        let o = String(m.outcome || '').trim();
        const failed = /^Task failed/i.test(o) || /interrupted before it finished/i.test(o);
        if (failed) o = "I couldn't finish that one. Tell me if you want me to try again.";
        if (o && o !== a) out.push({ key: `o${m.id}`, who: 'aanya', text: o, problem: failed });
        const open = ((m.tasks || []) as any[]).some((t) => !DONE.has(String(t.status)));
        if (open && !o && new Date(m.created_at || 0).getTime() > recent) working = true;
        if (m.interrupted) out.push({ key: `i${m.id}`, who: 'aanya', text: "I didn't get to answer this one. Send it again and I will.", problem: true });
      }
      setMsgs((cur) => {
        if (!quiet) return out;
        const had = new Set(cur.map((x) => x.key));
        // Only a result that was not here before counts as arriving; the rest
        // is the same conversation under its saved ids.
        const isNew = (x: Msg) => x.key.startsWith('o') && !had.has(x.key) && !cur.some((c) => c.who === 'aanya' && c.text === x.text);
        if (out.some(isNew)) Haptics.notificationAsync(Haptics.NotificationFeedbackType.Success).catch(() => {});
        return out.map((x) => (isNew(x) ? { ...x, fresh: true } : x));
      });
      setRemote(working);
    } catch (e) {
      if (!quiet) setMsgs([{ key: 'err', who: 'aanya', text: plainError(e), problem: true }]);
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    if (cid && !started.current) {
      loadHistory(cid);
      loadQuestions(cid);
    }
    return () => abort.current?.abort();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  useEffect(() => {
    if (!busy && !background && !remote) return;
    setSeconds(0);
    const timer = setInterval(() => setSeconds((s) => s + 1), 1000);
    return () => clearInterval(timer);
  }, [busy, background, remote]);

  // Came back to a chat where she is still working: keep checking until the
  // result is saved, then show it. Also check again when the app is reopened.
  useEffect(() => {
    if (!cid || busy || background > 0) return;
    const sub = AppState.addEventListener('change', (state) => {
      if (state === 'active') loadHistory(cid, true);
    });
    if (!remote) return () => sub.remove();
    const timer = setInterval(() => {
      loadHistory(cid, true);
      loadQuestions(cid);
    }, 4000);
    return () => {
      sub.remove();
      clearInterval(timer);
    };
  }, [cid, remote, busy, background, loadHistory, loadQuestions]);

  // While something is running in the background she may need a decision.
  useEffect(() => {
    if (!background || !cid) return;
    const timer = setInterval(() => loadQuestions(cid), 7000);
    return () => clearInterval(timer);
  }, [background, cid, loadQuestions]);

  const send = useCallback(
    async (text: string, files: Upload[]) => {
      started.current = true;
      const mine: Msg = { key: key(), who: 'you', text, fresh: true };
      const replyKey = key();
      setMsgs((m) => [...m, mine]);
      setBusy(true);
      let id = cid;
      let partial = '';
      let frame: any = null;
      const paint = (final?: Partial<Msg>) => {
        const body = partial;
        setMsgs((m) => {
          const at = m.findIndex((x) => x.key === replyKey);
          const next: Msg = { key: replyKey, who: 'aanya', text: body, fresh: true, ...final };
          if (at < 0) return body || final ? [...m, next] : m;
          const copy = m.slice();
          copy[at] = { ...copy[at], ...next };
          return copy;
        });
      };
      try {
        if (!id) {
          const made = await api('/conversations', { body: { title: text.slice(0, 60) || 'New chat' } });
          id = String(made.id);
          setCid(id);
        }
        const controller = new AbortController();
        abort.current = controller;
        let answered = false;
        let sawTask = false;
        await askStream(
          { text, conversation_id: id!, attachments: files },
          (e) => {
            if (e.type === 'reply_start') {
              partial = '';
            } else if (e.type === 'reply_delta') {
              partial += e.text || '';
              if (!frame) frame = requestAnimationFrame(() => { frame = null; paint(); });
            } else if (e.type === 'answer') {
              answered = true;
              partial = String(e.answer || '');
              paint({ images: imageIds(e.attachments) });
              setBusy(false);
              Haptics.selectionAsync().catch(() => {});
              loadQuestions(id);
            } else if (e.type === 'task') {
              sawTask = true;
              if (e.status === 'started' || e.status === 'queued') setBackground((n) => n + (e.status === 'started' ? 1 : 0));
              if (e.status === 'done' || e.status === 'failed' || e.status === 'cancelled') {
                setBackground((n) => Math.max(0, n - 1));
                const result = e.status === 'done' ? String(e.result || '').trim() : e.status === 'failed' ? "I couldn't finish that one. Tell me if you want me to try again." : '';
                if (result) {
                  setMsgs((m) => [...m, { key: key(), who: 'aanya', text: result, fresh: true, images: imageIds((e as any).attachments), problem: e.status === 'failed' }]);
                  Haptics.notificationAsync(e.status === 'done' ? Haptics.NotificationFeedbackType.Success : Haptics.NotificationFeedbackType.Warning).catch(() => {});
                }
                loadQuestions(id);
              }
            } else if (e.type === 'error') {
              answered = true;
              partial = e.kind === 'provider' && e.error ? String(e.error) : "Something went wrong on my side. Try that again.";
              paint({ problem: true });
            }
          },
          controller.signal,
        );
        if (sawTask) loadHistory(id!, true);
        if (!answered && !partial) {
          partial = 'The connection dropped before I could answer. Send it again?';
          paint({ problem: true });
        }
      } catch (e: any) {
        if (e?.name !== 'AbortError') {
          partial = plainError(e);
          paint({ problem: true });
        }
      } finally {
        setBusy(false);
        setBackground(0);
      }
    },
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [cid, loadQuestions, loadHistory],
  );

  // A suggestion tapped on the home screen arrives as ?q= and is sent at once.
  useEffect(() => {
    if (params.q && !started.current) send(String(params.q), []);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  const waiting = busy || background > 0 || remote;
  const data = msgs.slice().reverse();

  return (
    <KeyboardLift header style={{ backgroundColor: t.bg }}>
      <FlatList
        inverted
        data={data}
        keyExtractor={(m) => m.key}
        keyboardDismissMode="interactive"
        keyboardShouldPersistTaps="handled"
        contentContainerStyle={{ paddingHorizontal: space.gutter, paddingVertical: space.lg, gap: space.xl, flexGrow: 1, justifyContent: 'flex-end' }}
        ListHeaderComponent={
          <View style={{ gap: space.md }}>
            {questions.map((q) => (
              <QuestionCard key={q.id} q={q} onDone={() => loadQuestions(cid)} />
            ))}
            {waiting ? (
              <Animated.View entering={FadeIn.duration(200)} style={{ flexDirection: 'row', alignItems: 'center', gap: 10, paddingVertical: 4 }} accessibilityLiveRegion="polite">
                <Spark size={18} live />
                <T v="callout" tone="ink3">
                  {waitingLine(seconds, !busy && (background > 0 || remote))}
                </T>
              </Animated.View>
            ) : null}
          </View>
        }
        ListEmptyComponent={
          loading ? undefined : (
            <View style={{ alignItems: 'center', gap: space.md, paddingVertical: 80, transform: [{ scaleY: -1 }] }}>
              <Spark size={34} />
              <T v="title" style={{ textAlign: 'center' }}>What can I do for you?</T>
              <T v="callout" tone="ink3" style={{ textAlign: 'center', maxWidth: 280 }}>
                Ask a question, hand me a task, or tell me what to keep an eye on.
              </T>
            </View>
          )
        }
        renderItem={({ item }) => {
          const enter = item.fresh ? (reduced ? FadeIn.duration(160) : FadeInDown.duration(260)) : undefined;
          const images = (item.images || []).map((id) => (
            <Image key={id} source={{ uri: `${API_URL}/files/${id}`, headers: authHeaders() }} contentFit="cover" transition={160} style={{ width: 220, height: 220, borderRadius: radius.md, backgroundColor: t.sunken }} />
          ));
          if (item.who === 'you') {
            return (
              <Animated.View entering={enter} style={{ alignSelf: 'flex-end', maxWidth: '86%', gap: 6, alignItems: 'flex-end' }}>
                {images}
                {item.text ? (
                  <View style={{ backgroundColor: t.bubble, borderRadius: 22, borderBottomRightRadius: 8, paddingHorizontal: 16, paddingVertical: 10 }}>
                    <T selectable>{item.text}</T>
                  </View>
                ) : null}
              </Animated.View>
            );
          }
          return (
            <Animated.View entering={enter} style={{ gap: space.md }}>
              <Markdown text={item.text} color={item.problem ? t.ink2 : undefined} />
              {images.length ? <View style={{ flexDirection: 'row', flexWrap: 'wrap', gap: 8 }}>{images}</View> : null}
            </Animated.View>
          );
        }}
      />
      <View style={{ paddingBottom: keyboardOpen ? 2 : insets.bottom ? insets.bottom - 6 : 6 }}>
        <Composer onSend={send} busy={busy} autoFocus={!cid && !params.q} />
      </View>
    </KeyboardLift>
  );
}
