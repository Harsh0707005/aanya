import { useLocalSearchParams } from 'expo-router';
import { ScrollView, Text } from 'react-native';
import { T } from '@/components/ui';
import { space, useTheme } from '@/theme';

// The whole message as plain selectable text, for copying just a part of it.
export default function SelectText() {
  const t = useTheme();
  const p = useLocalSearchParams<{ text: string }>();
  return (
    <ScrollView contentContainerStyle={{ padding: space.xl, paddingTop: 30, gap: space.md }}>
      <T v="title">Select text</T>
      <Text selectable style={{ fontSize: 17, lineHeight: 26, color: t.ink }}>
        {String(p.text || '')}
      </Text>
    </ScrollView>
  );
}
