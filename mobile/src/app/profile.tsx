import * as Haptics from 'expo-haptics';
import { useEffect, useState } from 'react';
import { ScrollView, TextInput, View } from 'react-native';
import { KeyboardAvoidingView } from 'react-native-keyboard-controller';
import { Button, Card, T } from '@/components/ui';
import { api, plainError } from '@/lib/api';
import { useAuth } from '@/lib/auth';
import { space, useTheme } from '@/theme';

const FIELDS: [string, string, string][] = [
  ['display_name', 'Name', 'What she calls you'],
  ['city', 'City', 'For anything nearby'],
  ['country', 'Country', ''],
  ['timezone', 'Time zone', 'For example Asia/Kolkata'],
  ['language', 'Language', 'The language she replies in'],
];

export default function Profile() {
  const t = useTheme();
  const { refresh } = useAuth();
  const [form, setForm] = useState<Record<string, string>>({});
  const [saved, setSaved] = useState<Record<string, string>>({});
  const [editable, setEditable] = useState(true);
  const [busy, setBusy] = useState(false);
  const [note, setNote] = useState('');

  useEffect(() => {
    api('/auth/profile')
      .then((p) => {
        const zone = p.timezone || Intl.DateTimeFormat().resolvedOptions().timeZone || '';
        setForm({ ...p, timezone: zone });
        setSaved(p);
        setEditable(p.editable !== false);
      })
      .catch((e) => setNote(plainError(e)));
  }, []);

  const changed = FIELDS.some(([k]) => (form[k] || '') !== (saved[k] || ''));

  async function save() {
    setBusy(true);
    setNote('');
    try {
      const body: Record<string, string> = {};
      for (const [k] of FIELDS) body[k] = (form[k] || '').trim();
      const p = await api('/auth/profile', { method: 'PATCH', body });
      setSaved(p);
      setForm(p);
      await refresh().catch(() => {});
      Haptics.notificationAsync(Haptics.NotificationFeedbackType.Success).catch(() => {});
      setNote('Saved. She will use this from her next reply.');
    } catch (e) {
      setNote(plainError(e));
    } finally {
      setBusy(false);
    }
  }

  return (
    <KeyboardAvoidingView behavior="padding" style={{ flex: 1, backgroundColor: t.bg }}>
      <ScrollView keyboardShouldPersistTaps="handled" contentContainerStyle={{ padding: space.gutter, gap: space.lg }}>
        <Card>
          {FIELDS.map(([k, label, hint], i) => (
            <View key={k} style={{ paddingHorizontal: space.lg, paddingVertical: 10, borderTopWidth: i ? 1 : 0, borderColor: t.line, gap: 2 }}>
              <T v="caption" tone="ink3">{label}</T>
              <TextInput value={form[k] || ''} editable={editable} onChangeText={(v) => setForm((f) => ({ ...f, [k]: v }))} placeholder={hint || label} placeholderTextColor={t.ink3} autoCapitalize={k === 'timezone' ? 'none' : 'words'} autoCorrect={false}
                style={{ height: 32, fontSize: 17, color: t.ink, padding: 0 }} />
            </View>
          ))}
        </Card>
        {note ? <T v="callout" tone="ink3">{note}</T> : null}
        {!editable ? <T v="callout" tone="ink3">These details can't be changed for this account.</T> : changed ? <Button label="Save" busy={busy} onPress={save} /> : null}
      </ScrollView>
    </KeyboardAvoidingView>
  );
}
