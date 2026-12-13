import { useFocusEffect, useRouter } from 'expo-router';
import * as WebBrowser from 'expo-web-browser';
import { useCallback, useState } from 'react';
import { Alert, ScrollView, View } from 'react-native';
import { AppLogo } from '@/components/ConnectCard';
import { Icon } from '@/components/Icon';
import { Card, Row, T, useTopPad } from '@/components/ui';
import { isConnected, remember, type AppInfo } from '@/lib/apps';
import { api } from '@/lib/api';
import { useAuth } from '@/lib/auth';
import { space, useTheme } from '@/theme';

export default function You() {
  const t = useTheme();
  const topPad = useTopPad();
  const router = useRouter();
  const { user, signOut } = useAuth();
  const [apps, setApps] = useState<AppInfo[] | null>(null);
  const [watching, setWatching] = useState<number | null>(null);
  const [left, setLeft] = useState<number | null>(null);
  const [replies, setReplies] = useState(0);

  useFocusEffect(
    useCallback(() => {
      api('/connectors/apps?limit=40').then((r) => (remember(r.apps || []), setApps(((r.apps || []) as AppInfo[]).filter(isConnected)))).catch(() => {});
      api('/monitors').then((r) => setWatching((r.monitors || []).length + ((r.scheduled || []) as any[]).filter((s) => s.status !== 'disabled' && s.status !== 'done').length)).catch(() => {});
      api('/feedback').then((r) => setReplies(Number(r.unread) || 0)).catch(() => {});
      api('/usage').then((r) => setLeft(r.monthly ? Math.round(r.monthly.remaining_percent) : null)).catch(() => {});
    }, []),
  );

  const initial = (user?.display_name || user?.email || 'a').trim().charAt(0).toUpperCase();
  return (
    <ScrollView style={{ flex: 1, backgroundColor: t.bg }} contentInsetAdjustmentBehavior="automatic" contentContainerStyle={{ paddingTop: topPad, paddingHorizontal: space.gutter, paddingBottom: 48, gap: space.xl }}>
      <View style={{ flexDirection: 'row', alignItems: 'center', gap: space.lg }}>
        <View style={{ width: 64, height: 64, borderRadius: 32, backgroundColor: t.emberSoft, alignItems: 'center', justifyContent: 'center' }}>
          <T v="title" tone="ember">{initial}</T>
        </View>
        <View style={{ flex: 1, gap: 2 }}>
          <T v="title" numberOfLines={1}>{user?.display_name || 'You'}</T>
          <T v="callout" tone="ink3" numberOfLines={1}>{user?.email}</T>
        </View>
      </View>

      <Card>
        <Row title="About you" detail="Name, city and time zone she uses" onPress={() => router.push('/profile')} />
        <Row
          title="Your apps"
          detail={apps == null ? 'Mail, calendar, notes and more' : apps.length ? `${apps.length} connected` : 'Connect mail, calendar, notes and more'}
          onPress={() => router.push('/apps')}
          right={
            apps && apps.length ? (
              <View style={{ flexDirection: 'row', alignItems: 'center', gap: 8 }}>
                <View style={{ flexDirection: 'row' }}>
                  {apps.slice(0, 3).map((a, i) => (
                    <View key={a.slug} style={{ marginLeft: i ? -8 : 0 }}>
                      <AppLogo slug={a.slug} logo={a.logo} size={28} />
                    </View>
                  ))}
                </View>
                <Icon name="chevron" color={t.ink3} size={16} />
              </View>
            ) : undefined
          }
        />
        <Row title="Keeping an eye on" detail={watching == null ? 'Things she checks for you' : watching ? `${watching} thing${watching === 1 ? '' : 's'}` : 'Nothing right now'} onPress={() => router.push('/watching')} last />
      </Card>

      {left != null ? (
        <Card style={{ padding: space.lg, gap: space.md }}>
          <View style={{ flexDirection: 'row', justifyContent: 'space-between' }}>
            <T v="heading">This month</T>
            <T v="callout" tone="ink3">{left}% left</T>
          </View>
          <View style={{ height: 6, borderRadius: 3, backgroundColor: t.sunken, overflow: 'hidden' }}>
            <View style={{ width: `${Math.max(2, 100 - left)}%`, height: 6, borderRadius: 3, backgroundColor: left < 15 ? t.danger : t.ember }} />
          </View>
        </Card>
      ) : null}

      <Card>
        <Row title="aanya on your computer" detail="The desktop app lets her work in your files and apps" onPress={() => WebBrowser.openBrowserAsync('https://doitaanya.com/download')} />
        <Row title="Help" detail={replies ? `${replies} new repl${replies === 1 ? 'y' : 'ies'} from the team` : 'Ask aanya, or send the team a note'} onPress={() => router.push('/help')} last />
      </Card>

      <Card>
        <Row
          title="Sign out"
          danger
          last
          onPress={() =>
            Alert.alert('Sign out?', 'Your chats and what she remembers stay safe.', [
              { text: 'Cancel', style: 'cancel' },
              { text: 'Sign out', style: 'destructive', onPress: () => signOut() },
            ])
          }
        />
      </Card>
    </ScrollView>
  );
}
