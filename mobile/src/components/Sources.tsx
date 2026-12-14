import { useRouter } from 'expo-router';
import { View } from 'react-native';
import { type Source } from '@/lib/sources';
import { useTheme } from '@/theme';
import { Press, T } from './ui';

export function SiteTile({ site, size = 22, index = 0 }: { site: string; size?: number; index?: number }) {
  const t = useTheme();
  return (
    <View style={{ width: size, height: size, borderRadius: size * 0.3, backgroundColor: t.surface, borderWidth: 1.5, borderColor: t.bg, alignItems: 'center', justifyContent: 'center', marginLeft: index ? -size * 0.3 : 0 }}>
      <T style={{ fontSize: size * 0.5, lineHeight: size * 0.72, fontWeight: '700', color: t.ink2 }}>{site.replace(/^www\./, '').charAt(0).toUpperCase()}</T>
    </View>
  );
}

// One quiet pill under a reply instead of a wall of links. Tapping it slides
// up the full list.
export function SourcesPill({ sources }: { sources: Source[] }) {
  const t = useTheme();
  const router = useRouter();
  const sites = [...new Set(sources.map((s) => s.site))];
  return (
    <Press
      haptic="select"
      onPress={() => router.push({ pathname: '/sources', params: { list: JSON.stringify(sources) } })}
      accessibilityRole="button"
      accessibilityLabel={sources.length === 1 ? '1 source' : `${sources.length} sources`}
      style={{ alignSelf: 'flex-start', flexDirection: 'row', alignItems: 'center', gap: 8, height: 36, paddingLeft: 8, paddingRight: 14, borderRadius: 18, backgroundColor: t.sunken }}>
      <View style={{ flexDirection: 'row' }}>
        {sites.slice(0, 3).map((s, i) => (
          <SiteTile key={s} site={s} index={i} />
        ))}
      </View>
      <T v="callout" tone="ink2" style={{ fontWeight: '500' }}>
        {sources.length === 1 ? '1 source' : `${sources.length} sources`}
      </T>
    </Press>
  );
}
