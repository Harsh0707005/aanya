import { useState } from 'react';
import { TextInput, View } from 'react-native';
import { api, plainError } from '@/lib/api';
import { radius, space, useTheme } from '@/theme';
import { Button, Card, Press, T } from './ui';

export type Question = {
  id: string;
  question: string;
  header?: string;
  details?: string;
  kind?: string;
  options?: { label: string; description?: string }[];
  multi_select?: boolean;
  allow_other?: boolean;
  conversation_id?: string | null;
};

export function toQuestion(row: any): Question {
  const p = row?.payload || {};
  return { ...p, id: String(row.id), conversation_id: row.conversation_id, kind: p.secret ? 'secret' : p.kind };
}

// When aanya needs a decision before going on. Answering here lets her carry on.
export function QuestionCard({ q, onDone }: { q: Question; onDone: () => void }) {
  const t = useTheme();
  const [picked, setPicked] = useState<string[]>([]);
  const [text, setText] = useState('');
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState('');
  const options = q.options || [];
  const secret = q.kind === 'secret';

  async function answer(selected: string[], typed: string) {
    setBusy(true);
    setErr('');
    try {
      await api(`/inputs/${q.id}/answer`, { body: { selected, text: typed } });
      onDone();
    } catch (e) {
      setErr(plainError(e));
      setBusy(false);
    }
  }

  return (
    <Card style={{ padding: space.lg, gap: space.md }}>
      <View style={{ gap: 4 }}>
        <T v="caption" tone="ember" style={{ fontWeight: '600' }}>
          {q.header || 'aanya needs you'}
        </T>
        <T v="heading">{q.question}</T>
        {q.details ? (
          <T v="callout" tone="ink2">
            {q.details}
          </T>
        ) : null}
      </View>
      {options.map((o) => {
        const on = picked.includes(o.label);
        return (
          <Press
            key={o.label}
            haptic="select"
            disabled={busy}
            onPress={() => (q.multi_select ? setPicked((p) => (on ? p.filter((x) => x !== o.label) : [...p, o.label])) : answer([o.label], ''))}
            style={{ padding: space.md, borderRadius: radius.md, backgroundColor: on ? t.emberSoft : t.sunken, gap: 2 }}>
            <T v="callout" style={{ fontWeight: '600' }}>
              {o.label}
            </T>
            {o.description ? (
              <T v="caption" tone="ink3">
                {o.description}
              </T>
            ) : null}
          </Press>
        );
      })}
      {secret || q.allow_other || !options.length ? (
        <TextInput
          value={text}
          onChangeText={setText}
          secureTextEntry={secret}
          autoCapitalize={secret ? 'none' : 'sentences'}
          placeholder={secret ? 'Type it here. It stays hidden.' : options.length ? 'Or say something else' : 'Your answer'}
          placeholderTextColor={t.ink3}
          style={{ minHeight: 44, paddingHorizontal: space.md, borderRadius: radius.md, backgroundColor: t.sunken, fontSize: 16, color: t.ink }}
        />
      ) : null}
      {q.multi_select || text.trim() ? <Button label="Send answer" busy={busy} disabled={!picked.length && !text.trim()} onPress={() => answer(picked, text.trim())} /> : null}
      {err ? (
        <T v="caption" tone="danger">
          {err}
        </T>
      ) : null}
    </Card>
  );
}
