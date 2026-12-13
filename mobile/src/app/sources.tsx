import { useLocalSearchParams } from 'expo-router';
import * as WebBrowser from 'expo-web-browser';
import { ScrollView, View } from 'react-native';
import { Icon } from '@/components/Icon';
import { SiteTile } from '@/components/Sources';
import { Press, T } from '@/components/ui';
import { type Source } from '@/lib/sources';
import { space, useTheme } from '@/theme';

export default function Sources() {
  const t = useTheme();
  const p = useLocalSearchParams<{ list: string }>();
  let list: Source[] = [];
  try {
    list = JSON.parse(String(p.list || '[]'));
  } catch {}
  return (
    <ScrollView contentContainerStyle={{ paddingTop: 30, paddingBottom: 40 }}>
      <View style={{ paddingHorizontal: space.xl, paddingBottom: space.md, gap: 2 }}>
        <T v="title">Sources</T>
        <T v="callout" tone="ink3">Where this answer came from. Tap one to read it.</T>
      </View>
      {list.map((s, i) => (
        <Press key={s.url} dim onPress={() => WebBrowser.openBrowserAsync(s.url, { presentationStyle: WebBrowser.WebBrowserPresentationStyle.PAGE_SHEET }).catch(() => {})} accessibilityRole="link">
          <View style={{ flexDirection: 'row', alignItems: 'center', gap: space.md, paddingHorizontal: space.xl, paddingVertical: 12, borderTopWidth: i ? 1 : 0, borderColor: t.line }}>
            <SiteTile site={s.site} size={34} />
            <View style={{ flex: 1, gap: 1 }}>
              <T v="callout" numberOfLines={2} style={{ fontWeight: '500', textTransform: s.title === s.site ? 'none' : undefined }}>{s.title}</T>
              <T v="caption" tone="ink3" numberOfLines={1}>{s.site}</T>
            </View>
            <Icon name="chevron" color={t.ink3} size={16} />
          </View>
        </Press>
      ))}
    </ScrollView>
  );
}
