import Animated, { useReducedMotion } from 'react-native-reanimated';
import Svg, { Path } from 'react-native-svg';
import { useTheme } from '@/theme';

// aanya's mark: a four-point spark. Still when she is idle, breathing while
// she works. It is the only thing in the app that moves on its own.
const breathe = { from: { transform: [{ scale: 0.86 }], opacity: 0.55 }, to: { transform: [{ scale: 1.08 }], opacity: 1 } };
const fade = { from: { opacity: 0.45 }, to: { opacity: 1 } };

export function Spark({ size = 22, live = false, color }: { size?: number; live?: boolean; color?: string }) {
  const t = useTheme();
  const reduced = useReducedMotion();
  return (
    <Animated.View
      style={[
        { width: size, height: size },
        live
          ? ({
              animationName: reduced ? fade : breathe,
              animationDuration: 1100,
              animationIterationCount: 'infinite',
              animationDirection: 'alternate',
              animationTimingFunction: 'ease-in-out',
            } as any)
          : null,
      ]}>
      <Svg width={size} height={size} viewBox="0 0 24 24">
        <Path d="M12 1.5c.9 5.6 4.9 9.6 10.5 10.5-5.6.9-9.6 4.9-10.5 10.5C11.1 16.9 7.1 12.9 1.5 12 7.1 11.1 11.1 7.1 12 1.5Z" fill={color ?? t.ember} />
      </Svg>
    </Animated.View>
  );
}
