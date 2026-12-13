import Svg, { Path } from 'react-native-svg';

// A handful of line icons drawn the same on iOS, Android and web, so the
// message box never falls back to an emoji.
const paths: Record<string, string[]> = {
  plus: ['M12 5v14', 'M5 12h14'],
  up: ['M12 19V5', 'M6 11l6-6 6 6'],
  mic: ['M12 3a3 3 0 0 0-3 3v5a3 3 0 0 0 6 0V6a3 3 0 0 0-3-3Z', 'M6 11a6 6 0 0 0 12 0', 'M12 17v4'],
  stop: ['M7 7h10v10H7z'],
  chevron: ['M9 6l6 6-6 6'],
  photo: ['M5 5h14a1.5 1.5 0 0 1 1.5 1.5v11A1.5 1.5 0 0 1 19 19H5a1.5 1.5 0 0 1-1.5-1.5v-11A1.5 1.5 0 0 1 5 5Z', 'M4 16l4.5-4.5 4 4 2.5-2.5 5 5', 'M15.5 9.5h.01'],
  file: ['M7 3.5h6.5L18.5 8v11A1.5 1.5 0 0 1 17 20.5H7A1.5 1.5 0 0 1 5.5 19V5A1.5 1.5 0 0 1 7 3.5Z', 'M13.5 3.5V8h5'],
  paste: ['M9 5H7.5A1.5 1.5 0 0 0 6 6.5v12A1.5 1.5 0 0 0 7.5 20h9a1.5 1.5 0 0 0 1.5-1.5v-12A1.5 1.5 0 0 0 16.5 5H15', 'M9.5 3.5h5a.5.5 0 0 1 .5.5v2a.5.5 0 0 1-.5.5h-5A.5.5 0 0 1 9 6V4a.5.5 0 0 1 .5-.5Z'],
  copy: ['M9 9h9a1.5 1.5 0 0 1 1.5 1.5v9A1.5 1.5 0 0 1 18 21H9a1.5 1.5 0 0 1-1.5-1.5v-9A1.5 1.5 0 0 1 9 9Z', 'M16.5 9V5.5A1.5 1.5 0 0 0 15 4H6a1.5 1.5 0 0 0-1.5 1.5v9A1.5 1.5 0 0 0 6 16h1.5'],
  quote: ['M9 7H6.5A1.5 1.5 0 0 0 5 8.5V11a1.5 1.5 0 0 0 1.5 1.5H9V14a3 3 0 0 1-3 3', 'M19 7h-2.5A1.5 1.5 0 0 0 15 8.5V11a1.5 1.5 0 0 0 1.5 1.5H19V14a3 3 0 0 1-3 3', 'M9 7v5.5', 'M19 7v5.5'],
  select: ['M5 7V5h2', 'M17 5h2v2', 'M19 17v2h-2', 'M7 19H5v-2', 'M9 10h6', 'M9 14h4'],
  edit: ['M4 20l1-4L16.5 4.5a2.1 2.1 0 0 1 3 3L8 19l-4 1Z', 'M14.5 6.5l3 3'],
  help: ['M12 21a9 9 0 1 0 0-18 9 9 0 0 0 0 18Z', 'M9.6 9.4a2.5 2.5 0 1 1 3.6 2.3c-.8.4-1.2 1-1.2 1.8', 'M12 17h.01'],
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
