import { useEffect, useState } from 'react';
import { View, type DimensionValue } from 'react-native';
import Animated from 'react-native-reanimated';
import { space, useTheme } from '@/theme';

// Placeholders in the shape of what is about to appear, so a screen that is
// waiting on the server reads as "loading this" and not as empty. They only
// show after a short beat (a fast answer never flashes them) and pulse by
// opacity alone, which is also what Reduce Motion wants.
const pulse = { from: { opacity: 0.45 }, to: { opacity: 1 } };

function useLate(ms = 160) {
  const [show, setShow] = useState(false);
  useEffect(() => {
    const timer = setTimeout(() => setShow(true), ms);
    return () => clearTimeout(timer);
  }, [ms]);
  return show;
}

function Bar({ w, h = 14, r = 7 }: { w: DimensionValue; h?: number; r?: number }) {
  const t = useTheme();
  return <View style={{ width: w, height: h, borderRadius: r, backgroundColor: t.dark ? '#22252c' : '#e4e7ec' }} />;
}

function Pulse({ children, label }: { children: React.ReactNode; label: string }) {
  return (
    <Animated.View
      accessible
      accessibilityLabel={label}
      style={{ animationName: pulse, animationDuration: 900, animationIterationCount: 'infinite', animationDirection: 'alternate', animationTimingFunction: 'ease-in-out' } as any}>
      {children}
    </Animated.View>
  );
}

// A conversation: a question on the right, an answer on the left, twice.
export function ChatSkeleton() {
  const show = useLate();
  if (!show) return null;
  return (
    <Pulse label="Loading this chat">
      <View style={{ gap: space.xl }}>
        <View style={{ alignSelf: 'flex-end' }}><Bar w={210} h={42} r={21} /></View>
        <View style={{ gap: 10 }}><Bar w="92%" /><Bar w="84%" /><Bar w="58%" /></View>
        <View style={{ alignSelf: 'flex-end' }}><Bar w={150} h={42} r={21} /></View>
        <View style={{ gap: 10 }}><Bar w="88%" /><Bar w="94%" /><Bar w="72%" /><Bar w="40%" /></View>
      </View>
    </Pulse>
  );
}

// A list of rows: a title line and a smaller line under it, with an optional
// square on the left for lists that lead with a logo.
export function RowsSkeleton({ rows = 6, tile = false, inset = space.gutter }: { rows?: number; tile?: boolean; inset?: number }) {
  const show = useLate();
  if (!show) return null;
  const widths: DimensionValue[] = ['62%', '78%', '48%', '70%', '56%', '82%', '44%', '66%'];
  return (
    <Pulse label="Loading">
      <View style={{ paddingHorizontal: inset }}>
        {Array.from({ length: rows }, (_, i) => (
          <View key={i} style={{ flexDirection: 'row', alignItems: 'center', gap: space.md, paddingVertical: 14 }}>
            {tile ? <Bar w={40} h={40} r={11} /> : null}
            <View style={{ flex: 1, gap: 8 }}>
              <Bar w={widths[i % widths.length]} h={15} />
              <Bar w="30%" h={11} r={5} />
            </View>
          </View>
        ))}
      </View>
    </Pulse>
  );
}
