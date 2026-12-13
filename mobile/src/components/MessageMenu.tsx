import { BlurView } from 'expo-blur';
import { Dimensions, Modal, Pressable, StyleSheet, View } from 'react-native';
import Animated, { useReducedMotion } from 'react-native-reanimated';
import { useSafeAreaInsets } from 'react-native-safe-area-context';
import { EASE_OUT, useTheme } from '@/theme';
import { Icon } from './Icon';
import { T } from './ui';

export type MenuAction = { label: string; icon: string; onPress: () => void };
export type MenuAt = { x: number; y: number; mine: boolean };

const WIDTH = 228;
const ROW = 50;
const appear = { from: { opacity: 0, transform: [{ scale: 0.9 }] }, to: { opacity: 1, transform: [{ scale: 1 }] } };
const fade = { from: { opacity: 0 }, to: { opacity: 1 } };

// The menu for a held message. It opens where the finger is, over a softly
// blurred and dimmed chat, and grows out of that point so it is clear which
// message it belongs to. Tapping anywhere else closes it.
export function MessageMenu({ at, actions, onClose }: { at: MenuAt | null; actions: MenuAction[]; onClose: () => void }) {
  const t = useTheme();
  const insets = useSafeAreaInsets();
  const reduced = useReducedMotion();
  if (!at) return null;
  const screen = Dimensions.get('window');
  const height = actions.length * ROW + 12;
  const below = at.y + 14 + height < screen.height - insets.bottom - 12;
  const top = below ? at.y + 14 : Math.max(insets.top + 8, at.y - 14 - height);
  const left = Math.min(Math.max(12, at.mine ? at.x - WIDTH + 24 : at.x - 24), screen.width - WIDTH - 12);
  const origin = `${at.x < left + WIDTH / 2 ? 'left' : 'right'} ${below ? 'top' : 'bottom'}`;
  const motion = (frames: object, ms: number) => ({ animationName: frames, animationDuration: ms, animationTimingFunction: EASE_OUT, animationFillMode: 'both' }) as any;
  return (
    <Modal transparent visible animationType="none" onRequestClose={onClose} statusBarTranslucent>
      <Pressable style={StyleSheet.absoluteFill} onPress={onClose} accessibilityLabel="Close menu">
        <Animated.View style={[StyleSheet.absoluteFill, motion(fade, 160)]}>
          <BlurView intensity={18} tint={t.dark ? 'dark' : 'light'} style={StyleSheet.absoluteFill} />
          <View style={[StyleSheet.absoluteFill, { backgroundColor: t.dark ? 'rgba(0,0,0,0.28)' : 'rgba(20,22,28,0.12)' }]} />
        </Animated.View>
      </Pressable>
      <Animated.View
        accessibilityRole="menu"
        style={[
          { position: 'absolute', top, left, width: WIDTH, borderRadius: 22, paddingVertical: 6, backgroundColor: t.surface, borderWidth: StyleSheet.hairlineWidth, borderColor: t.line, transformOrigin: origin,
            shadowColor: '#000', shadowOpacity: t.dark ? 0.5 : 0.16, shadowRadius: 24, shadowOffset: { width: 0, height: 10 }, elevation: 12 } as any,
          motion(reduced ? fade : appear, 180),
        ]}>
        {actions.map((a) => (
          <Pressable
            key={a.label}
            accessibilityRole="menuitem"
            onPress={() => {
              onClose();
              a.onPress();
            }}
            style={({ pressed }) => ({ height: ROW, paddingHorizontal: 18, flexDirection: 'row', alignItems: 'center', gap: 14, backgroundColor: pressed ? t.sunken : 'transparent' })}>
            <Icon name={a.icon} color={t.ink} size={21} weight={1.8} />
            <T style={{ fontWeight: '500' }}>{a.label}</T>
          </Pressable>
        ))}
      </Animated.View>
    </Modal>
  );
}
