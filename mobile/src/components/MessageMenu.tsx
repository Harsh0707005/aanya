import { BlurView } from 'expo-blur';
import { type ReactNode } from 'react';
import { Dimensions, Modal, Pressable, StyleSheet, View } from 'react-native';
import Animated, { useReducedMotion } from 'react-native-reanimated';
import { useSafeAreaInsets } from 'react-native-safe-area-context';
import { EASE_OUT, useTheme } from '@/theme';
import { Icon } from './Icon';
import { T } from './ui';

export type MenuAction = { label: string; icon: string; onPress: () => void };
// Where the finger was, and where the held message sits on screen.
export type MenuAt = { x: number; y: number; mine: boolean; rect?: { x: number; y: number; w: number; h: number } };

const WIDTH = 228;
const ROW = 50;
const appear = { from: { opacity: 0, transform: [{ scale: 0.9 }] }, to: { opacity: 1, transform: [{ scale: 1 }] } };
const fade = { from: { opacity: 0 }, to: { opacity: 1 } };
const lift = { from: { transform: [{ scale: 1 }] }, to: { transform: [{ scale: 1.025 }] } };

// The menu for a held message. It opens where the finger is, over a softly
// blurred and dimmed chat, and grows out of that point so it is clear which
// message it belongs to. Tapping anywhere else closes it.
export function MessageMenu({ at, actions, onClose, preview }: { at: MenuAt | null; actions: MenuAction[]; onClose: () => void; preview?: ReactNode }) {
  const t = useTheme();
  const insets = useSafeAreaInsets();
  const reduced = useReducedMotion();
  if (!at) return null;
  const screen = Dimensions.get('window');
  const height = actions.length * ROW + 12;
  // The held message stays sharp above the blur, lifted a touch. It is only
  // shown whole: one taller than the space left for it is left in the blur and
  // the menu opens at the finger instead.
  const r = at.rect;
  const floor = screen.height - insets.bottom - 12;
  const fits = !!r && r.y >= insets.top && r.y + r.h <= floor;
  const lifted = fits && !!preview;
  let below: boolean;
  let top: number;
  if (lifted && r!.y + r!.h + 10 + height <= floor) {
    below = true;
    top = r!.y + r!.h + 10;
  } else if (lifted && r!.y - 10 - height >= insets.top) {
    below = false;
    top = r!.y - 10 - height;
  } else {
    below = at.y + 14 + height < floor;
    top = below ? at.y + 14 : Math.max(insets.top + 8, at.y - 14 - height);
  }
  const anchorX = lifted ? (at.mine ? r!.x + r!.w : r!.x) : at.x;
  const left = Math.min(Math.max(12, at.mine ? anchorX - WIDTH : lifted ? anchorX : anchorX - 24), screen.width - WIDTH - 12);
  const origin = `${at.mine ? 'right' : 'left'} ${below ? 'top' : 'bottom'}`;
  const motion = (frames: object, ms: number) => ({ animationName: frames, animationDuration: ms, animationTimingFunction: EASE_OUT, animationFillMode: 'both' }) as any;
  return (
    <Modal transparent visible animationType="none" onRequestClose={onClose} statusBarTranslucent>
      <Pressable style={StyleSheet.absoluteFill} onPress={onClose} accessibilityLabel="Close menu">
        <Animated.View style={[StyleSheet.absoluteFill, motion(fade, 160)]}>
          <BlurView intensity={18} tint={t.dark ? 'dark' : 'light'} style={StyleSheet.absoluteFill} />
          <View style={[StyleSheet.absoluteFill, { backgroundColor: t.dark ? 'rgba(0,0,0,0.28)' : 'rgba(20,22,28,0.12)' }]} />
        </Animated.View>
      </Pressable>
      {lifted ? (
        <Animated.View
          pointerEvents="none"
          style={[
            { position: 'absolute', left: r!.x - 8, top: r!.y - 6, width: r!.w + 16, paddingHorizontal: 8, paddingVertical: 6, borderRadius: 18, backgroundColor: at.mine ? 'transparent' : t.bg,
              shadowColor: '#000', shadowOpacity: t.dark ? 0.45 : 0.14, shadowRadius: 18, shadowOffset: { width: 0, height: 8 } } as any,
            reduced ? null : motion(lift, 200),
          ]}>
          {preview}
        </Animated.View>
      ) : null}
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
