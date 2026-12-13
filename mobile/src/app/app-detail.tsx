import * as Haptics from 'expo-haptics';
import { useLocalSearchParams } from 'expo-router';
import { useCallback, useEffect, useState } from 'react';
import { Alert, ScrollView, TextInput, View } from 'react-native';
import { AppLogo } from '@/components/ConnectCard';
import { Icon } from '@/components/Icon';
import { Button, Press, T } from '@/components/ui';
import { api, plainError } from '@/lib/api';
import { connectApp, known, liveAccounts, type Account, type AppInfo } from '@/lib/apps';
import { radius, space, useTheme } from '@/theme';

// One app: what it is, the accounts connected, and the one action that makes
// sense right now (connect, or add another account).
export default function AppDetail() {
  const t = useTheme();
  const p = useLocalSearchParams<{ slug: string; name?: string }>();
  const slug = String(p.slug);
  const [app, setApp] = useState<AppInfo | null>(known.get(slug) ?? null);
  const [busy, setBusy] = useState(false);
  const [note, setNote] = useState('');
  // The account whose name is being edited, and the text typed so far.
  const [editing, setEditing] = useState<string | null>(null);
  const [draft, setDraft] = useState('');
  const [label, setLabel] = useState('');

  const load = useCallback(async () => {
    try {
      const fresh = await api<AppInfo>(`/connectors/apps/${slug}`);
      known.set(slug, fresh);
      setApp(fresh);
    } catch (e) {
      setNote(plainError(e));
    }
  }, [slug]);
  useEffect(() => {
    load();
  }, [load]);

  // The whole description, never cut with dots. The server sends at most 200
  // characters, which can stop mid-sentence: then keep the full sentences.
  const raw = (app?.description || '').trim();
  const lastStop = Math.max(raw.lastIndexOf('. '), raw.lastIndexOf('! '), raw.lastIndexOf('? '));
  const about = /[.!?]$/.test(raw) || raw.length < 190 ? raw : lastStop > 40 ? raw.slice(0, lastStop + 1) : raw;
  const accounts = liveAccounts(app);
  const name = app?.name || String(p.name || '');
  const another = accounts.length > 0;
  const full = accounts.length >= (app?.max_accounts || 10);

  // The first account connects straight away. Another one is named first
  // (Work, Personal), so she can be told which to use. Any name can be changed
  // later by tapping it.
  async function connect() {
    if (another && !label.trim()) return setNote('Give this account a short name first, like Work or Personal.');
    setBusy(true);
    setNote('');
    try {
      const result = await connectApp(slug, another ? { name: label.trim() } : {});
      await load();
      if (result === 'connected') setLabel('');
      else setNote("That didn't finish. Try again when you're ready.");
    } catch (e) {
      setNote(plainError(e));
    } finally {
      setBusy(false);
    }
  }

  async function rename(a: Account) {
    const next = draft.trim();
    setEditing(null);
    if (!next || next === a.name) return;
    try {
      await api(`/connectors/apps/${slug}/accounts/${a.id}/rename`, { body: { name: next } });
      Haptics.selectionAsync().catch(() => {});
      await load();
    } catch (e) {
      setNote(plainError(e));
    }
  }

  function remove(a: Account) {
    Alert.alert(`Disconnect ${a.name || name}?`, 'aanya will stop being able to use this account.', [
      { text: 'Cancel', style: 'cancel' },
      {
        text: 'Disconnect',
        style: 'destructive',
        onPress: async () => {
          Haptics.impactAsync(Haptics.ImpactFeedbackStyle.Medium).catch(() => {});
          try {
            await api(`/connectors/apps/${slug}/disconnect`, { body: { account_id: a.id } });
            await load();
          } catch (e) {
            setNote(plainError(e));
          }
        },
      },
    ]);
  }

  return (
    <ScrollView automaticallyAdjustKeyboardInsets keyboardShouldPersistTaps="handled" contentContainerStyle={{ padding: space.xl, paddingTop: 34, gap: space.xl }}>
      <View style={{ alignItems: 'center', gap: space.md }}>
        <AppLogo slug={slug} logo={app?.logo} size={72} />
        <View style={{ alignItems: 'center', gap: 4 }}>
          <T v="title" style={{ textAlign: 'center' }}>{name}</T>
          {about ? <T v="callout" tone="ink3" style={{ textAlign: 'center', maxWidth: 340 }}>{about}</T> : !app ? <View style={{ height: 63 }} /> : null}
        </View>
      </View>

      {accounts.length ? (
        <View style={{ backgroundColor: t.surface, borderRadius: radius.lg, borderWidth: 1, borderColor: t.line }}>
          {accounts.map((a, i) => (
            <View key={a.id} style={{ flexDirection: 'row', alignItems: 'center', gap: space.md, paddingHorizontal: space.lg, minHeight: 54, borderTopWidth: i ? 1 : 0, borderColor: t.line }}>
              <Icon name="check" color={t.ember} size={18} weight={2.6} />
              {editing === a.id ? (
                <TextInput value={draft} onChangeText={setDraft} autoFocus selectTextOnFocus returnKeyType="done" onSubmitEditing={() => rename(a)} onBlur={() => rename(a)} maxLength={40}
                  style={{ flex: 1, fontSize: 17, color: t.ink, paddingVertical: 8 }} />
              ) : (
                <Press dim style={{ flex: 1 }} onPress={() => { setDraft(a.name || ''); setEditing(a.id); }} accessibilityHint="Rename this account">
                  <T numberOfLines={1}>{a.name || 'Connected'}</T>
                </Press>
              )}
              <Press dim onPress={() => remove(a)} hitSlop={12} accessibilityLabel={`Disconnect ${a.name || name}`}>
                <T v="callout" tone="danger">Disconnect</T>
              </Press>
            </View>
          ))}
        </View>
      ) : null}

      {!full ? (
        <View style={{ gap: space.md }}>
          {another ? (
            <TextInput value={label} onChangeText={setLabel} placeholder="Name for another account, like Work" placeholderTextColor={t.ink3} returnKeyType="done" maxLength={40}
              style={{ height: 50, borderRadius: radius.md, backgroundColor: t.surface, borderWidth: 1, borderColor: t.line, paddingHorizontal: space.lg, fontSize: 17, color: t.ink }} />
          ) : null}
          {app?.connect_hint && !another ? <T v="callout" tone="ink3" style={{ textAlign: 'center' }}>{app.connect_hint.replace(/Composio's page|the connect page/gi, 'the next page')}</T> : null}
          {!another || label.trim() ? <Button label={another ? 'Add this account' : `Connect ${name}`} busy={busy} onPress={connect} /> : null}
          {!another ? <T v="caption" tone="ink3" style={{ textAlign: 'center' }}>You sign in on {name}'s own page. aanya never sees your password.</T> : null}
        </View>
      ) : null}

      {note ? <T v="callout" tone="ink3" style={{ textAlign: 'center' }}>{note}</T> : null}
      {accounts.length ? <T v="caption" tone="ink3" style={{ textAlign: 'center' }}>Tap an account's name to rename it.</T> : null}
    </ScrollView>
  );
}
