import * as Haptics from 'expo-haptics';
import { useState, type ReactNode } from 'react';
import { Platform, Pressable, StyleSheet, Text as RNText, View, type PressableProps, type StyleProp, type TextProps, type ViewStyle } from 'react-native';
import Animated, { useReducedMotion } from 'react-native-reanimated';
import { useSafeAreaInsets } from 'react-native-safe-area-context';
import { EASE_OUT, font, radius, space, useTheme } from '@/theme';
import { Icon } from './Icon';

const APressable = Animated.createAnimatedComponent(Pressable);

// Press feedback on the way down, the action on the way up. A CSS transition
// on the UI thread: a press is a two-state change, not a gesture.
export function Press({
  children,
  style,
  haptic,
  onPress,
  dim = false,
  ...rest
}: PressableProps & { children: ReactNode; style?: StyleProp<ViewStyle>; haptic?: 'light' | 'select'; dim?: boolean }) {
  const reduced = useReducedMotion();
  const [pressed, setPressed] = useState(false);
  return (
    <APressable
      {...rest}
      onPressIn={(e) => {
        setPressed(true);
        rest.onPressIn?.(e);
      }}
      onPressOut={(e) => {
        setPressed(false);
        rest.onPressOut?.(e);
      }}
      hitSlop={rest.hitSlop ?? 6}
      pressRetentionOffset={12}
      onPress={(e) => {
        if (haptic === 'light') Haptics.impactAsync(Haptics.ImpactFeedbackStyle.Light).catch(() => {});
        if (haptic === 'select') Haptics.selectionAsync().catch(() => {});
        onPress?.(e);
      }}
      style={[
        style,
        {
          opacity: rest.disabled ? 0.4 : pressed && (dim || reduced) ? 0.6 : 1,
          transform: [{ scale: pressed && !reduced && !dim ? 0.97 : 1 }],
          transitionProperty: ['transform', 'opacity'],
          transitionDuration: 130,
          transitionTimingFunction: EASE_OUT,
        } as any,
      ]}>
      {children}
    </APressable>
  );
}

type Variant = 'display' | 'title' | 'heading' | 'body' | 'callout' | 'caption';
const sizes: Record<Variant, { fontSize: number; lineHeight: number; letterSpacing?: number; fontFamily?: string; fontWeight?: any }> = {
  display: { fontSize: 34, lineHeight: 38, letterSpacing: -0.9, fontFamily: font.display },
  title: { fontSize: 24, lineHeight: 29, letterSpacing: -0.5, fontFamily: font.display },
  heading: { fontSize: 17, lineHeight: 22, fontWeight: '600', letterSpacing: -0.2 },
  body: { fontSize: 17, lineHeight: 25, letterSpacing: -0.2 },
  callout: { fontSize: 15, lineHeight: 21, letterSpacing: -0.1 },
  caption: { fontSize: 13, lineHeight: 17 },
};

export function T({ v = 'body', tone = 'ink', style, ...rest }: TextProps & { v?: Variant; tone?: 'ink' | 'ink2' | 'ink3' | 'ember' | 'danger' | 'onEmber' }) {
  const t = useTheme();
  return <RNText {...rest} style={[sizes[v], { color: t[tone] }, style]} />;
}

export function Card({ children, style }: { children: ReactNode; style?: StyleProp<ViewStyle> }) {
  const t = useTheme();
  return (
    <View style={[{ backgroundColor: t.surface, borderRadius: radius.lg, borderWidth: StyleSheet.hairlineWidth, borderColor: t.line }, style]}>{children}</View>
  );
}

export function Row({
  title,
  detail,
  right,
  onPress,
  last,
  danger,
}: {
  title: string;
  detail?: string;
  right?: ReactNode;
  onPress?: () => void;
  last?: boolean;
  danger?: boolean;
}) {
  const t = useTheme();
  const body = (
    <View style={{ minHeight: 52, paddingVertical: 12, paddingHorizontal: space.lg, flexDirection: 'row', alignItems: 'center', gap: space.md }}>
      <View style={{ flex: 1, gap: 2 }}>
        <T v="body" tone={danger ? 'danger' : 'ink'} numberOfLines={1}>
          {title}
        </T>
        {detail ? (
          <T v="caption" tone="ink3" numberOfLines={2}>
            {detail}
          </T>
        ) : null}
      </View>
      {right ?? (onPress && !danger ? <Icon name="chevron" color={t.ink3} size={16} /> : null)}
    </View>
  );
  return (
    <View>
      {onPress ? (
        <Press dim onPress={onPress} accessibilityRole="button">
          {body}
        </Press>
      ) : (
        body
      )}
      {!last ? <View style={{ height: StyleSheet.hairlineWidth, backgroundColor: t.line, marginLeft: space.lg }} /> : null}
    </View>
  );
}

export function Button({ label, onPress, kind = 'primary', busy, disabled }: { label: string; onPress: () => void; kind?: 'primary' | 'quiet'; busy?: boolean; disabled?: boolean }) {
  const t = useTheme();
  const primary = kind === 'primary';
  return (
    <Press
      haptic="light"
      disabled={disabled || busy}
      onPress={onPress}
      accessibilityRole="button"
      style={{
        height: 52,
        borderRadius: radius.md,
        alignItems: 'center',
        justifyContent: 'center',
        backgroundColor: primary ? t.ink : 'transparent',
      }}>
      <T v="heading" style={{ color: primary ? t.bg : t.ink2 }}>
        {busy ? 'One moment…' : label}
      </T>
    </Press>
  );
}

export function Empty({ title, body }: { title: string; body: string }) {
  return (
    <View style={{ paddingVertical: 56, paddingHorizontal: space.xxl, alignItems: 'center', gap: space.sm }}>
      <T v="heading" style={{ textAlign: 'center' }}>
        {title}
      </T>
      <T v="callout" tone="ink3" style={{ textAlign: 'center' }}>
        {body}
      </T>
    </View>
  );
}

// Space above a tab's title. On iOS the scroll view already keeps clear of the
// status bar (contentInsetAdjustmentBehavior="automatic"), so adding the safe
// area again leaves a tall empty band. Android and web need it added here.
export function useTopPad() {
  const insets = useSafeAreaInsets();
  return Platform.OS === 'ios' ? 12 : insets.top + 20;
}
