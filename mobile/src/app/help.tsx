import Constants from 'expo-constants';
import * as Haptics from 'expo-haptics';
import { useRouter } from 'expo-router';
import { useCallback, useEffect, useState } from 'react';
import { Platform, ScrollView, Switch, TextInput, View } from 'react-native';
import { Icon } from '@/components/Icon';
import { KeyboardLift } from '@/components/KeyboardLift';
import { Spark } from '@/components/Spark';
import { Button, Card, Press, T } from '@/components/ui';
import { api, plainError } from '@/lib/api';
import { ago } from '@/lib/time';
import { EASE_OUT, radius, space, useTheme } from '@/theme';

type Kind = 'problem' | 'idea' | 'question';
type Sent = { id: number; kind: Kind; text: string; status: string; reply: string | null; replied_at: string | null; created_at: string };

const KINDS: { key: Kind; label: string; hint: string }[] = [
  { key: 'problem', label: 'Problem', hint: 'What went wrong, and what you expected instead.' },
  { key: 'idea', label: 'Idea', hint: 'What would make aanya better for you.' },
  { key: 'question', label: 'Question', hint: 'Anything about your account or how things work.' },
];

// Two doors. "How do I…" goes to aanya, who answers now. Anything for the
// people who make her goes in a short note; the reply comes back here and by
// email. No live chat: nothing here promises an instant answer.
export default function Help() {
  const t = useTheme();
  const router = useRouter();
  const [kind, setKind] = useState<Kind>('problem');
  const [text, setText] = useState('');
  const [include, setInclude] = useState(true);
  const [lastChat, setLastChat] = useState<{ id: string; title: string } | null>(null);
  const [busy, setBusy] = useState(false);
  const [note, setNote] = useState('');
  const [sent, setSent] = useState<Sent[]>([]);

  const load = useCallback(() => {
    api('/feedback?seen=true').then((r) => setSent(r.items || [])).catch(() => {});
  }, []);
  useEffect(() => {
    load();
    api('/conversations?limit=3')
      .then((r) => {
        const c = ((r.conversations || []) as any[]).find((x) => x.source !== 'initiative');
        if (c) setLastChat({ id: c.id, title: c.title });
      })
      .catch(() => {});
  }, [load]);

  // A problem is far easier to fix with the chat it happened in; an idea or a
  // question rarely needs it. The switch stays visible either way.
  useEffect(() => setInclude(kind === 'problem'), [kind]);

  async function send() {
    setBusy(true);
    setNote('');
    try {
      await api('/feedback', {
        body: {
          kind,
          text: text.trim(),
          conversation_id: include && lastChat ? lastChat.id : null,
          app: `phone ${Constants.expoConfig?.version ?? ''}`.trim(),
          device: `${Platform.OS} ${Platform.Version}`,
        },
      });
      Haptics.notificationAsync(Haptics.NotificationFeedbackType.Success).catch(() => {});
      setText('');
      setNote('Sent. We read every one and reply here and by email.');
      load();
    } catch (e) {
      setNote(plainError(e));
    } finally {
      setBusy(false);
    }
  }

  const hint = KINDS.find((k) => k.key === kind)!.hint;
  return (
    <KeyboardLift header style={{ backgroundColor: t.bg }}>
      <ScrollView keyboardShouldPersistTaps="handled" contentContainerStyle={{ padding: space.gutter, gap: space.xl, paddingBottom: 48 }}>
        <Press onPress={() => router.push('/chat/new')} accessibilityRole="button">
          <Card style={{ padding: space.lg, flexDirection: 'row', alignItems: 'center', gap: space.md }}>
            <Spark size={34} />
            <View style={{ flex: 1, gap: 2 }}>
              <T v="heading">Ask aanya how to do it</T>
              <T v="caption" tone="ink3">She knows her way around the app and answers right away.</T>
            </View>
            <Icon name="chevron" color={t.ink3} size={16} />
          </Card>
        </Press>

        <View style={{ gap: space.md }}>
          <View style={{ gap: 2 }}>
            <T v="title">Tell the team</T>
            <T v="callout" tone="ink3">Goes to the people who make aanya. You'll get a reply here and by email.</T>
          </View>
          <View style={{ flexDirection: 'row', gap: 8 }}>
            {KINDS.map((k) => {
              const on = k.key === kind;
              return (
                <Press key={k.key} haptic="select" onPress={() => setKind(k.key)} accessibilityRole="tab" accessibilityState={{ selected: on }}
                  style={{ height: 38, paddingHorizontal: 16, borderRadius: radius.pill, justifyContent: 'center', backgroundColor: on ? t.ink : t.surface, borderWidth: 1, borderColor: on ? t.ink : t.line,
                    transitionProperty: ['backgroundColor'], transitionDuration: 160, transitionTimingFunction: EASE_OUT } as any}>
                  <T v="callout" style={{ color: on ? t.bg : t.ink2, fontWeight: on ? '600' : '400' }}>{k.label}</T>
                </Press>
              );
            })}
          </View>
          <TextInput value={text} onChangeText={setText} multiline textAlignVertical="top" placeholder={hint} placeholderTextColor={t.ink3} maxLength={5000}
            style={{ minHeight: 130, borderRadius: radius.lg, backgroundColor: t.surface, borderWidth: 1, borderColor: t.line, padding: space.lg, fontSize: 17, lineHeight: 24, color: t.ink }} />
          {lastChat ? (
            <View style={{ flexDirection: 'row', alignItems: 'center', gap: space.md }}>
              <View style={{ flex: 1, gap: 1 }}>
                <T v="callout">Include my most recent chat</T>
                <T v="caption" tone="ink3" numberOfLines={1}>{`"${lastChat.title}", so we can see what happened`}</T>
              </View>
              <Switch value={include} onValueChange={setInclude} trackColor={{ true: t.ember }} />
            </View>
          ) : null}
          <Button label="Send" busy={busy} disabled={text.trim().length < 3} onPress={send} />
          {note ? <T v="callout" tone="ink3" accessibilityLiveRegion="polite">{note}</T> : null}
        </View>

        {sent.length ? (
          <View style={{ gap: space.md }}>
            <T v="title">What you sent</T>
            <Card>
              {sent.map((s, i) => (
                <View key={s.id} style={{ padding: space.lg, gap: 6, borderTopWidth: i ? 1 : 0, borderColor: t.line }}>
                  <T v="callout" numberOfLines={s.reply ? 3 : 6}>{s.text}</T>
                  {s.reply ? (
                    <View style={{ flexDirection: 'row', gap: 10 }}>
                      <View style={{ width: 3, borderRadius: 2, backgroundColor: t.ember }} />
                      <View style={{ flex: 1, gap: 2 }}>
                        <T v="caption" tone="ember" style={{ fontWeight: '600' }}>Reply from the team</T>
                        <T v="callout">{s.reply}</T>
                      </View>
                    </View>
                  ) : null}
                  <T v="caption" tone="ink3">{[ago(s.created_at), s.reply ? '' : s.status === 'closed' ? 'closed' : 'waiting for a reply'].filter(Boolean).join(' · ')}</T>
                </View>
              ))}
            </Card>
          </View>
        ) : null}
      </ScrollView>
    </KeyboardLift>
  );
}
