import { View } from 'react-native';
import Animated, { useReducedMotion } from 'react-native-reanimated';
import Svg, { Circle, Path } from 'react-native-svg';
import { useTheme } from '@/theme';

// aanya's own mark, drawn from the logo: one ember point with four threads
// running out of it, one person's request becoming several pieces of work.
// Still when she is idle. While she works the threads go out one after
// another and come back, which is the only thing in the app that moves on
// its own.
const THREADS = [
  'M14.5 22.6C24 22 27 9 40 8.5',
  'M14.5 23.6C26 23.4 30 19.5 44 19.5',
  'M14.5 24.6C26 25 30 29.5 40 29.5',
  'M14.5 25.6C23 27 26 40 39 40',
];
const reach = { from: { opacity: 0.18 }, to: { opacity: 1 } };
const glow = { from: { opacity: 0.5 }, to: { opacity: 1 } };

// `once` is the launch: the threads reach out one after another, a single time, and stay.
export function Spark({ size = 22, live = false, once = false, color }: { size?: number; live?: boolean; once?: boolean; color?: string }) {
  const t = useTheme();
  const reduced = useReducedMotion();
  const weight = size < 18 ? 2.6 : size < 30 ? 2 : 1.7;
  const thread = (d: string) => (
    <Svg width={size} height={size} viewBox="0 0 48 48" style={{ position: 'absolute' }}>
      <Path d={d} stroke={color ?? t.ink} strokeWidth={weight} strokeLinecap="round" fill="none" />
    </Svg>
  );
  const loop = (delay: number, frames: object) =>
    ({ animationName: frames, animationDuration: 900, animationDelay: delay, animationIterationCount: 'infinite', animationDirection: 'alternate', animationTimingFunction: 'ease-in-out' }) as any;
  const draw = (delay: number) =>
    ({ animationName: { from: { opacity: 0, transform: [{ scale: 0.96 }] }, to: { opacity: 1, transform: [{ scale: 1 }] } }, animationDuration: 420, animationDelay: delay, animationIterationCount: 1, animationFillMode: 'both', animationTimingFunction: 'ease-out' }) as any;
  return (
    <Animated.View style={[{ width: size, height: size }, live && reduced ? loop(0, glow) : null]} accessibilityElementsHidden importantForAccessibility="no-hide-descendants">
      {THREADS.map((d, i) =>
        (live || once) && !reduced ? (
          <Animated.View key={d} style={[{ position: 'absolute', width: size, height: size }, once ? draw(120 + i * 110) : loop(i * 150, reach)]}>
            {thread(d)}
          </Animated.View>
        ) : (
          <View key={d} style={{ position: 'absolute', width: size, height: size }}>
            {thread(d)}
          </View>
        ),
      )}
      <Svg width={size} height={size} viewBox="0 0 48 48" style={{ position: 'absolute' }}>
        <Circle cx={9} cy={24} r={4.6} fill={t.ember} />
      </Svg>
    </Animated.View>
  );
}
