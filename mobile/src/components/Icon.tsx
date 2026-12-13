import Svg, { Path } from 'react-native-svg';

// A handful of line icons drawn the same on iOS, Android and web, so the
// message box never falls back to an emoji.
const paths: Record<string, string[]> = {
  plus: ['M12 5v14', 'M5 12h14'],
  up: ['M12 19V5', 'M6 11l6-6 6 6'],
  mic: ['M12 3a3 3 0 0 0-3 3v5a3 3 0 0 0 6 0V6a3 3 0 0 0-3-3Z', 'M6 11a6 6 0 0 0 12 0', 'M12 17v4'],
  stop: ['M7 7h10v10H7z'],
  chevron: ['M9 6l6 6-6 6'],
  close: ['M6 6l12 12', 'M18 6L6 18'],
  check: ['M5 12.5l4.5 4.5L19 7.5'],
  search: ['M11 18a7 7 0 1 0 0-14 7 7 0 0 0 0 14Z', 'M20 20l-3.6-3.6'],
};

export function Icon({ name, color, size = 22, weight = 2 }: { name: keyof typeof paths | string; color: string; size?: number; weight?: number }) {
  return (
    <Svg width={size} height={size} viewBox="0 0 24 24" fill={name === 'stop' ? color : 'none'}>
      {(paths[name] || []).map((d) => (
        <Path key={d} d={d} stroke={color} strokeWidth={weight} strokeLinecap="round" strokeLinejoin="round" />
      ))}
    </Svg>
  );
}
