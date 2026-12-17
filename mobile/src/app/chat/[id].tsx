import * as Clipboard from 'expo-clipboard';
import * as Haptics from 'expo-haptics';
import { Image } from 'expo-image';
import { useLocalSearchParams, useNavigation, useRouter } from 'expo-router';
import { memo, useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { AppState, FlatList, Platform, Pressable, View, type GestureResponderEvent } from 'react-native';
import Animated, { FadeIn, FadeInDown, useReducedMotion } from 'react-native-reanimated';
import { useSafeAreaInsets } from 'react-native-safe-area-context';
import { Attachments } from '@/components/Attachments';
import { Composer, type ComposerHandle } from '@/components/Composer';
import { Intake } from '@/lib/intake';
import { Icon } from '@/components/Icon';
import { AppLogo, ConnectCard } from '@/components/ConnectCard';
import { SourcesPill } from '@/components/Sources';
import { KeyboardLift, useKeyboardOpen } from '@/components/KeyboardLift';
import { Markdown } from '@/components/Markdown';
import { MessageMenu, type MenuAction, type MenuAt } from '@/components/MessageMenu';
import { QuestionCard, toQuestion, type Question } from '@/components/QuestionCard';
import { ChatSkeleton } from '@/components/Skeleton';
import { Spark } from '@/components/Spark';
import { T } from '@/components/ui';
import { API_URL, api, authHeaders, plainError, type Upload } from '@/lib/api';
import { fetchPage, toAtts, PAGE, seen, stillRunning, toMsgs, type Msg } from '@/lib/chatData';
import { parseConnectLine, parseUseLine, type AppUse, type ConnectRequest } from '@/lib/apps';
import { splitSources } from '@/lib/sources';
import { askStream } from '@/lib/stream';
import { createWriter } from '@/lib/writer';
import { radius, space, useTheme } from '@/theme';

// What the person sees while she works. No steps, tools or task names: only
// that she is on it, and for how long it has been.
function waitingLine(seconds: number, background: boolean) {
  if (background) return 'Still working on this. The answer will appear here.';
  if (seconds < 4) return 'Thinking';
  if (seconds < 14) return 'Working on it';
  if (seconds < 40) return 'Still on it';
  return 'This one takes a little longer';
}

// One message. Memoised on the message object: while a reply streams in, only
// the row being written is drawn again, however long the chat is.
const Bubble = memo(function Bubble({ item, onConnected, onMenu }: { item: Msg; onConnected: (name: string) => void; onMenu: (m: Msg, e: GestureResponderEvent, box: any) => void }) {
  const t = useTheme();
  const reduced = useReducedMotion();
  const enter = item.fresh ? (reduced ? undefined : FadeInDown.duration(260)) : undefined;
  const box = useRef<any>(null);
  const hold = useCallback((e: GestureResponderEvent) => onMenu(item, e, box.current), [onMenu, item]);
  const { body, sources, tucked } = useMemo(() => (item.who === 'aanya' ? splitSources(item.text) : { body: item.text, sources: [], tucked: false }), [item.who, item.text]);
  if (item.who === 'you') {
    return (
      <Animated.View entering={enter} style={{ alignSelf: 'flex-end', maxWidth: '86%', gap: 6, alignItems: 'flex-end' }}>
        {item.atts?.length ? <Attachments items={item.atts} mine /> : null}
        {item.text ? (
          <Pressable onLongPress={(e) => onMenu(item, e, box.current)} delayLongPress={280} accessibilityHint="Hold for copy, quote and edit">
            <View ref={box} collapsable={false} style={{ backgroundColor: t.bubble, borderRadius: 22, borderBottomRightRadius: 8, paddingHorizontal: 16, paddingVertical: 10 }}>
              <T>{item.text}</T>
            </View>
          </Pressable>
        ) : null}
      </Animated.View>
    );
  }
  return (
    <Animated.View entering={enter} style={{ gap: space.md }}>
      {item.re ? (
        <T v="caption" tone="ink3" numberOfLines={1} style={{ marginBottom: -6 }}>On “{item.re}”</T>
      ) : null}
      <View ref={box} collapsable={false} accessibilityHint="Hold for copy and quote">
        <Markdown text={body} color={item.problem ? t.ink2 : undefined} onHold={hold} />
      </View>
      {item.atts?.length ? <Attachments items={item.atts} /> : null}
      {(item.connect || []).map((req) => (
        <ConnectCard key={`${req.slug}|${req.account || ''}`} req={req} onConnected={onConnected} />
      ))}
      {sources.length >= 2 || (tucked && sources.length) ? <SourcesPill sources={sources} /> : null}
    </Animated.View>
  );
});

export default function Chat() {
  const t = useTheme();
  const insets = useSafeAreaInsets();
  const nav = useNavigation();
  const router = useRouter();
  const reduced = useReducedMotion();
  const reducedRef = useRef(reduced);
  reducedRef.current = reduced;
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
  // The connected app she is in right now, shown with its logo while she works.
  const [using, setUsing] = useState<AppUse | null>(null);
  // What she is doing this moment, and the last thing she found or worked out.
  const [now, setNow] = useState('');
  const [found, setFound] = useState('');
  const nowAt = useRef(0);
  const nowTimer = useRef<ReturnType<typeof setTimeout> | null>(null);
  // Steps can come several a second; each stays long enough to be read.
  const say = useCallback((text: string) => {
    // Between steps she is always "thinking"; that must not wipe the step just shown.
    if (text === 'Thinking it through' && nowAt.current && Date.now() - nowAt.current < 15000) return;
    if (nowTimer.current) clearTimeout(nowTimer.current);
    const wait = Math.max(0, nowAt.current + 1100 - Date.now());
    nowTimer.current = setTimeout(() => {
      nowAt.current = Date.now();
      setNow(text);
    }, wait);
  }, []);
  const composer = useRef<ComposerHandle>(null);
  const [over, setOver] = useState(false); // a file is being dragged over the chat
  const [making, setMaking] = useState(''); // "Writing Budget.xlsx", while she writes it
  // She moves on to other steps without saying so; drop the app after a while.
  useEffect(() => {
    if (!using) return;
    const timer = setTimeout(() => setUsing(null), 12000);
    return () => clearTimeout(timer);
  }, [using]);
  const [questions, setQuestions] = useState<Question[]>([]);
  const [context, setContext] = useState<{ kind: 'quote' | 'edit'; text: string; sid?: number } | null>(null);
  const contextRef = useRef(context);
  contextRef.current = context;
  // Work started on an earlier visit that is still going on the server.
  const [remote, setRemote] = useState(false);
  const [loading, setLoading] = useState(!!cid && !cached);
  const abort = useRef<AbortController | null>(null);
  const started = useRef(false);
  const sendRef = useRef<(text: string, files: Upload[]) => void>(() => {});
  const seq = useRef(0);
  // Messages sent from here whose reply is still on its way. A refresh of the
  // saved conversation must not drop them: the server may not have them yet.
  const sending = useRef(new Map<string, { mine: string; text: string; saved?: boolean; answered?: boolean }>());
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
  const loadHistory = useCallback(async (id: string, quiet = false, replyJustEnded = false) => {
    try {
      // The page may already be on its way: tapping a chat starts the fetch
      // before this screen exists.
      const res = await fetchPage(id, quiet);
      const out = res.msgs;
      if (!quiet) setHasOlder(res.hasOlder);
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
        let merged = out.map((x) => {
          if (isNew(x)) return { ...x, fresh: true };
          const old = prev.get(x.key);
          return old && old.text === x.text ? old : x;
        });
        // Put back what was sent from here and is not answered yet. If the
        // server already saved that turn with its answer, its copy wins.
        for (const [replyKey, s] of sending.current) {
          const at = merged.map((x) => x.who === 'you' && x.text === s.text).lastIndexOf(true);
          if (at >= 0 && merged.slice(at + 1).some((x) => x.who === 'aanya')) {
            s.saved = true;
            continue;
          }
          if (at >= 0) merged = merged.filter((_, i) => i !== at); // the server's unanswered copy
          const mine = prev.get(s.mine);
          const reply = prev.get(replyKey);
          if (mine) merged.push(mine);
          if (reply) merged.push(reply);
        }
        return merged;
      });
      // The server's live list of running work decides. The saved record is
      // only a fallback for when that list can't be read: it can stay marked
      // unfinished after the work is done, which left this line up for good.
      const live = await stillRunning(id);
      // Right after a reply ends the server may still list that turn as being
      // written for a moment; only running helpers count then.
      const mineAnswered = sending.current.size > 0 && [...sending.current.values()].every((x) => x.answered);
      setRemote(replyJustEnded || mineAnswered ? !!live?.on : res.working || (live === null ? res.maybe : live.on));
      if (live?.now) say(live.now);
      if (live?.found) setFound(live.found);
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
    if (!busy && !background && !remote) {
      if (nowTimer.current) clearTimeout(nowTimer.current);
      setNow('');
      setFound('');
      nowAt.current = 0;
      return;
    }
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
      const ctx = contextRef.current;
      setContext(null);
      const editOf = ctx?.kind === 'edit' ? ctx.sid : undefined;
      if (ctx?.kind === 'quote') text = `${ctx.text.split('\n').map((l) => `> ${l}`).join('\n')}\n\n${text}`;
      // An edit replaces that message and everything after it.
      if (editOf !== undefined) {
        const drop = (list: Msg[]) => {
          const at = list.findIndex((m) => m.sid === editOf);
          return at < 0 ? list : list.slice(0, at);
        };
        setHead((h) => drop(h));
        setMsgs((m) => (head.some((x) => x.sid === editOf) ? [] : drop(m)));
      }
      const mine: Msg = { key: key(), who: 'you', text, fresh: true, atts: toAtts(files) };
      files = files.map(({ uri: _local, ...rest }) => rest);   // the server has its own copy
      const replyKey = key();
      sending.current.set(replyKey, { mine: mine.key, text });
      setMsgs((m) => [...m, mine]);
      setBusy(true);
      let id = cid;
      let partial = '';
      let answered = false;
      const paint = (final?: Partial<Msg>) => {
        const body = partial;
        if (sending.current.get(replyKey)?.saved) return; // the saved copy is already shown
        setMsgs((m) => {
          const at = m.findIndex((x) => x.key === replyKey);
          const next: Msg = { key: replyKey, who: 'aanya', text: body, fresh: true, ...final };
          if (at < 0) return body || final ? [...m, next] : m;
          const copy = m.slice();
          copy[at] = { ...copy[at], ...next };
          return copy;
        });
      };
      const writer = createWriter((text) => {
        partial = text;
        paint();
      }, reducedRef.current);
      try {
        if (!id) {
          const made = await api('/conversations', { body: { title: text.slice(0, 60) || 'New chat' } });
          id = String(made.id);
          setCid(id);
        }
        const controller = new AbortController();
        abort.current = controller;
        let sawTask = false;
        const wants: ConnectRequest[] = [];
        await askStream(
          { text, conversation_id: id!, attachments: files, ...(editOf !== undefined ? { edit_of: editOf } : {}) },
          (e) => {
            if (e.type === 'activity') {
              const now = String((e as any).plain || '');
              if (now && /(?:^|[→┃\s])note:/i.test(String((e as any).text || ''))) setFound(now);
              else if (now) say(now);
              const use = parseUseLine(String((e as any).text || ''));
              if (use) setUsing((u) => (u && u.slug === use.slug && u.action === use.action ? u : use));
              const req = parseConnectLine(String((e as any).text || ''));
              if (req && !wants.some((w) => w.slug === req.slug && (w.account || '') === (req.account || ''))) {
                wants.push(req);
                if (answered) paint({ connect: wants.slice() });
              }
            } else if (e.type === 'task_update') {
              setFound(String((e as any).text || ''));
            } else if (e.type === 'preparing') {
              setMaking(String((e as any).text || ''));
            } else if (e.type === 'reply_start') {
              partial = '';
              writer.begin();
            } else if (e.type === 'reply_delta') {
              if (!partial) {
                setUsing(null);
                setMaking('');
              }
              writer.push(e.text || '');
            } else if (e.type === 'answer') {
              answered = true;
              const whole = String(e.answer || '');
              writer.flush(whole, () => {
                partial = whole;
                paint({ atts: toAtts(e.attachments), connect: wants.length ? wants.slice() : undefined });
              });
              const sent = sending.current.get(replyKey);
              if (sent) sent.answered = true;
              if ([...sending.current.values()].every((x) => x.answered)) setBusy(false);
              Haptics.selectionAsync().catch(() => {});
              loadQuestions(id);
            } else if (e.type === 'task') {
              sawTask = true;
              if (e.status === 'started' || e.status === 'queued') setBackground((n) => n + (e.status === 'started' ? 1 : 0));
              if (e.status === 'done' || e.status === 'failed' || e.status === 'cancelled') {
                setBackground((n) => Math.max(0, n - 1));
                const result = e.status === 'done' ? String(e.result || '').trim() : e.status === 'failed' ? "I couldn't finish that one. Tell me if you want me to try again." : '';
                if (result) {
                  setMsgs((m) => [...m, { key: key(), who: 'aanya', text: result, fresh: true, re: m.slice(m.findIndex((x) => x.key === mine.key) + 1).some((x) => x.who === 'you') ? text : undefined, atts: toAtts((e as any).attachments), problem: e.status === 'failed' }]);
                  Haptics.notificationAsync(e.status === 'done' ? Haptics.NotificationFeedbackType.Success : Haptics.NotificationFeedbackType.Warning).catch(() => {});
                }
                loadQuestions(id);
              }
            } else if (e.type === 'error') {
              answered = true;
              writer.begin();
              partial = e.kind === 'provider' && e.error ? String(e.error) : "Something went wrong on my side. Try that again.";
              paint({ problem: true });
            }
          },
          controller.signal,
        );
        if (!answered && !partial) {
          partial = 'The connection dropped before I could answer. Send it again?';
          paint({ problem: true });
        }
      } catch (e: any) {
        // Losing the connection after the answer takes nothing back.
        if (e?.name !== 'AbortError' && !answered) {
          partial = plainError(e);
          paint({ problem: true });
        }
      } finally {
        writer.stop();
        sending.current.delete(replyKey);
        // Another message sent meanwhile may still be waiting for its reply.
        if (sending.current.size === 0) {
          setBusy(false);
          setBackground(0);
          setUsing(null);
          setMaking('');
        }
        // Work from this or an earlier message may still be going after the
        // reply ends; if so the chat keeps waiting for it.
        if (id) loadHistory(id, true, true);
      }
    },
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [cid, head, loadQuestions, loadHistory],
  );

  sendRef.current = send;

  // A suggestion tapped on the home screen arrives as ?q= and is sent at once.
  useEffect(() => {
    if (params.q && !started.current) send(String(params.q), []);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  const waiting = busy || background > 0 || remote;
  const data = useMemo(() => [...head, ...msgs].reverse(), [head, msgs]);
  // Connecting an app from a card tells her so, and she picks the work back up.
  const onConnected = useCallback((name: string) => sendRef.current(`I've connected ${name}. Please carry on.`, []), []);
  // Hold a message: copy it, quote it in your next message, or (your own,
  // once saved) edit it, which starts the conversation again from that point.
  const [menu, setMenu] = useState<{ at: MenuAt; actions: MenuAction[]; msg: Msg } | null>(null);
  const onMenu = useCallback((m: Msg, e: GestureResponderEvent, box: any) => {
    Haptics.impactAsync(Haptics.ImpactFeedbackStyle.Medium).catch(() => {});
    const actions: MenuAction[] = [
      { label: 'Copy', icon: 'copy', onPress: () => { Clipboard.setStringAsync(m.text).catch(() => {}); Haptics.selectionAsync().catch(() => {}); } },
      { label: 'Quote', icon: 'quote', onPress: () => setContext({ kind: 'quote', text: m.text.length > 600 ? `${m.text.slice(0, 600)}…` : m.text }) },
      { label: 'Select text', icon: 'select', onPress: () => router.push({ pathname: '/select-text', params: { text: m.text } }) },
    ];
    if (m.who === 'you' && typeof m.sid === 'number') actions.push({ label: 'Edit', icon: 'edit', onPress: () => setContext({ kind: 'edit', text: m.text, sid: m.sid }) });
    const at: MenuAt = { x: e.nativeEvent.pageX, y: e.nativeEvent.pageY, mine: m.who === 'you' };
    // Where the message sits on screen, so it can be shown lifted above the blur.
    if (box?.measureInWindow) box.measureInWindow((x: number, y: number, w: number, h: number) => setMenu({ at: w > 0 ? { ...at, rect: { x, y, w, h } } : at, actions, msg: m }));
    else setMenu({ at, actions, msg: m });
  }, [router]);
  const renderItem = useCallback(({ item }: { item: Msg }) => <Bubble item={item} onConnected={onConnected} onMenu={onMenu} />, [onConnected, onMenu]);

  return (
    <KeyboardLift header style={{ backgroundColor: t.bg }}>
      <Intake style={{ flex: 1 }} onFiles={(f) => composer.current?.add(f)} onLoading={(on) => composer.current?.busyWith(on)} onOver={setOver}>
      <FlatList
        inverted
        // Takes the room that is left, whatever it holds. Sized by its contents, a
        // long reply pushed the message box off the screen on Android.
        style={{ flex: 1 }}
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
              <View style={{ gap: 6 }}>
              <Animated.View entering={reduced ? undefined : FadeIn.duration(200)} style={{ flexDirection: 'row', alignItems: 'center', gap: 10, paddingVertical: 4 }} accessibilityLiveRegion="polite">
                <Spark size={26} live />
                {using ? (
                  // Keyed by app and action so each new step fades in over the last.
                  <Animated.View key={using.slug + using.action} entering={reduced ? undefined : FadeIn.duration(220)} style={{ flexDirection: 'row', alignItems: 'center', gap: 8, flexShrink: 1 }}>
                    <AppLogo slug={using.slug} size={26} />
                    <T v="callout" tone="ink3" numberOfLines={1} style={{ flexShrink: 1 }}>
                      Using <T v="callout" style={{ fontWeight: '600' }}>{using.name}</T>
                      {using.action ? ` · ${using.action}` : ''}
                    </T>
                  </Animated.View>
                ) : (
                  <Animated.View key={(busy && making) || now || 'wait'} entering={reduced ? undefined : FadeIn.duration(220)} style={{ flexShrink: 1 }}>
                  <T v="callout" tone="ink3" numberOfLines={2}>
                    {(busy && making) || now || waitingLine(seconds, !busy && (background > 0 || remote))}
                    {seconds >= 8 ? <T v="callout" tone="ink3" style={{ fontVariant: ['tabular-nums'], opacity: 0.6 }}>{`  ${seconds < 60 ? `${seconds}s` : `${Math.floor(seconds / 60)}m ${seconds % 60}s`}`}</T> : null}
                  </T>
                  </Animated.View>
                )}
              </Animated.View>
              {found ? (
                <Animated.View key={found} entering={reduced ? undefined : FadeIn.duration(260)} style={{ paddingLeft: 36 }}>
                  <T v="callout" tone="ink2" numberOfLines={4}>{found}</T>
                </Animated.View>
              ) : null}
              </View>
            ) : null}
          </View>
        }
        ListEmptyComponent={
          loading ? (
            // The list turns these upright itself, differently on each phone. Setting a
            // transform here replaced its own and mirrored the words on Android.
            <View>
              <ChatSkeleton />
            </View>
          ) : (
            <View style={{ alignItems: 'center', gap: space.md, paddingVertical: 80 }}>
              <Spark size={48} />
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
        ListFooterComponent={hasOlder ? <View style={{ alignItems: 'center', paddingVertical: space.md }}><Spark size={24} live /></View> : undefined}
      />
      <Composer handle={composer} onSend={send} busy={busy} autoFocus={!cid && !params.q} context={context} onClearContext={() => setContext(null)} bottom={keyboardOpen ? 2 : insets.bottom ? insets.bottom - 6 : 6} />
      {over ? (
        <Animated.View entering={reduced ? undefined : FadeIn.duration(140)} pointerEvents="none"
          style={{ position: 'absolute', top: 8, left: 12, right: 12, bottom: 8, borderRadius: 24, borderWidth: 2, borderStyle: 'dashed', borderColor: t.ember, backgroundColor: t.bg + 'e6', alignItems: 'center', justifyContent: 'center', gap: space.sm }}>
          <Icon name="file" color={t.ember} size={38} weight={1.6} />
          <T v="heading">Drop it here</T>
        </Animated.View>
      ) : null}
      </Intake>
      <MessageMenu
        at={menu?.at ?? null}
        actions={menu?.actions ?? []}
        onClose={() => setMenu(null)}
        preview={
          !menu ? null : menu.msg.who === 'you' ? (
            <View style={{ backgroundColor: t.bubble, borderRadius: 22, borderBottomRightRadius: 8, paddingHorizontal: 16, paddingVertical: 10 }}>
              <T>{menu.msg.text}</T>
            </View>
          ) : (
            <Markdown text={menu.msg.text} />
          )
        }
      />
    </KeyboardLift>
  );
}
