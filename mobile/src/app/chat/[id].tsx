import * as Haptics from 'expo-haptics';
import { Image } from 'expo-image';
import { useLocalSearchParams, useNavigation } from 'expo-router';
import { memo, useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { AppState, FlatList, Platform, View } from 'react-native';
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
  sid?: number; // the saved message this came from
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
const PAGE = 30;

// The last page of each chat opened this session. Reopening a chat draws from
// here at once and then checks the server quietly, so there is no blank wait.
const seen = new Map<string, { msgs: Msg[]; hasOlder: boolean }>();

// Is a helper she started for this conversation still going? Asked of the
// server's own list of running work, which is right even when the saved
// conversation has not caught up (the app was closed mid-reply).
async function stillRunning(conversationId: string) {
  try {
    const res = await api('/tasks');
    return ((res.tasks || []) as any[]).some((t) => String(t.conversation_id || '') === conversationId && (t.status === 'running' || t.status === 'queued'));
  } catch {
    return false;
  }
}

// Saved messages -> what the chat draws. Pure, so paging and refreshing share it.
function toMsgs(messages: any[], processing: boolean) {
  const out: Msg[] = [];
  let working = processing;
  const recent = Date.now() - 3 * 3600 * 1000;
  for (const m of messages) {
    const sid = typeof m.id === 'number' ? m.id : undefined;
    const q = String(m.query || '').trim();
    if (q) out.push({ key: `q${m.id}`, sid, who: 'you', text: q, images: imageIds(m.user_attachments) });
    if (m.pending) {
      working = true;
      continue;
    }
    const a = String(m.response || '').trim();
    if (a) out.push({ key: `a${m.id}`, sid, who: 'aanya', text: a, images: imageIds(m.attachments) });
    let o = String(m.outcome || '').trim();
    const failed = /^Task failed/i.test(o) || /interrupted before it finished/i.test(o);
    if (failed) o = "I couldn't finish that one. Tell me if you want me to try again.";
    if (o && o !== a) out.push({ key: `o${m.id}`, sid, who: 'aanya', text: o, problem: failed });
    const open = ((m.tasks || []) as any[]).some((t) => !DONE.has(String(t.status)));
    if (open && !o && new Date(m.created_at || 0).getTime() > recent) working = true;
    if (m.interrupted) out.push({ key: `i${m.id}`, sid, who: 'aanya', text: "I didn't get to answer this one. Send it again and I will.", problem: true });
  }
  return { out, working };
}

function imageIds(list: any[] | null | undefined) {
  return (list || []).filter((a) => String(a?.content_type || '').startsWith('image/') && a?.id).map((a) => String(a.id));
}

// One message. Memoised on the message object: while a reply streams in, only
// the row being written is drawn again, however long the chat is.
const Bubble = memo(function Bubble({ item }: { item: Msg }) {
  const t = useTheme();
  const reduced = useReducedMotion();
  const enter = item.fresh ? (reduced ? FadeIn.duration(160) : FadeInDown.duration(260)) : undefined;
  const images = (item.images || []).map((id) => (
    <Image key={id} source={{ uri: `${API_URL}/files/${id}`, headers: authHeaders() }} contentFit="cover" transition={160} recyclingKey={id} style={{ width: 220, height: 220, borderRadius: radius.md, backgroundColor: t.sunken }} />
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
});

export default function Chat() {
  const t = useTheme();
  const insets = useSafeAreaInsets();
  const nav = useNavigation();
  const reduced = useReducedMotion();
  const keyboardOpen = useKeyboardOpen();
  const params = useLocalSearchParams<{ id: string; q?: string; title?: string }>();
  const [cid, setCid] = useState<string | null>(params.id && params.id !== 'new' ? String(params.id) : null);
  const cached = params.id && params.id !== 'new' ? seen.get(String(params.id)) : undefined;
  const [msgs, setMsgs] = useState<Msg[]>(cached?.msgs ?? []);
  // Earlier pages, loaded as the person scrolls up.
  const [head, setHead] = useState<Msg[]>([]);
  const [hasOlder, setHasOlder] = useState(cached?.hasOlder ?? false);
  const loadingOlder = useRef(false);
  const [busy, setBusy] = useState(false);
  const [background, setBackground] = useState(0);
  const [seconds, setSeconds] = useState(0);
  const [questions, setQuestions] = useState<Question[]>([]);
  // Work started on an earlier visit that is still going on the server.
  const [remote, setRemote] = useState(false);
  const [loading, setLoading] = useState(!!cid && !cached);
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

  // Reads the newest page of the saved conversation. Also tells us whether she
  // is still working on something from an earlier visit.
  const loadHistory = useCallback(async (id: string, quiet = false) => {
    try {
      const [res, running] = await Promise.all([api(`/conversations/${id}/messages?include_pending=true&limit=${PAGE}&lean=true`), stillRunning(id)]);
      const parsed = toMsgs(res.messages || [], !!res.processing);
      const out = parsed.out;
      const working = parsed.working || running;
      if (!quiet) setHasOlder(!!res.has_more);
      seen.set(id, { msgs: out.map((m) => ({ ...m, fresh: false })), hasOlder: !!res.has_more });
      setMsgs((cur) => {
        if (!quiet) return out;
        const prev = new Map(cur.map((x) => [x.key, x]));
        const had = prev;
        // Only a result that was not here before counts as arriving; the rest
        // is the same conversation under its saved ids.
        const isNew = (x: Msg) => x.key.startsWith('o') && !had.has(x.key) && !cur.some((c) => c.who === 'aanya' && c.text === x.text);
        if (out.some(isNew)) Haptics.notificationAsync(Haptics.NotificationFeedbackType.Success).catch(() => {});
        // Keep the same object for a message that has not changed, so its row
        // is not drawn again on every check.
        return out.map((x) => {
          if (isNew(x)) return { ...x, fresh: true };
          const old = prev.get(x.key);
          return old && old.text === x.text ? old : x;
        });
      });
      setRemote(working);
    } catch (e) {
      if (!quiet) setMsgs([{ key: 'err', who: 'aanya', text: plainError(e), problem: true }]);
    } finally {
      setLoading(false);
    }
  }, []);

  const loadOlder = useCallback(async () => {
    if (!cid || !hasOlder || loadingOlder.current) return;
    const ids = [...head, ...msgs].map((m) => m.sid).filter((n): n is number => typeof n === 'number');
    if (!ids.length) return;
    loadingOlder.current = true;
    try {
      const res = await api(`/conversations/${cid}/messages?limit=${PAGE}&lean=true&before=${Math.min(...ids)}`);
      const { out } = toMsgs(res.messages || [], false);
      setHead((h) => [...out, ...h]);
      setHasOlder(!!res.has_more);
    } catch {
      // Scrolling up again retries.
    } finally {
      loadingOlder.current = false;
    }
  }, [cid, hasOlder, head, msgs]);

  useEffect(() => {
    if (cid && !started.current) {
      loadHistory(cid, !!cached);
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
        // Work from this or an earlier message may still be going after the
        // reply ends; if so the chat keeps waiting for it.
        if (id) stillRunning(id).then((on) => on && setRemote(true));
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
  const data = useMemo(() => [...head, ...msgs].reverse(), [head, msgs]);
  const renderItem = useCallback(({ item }: { item: Msg }) => <Bubble item={item} />, []);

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
        renderItem={renderItem}
        initialNumToRender={10}
        maxToRenderPerBatch={6}
        updateCellsBatchingPeriod={40}
        windowSize={9}
        removeClippedSubviews={Platform.OS === 'android'}
        onEndReached={loadOlder}
        onEndReachedThreshold={0.6}
        ListFooterComponent={hasOlder ? <View style={{ alignItems: 'center', paddingVertical: space.md }}><Spark size={14} live /></View> : undefined}
      />
      <View style={{ paddingBottom: keyboardOpen ? 2 : insets.bottom ? insets.bottom - 6 : 6 }}>
        <Composer onSend={send} busy={busy} autoFocus={!cid && !params.q} />
      </View>
    </KeyboardLift>
  );
}
