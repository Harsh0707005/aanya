import * as Haptics from 'expo-haptics';
import { useLocalSearchParams, useRouter } from 'expo-router';
import { useState } from 'react';
import { Alert, ScrollView, TextInput, View } from 'react-native';
import { Button, Press, T } from '@/components/ui';
import { api, plainError } from '@/lib/api';
import { radius, space, useTheme } from '@/theme';

export default function EditMemory() {
  const t = useTheme();
  const router = useRouter();
  const p = useLocalSearchParams<{ id: string; text: string; review?: string }>();
  const [text, setText] = useState(String(p.text || ''));
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState('');
  const changed = text.trim() && text.trim() !== String(p.text || '').trim();

  async function run(fn: () => Promise<unknown>) {
    setBusy(true);
    setErr('');
    try {
      await fn();
      Haptics.selectionAsync().catch(() => {});
      router.back();
    } catch (e) {
      setErr(plainError(e));
      setBusy(false);
    }
  }

  return (
    <ScrollView automaticallyAdjustKeyboardInsets keyboardShouldPersistTaps="handled" contentContainerStyle={{ padding: space.xl, paddingTop: 34, gap: space.lg }}>
      <View style={{ gap: 4 }}>
        <T v="title">What she remembers</T>
        <T v="callout" tone="ink3">Change the wording and she will use the new version from now on.</T>
      </View>
      <TextInput value={text} onChangeText={setText} multiline autoFocus={false} textAlignVertical="top"
        style={{ minHeight: 120, maxHeight: 240, borderRadius: radius.md, backgroundColor: t.surface, borderWidth: 1, borderColor: t.line, padding: space.lg, fontSize: 17, lineHeight: 24, color: t.ink }} />
      {err ? <T v="callout" tone="danger">{err}</T> : null}
      <View style={{ gap: space.sm }}>
        {changed ? <Button label="Save" busy={busy} onPress={() => run(() => api(`/memory/items/${p.id}`, { method: 'PATCH', body: { text: text.trim() } }))} /> : null}
        {p.review && !changed ? <Button label="Still true" busy={busy} onPress={() => run(() => api(`/memory/items/${p.id}/confirm`, { method: 'POST' }))} /> : null}
        <Press dim disabled={busy} style={{ height: 48, alignItems: 'center', justifyContent: 'center' }}
          onPress={() =>
            Alert.alert('Forget this?', 'She will no longer know it.', [
              { text: 'Cancel', style: 'cancel' },
              { text: 'Forget', style: 'destructive', onPress: () => { Haptics.impactAsync(Haptics.ImpactFeedbackStyle.Medium).catch(() => {}); run(() => api(`/memory/items/${p.id}`, { method: 'DELETE' })); } },
            ])
          }>
          <T v="heading" tone="danger">Forget this</T>
        </Press>
      </View>
    </ScrollView>
  );
}
