import { useColorScheme } from 'react-native';
import { cubicBezier } from 'react-native-reanimated';

// One accent (ember, from the logo's spark). It marks the one live thing on a
// screen: the send button when ready, aanya's mark, a new note. Everything
// else is ink on cool paper.
const light = {
  bg: '#f5f6f8',
  surface: '#ffffff',
  sunken: '#eceef2',
  ink: '#15171c',
  ink2: '#4d535e',
  ink3: '#868c97',
  line: 'rgba(21,23,28,0.09)',
  ember: '#c2542d',
  emberSoft: 'rgba(194,84,45,0.10)',
  onEmber: '#ffffff',
  bubble: '#e6e9ee',
  danger: '#b3273a',
  scrim: 'rgba(10,11,14,0.32)',
};
const dark: typeof light = {
  bg: '#0d0e11',
  surface: '#17191e',
  sunken: '#111317',
  ink: '#f1f2f4',
  ink2: '#b3b8c1',
  ink3: '#7b818c',
  line: 'rgba(241,242,244,0.10)',
  ember: '#f0895e',
  emberSoft: 'rgba(240,137,94,0.14)',
  onEmber: '#1a0f0a',
  bubble: '#23262d',
  danger: '#f0707f',
  scrim: 'rgba(0,0,0,0.5)',
};

export type Theme = typeof light & { dark: boolean };

export function useTheme(): Theme {
  const scheme = useColorScheme();
  return scheme === 'dark' ? { ...dark, dark: true } : { ...light, dark: false };
}

export const font = {
  display: 'BricolageGrotesque_600SemiBold',
  displayMedium: 'BricolageGrotesque_500Medium',
};

export const space = { xs: 4, sm: 8, md: 12, lg: 16, xl: 20, xxl: 28, gutter: 20 };
export const radius = { sm: 10, md: 14, lg: 20, xl: 26, pill: 999 };

// Curves from the motion rules: strong ease-out for anything entering or
// answering a press, never ease-in.
export const EASE_OUT = cubicBezier(0.23, 1, 0.32, 1);
export const EASE_IN_OUT = cubicBezier(0.77, 0, 0.175, 1);
