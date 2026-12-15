import { Image } from 'expo-image';
import { useVideoPlayer, VideoView } from 'expo-video';
import { useEffect, useState, type ReactNode } from 'react';
import { FlatList, Modal, Platform, ScrollView, useWindowDimensions, View } from 'react-native';
import { Gesture, GestureDetector, GestureHandlerRootView } from 'react-native-gesture-handler';
import Animated, { useAnimatedStyle, useSharedValue, withSpring } from 'react-native-reanimated';
import { scheduleOnRN } from 'react-native-worklets';
import { useSafeAreaInsets } from 'react-native-safe-area-context';
import { WebView } from 'react-native-webview';
import { API_URL, api, authHeaders } from '@/lib/api';
import type { Att } from '@/lib/chatData';
import { useTheme } from '@/theme';
import { Icon } from './Icon';
import { Spark } from './Spark';
import { Press, T } from './ui';

type Look = { kind: 'pages'; pages: [number, number][]; cut?: boolean } | { kind: 'text' | 'web'; text: string; cut?: boolean } | { kind: 'none'; why?: string };
const isAudio = (a: Att) => a.type.startsWith('audio/') || /\.(mp3|m4a|wav|aac|ogg)$/i.test(a.name);

// Pinch to look closer, drag while close, double tap in and out. Below normal
// size it springs back, and while not zoomed the page scrolls as usual.
export function Zoom({ children, onZoom }: { children: ReactNode; onZoom?: (close: boolean) => void }) {
  const scale = useSharedValue(1);
  const x = useSharedValue(0);
  const y = useSharedValue(0);
  const s0 = useSharedValue(1);
  const x0 = useSharedValue(0);
  const y0 = useSharedValue(0);
  const [close, setClose] = useState(false);
  const tell = (on: boolean) => {
    setClose(on);
    onZoom?.(on);
  };
  const settle = { duration: 320, dampingRatio: 1 };
  const reset = () => {
    'worklet';
    scale.set(withSpring(1, settle));
    x.set(withSpring(0, settle));
    y.set(withSpring(0, settle));
    scheduleOnRN(tell, false);
  };
  const pinch = Gesture.Pinch()
    .onStart(() => s0.set(scale.get()))
    .onUpdate((e) => scale.set(Math.min(6, Math.max(0.8, s0.get() * e.scale))))
    .onEnd(() => {
      if (scale.get() < 1.05) reset();
      else scheduleOnRN(tell, true);
    });
  const pan = Gesture.Pan()
    .enabled(close)
    .onStart(() => {
      x0.set(x.get());
      y0.set(y.get());
    })
    .onUpdate((e) => {
      x.set(x0.get() + e.translationX);
      y.set(y0.get() + e.translationY);
    });
  const twice = Gesture.Tap().numberOfTaps(2).onEnd(() => {
    if (scale.get() > 1.05) return reset();
    scale.set(withSpring(2.5, settle));
    scheduleOnRN(tell, true);
  });
  const style = useAnimatedStyle(() => ({ transform: [{ translateX: x.get() }, { translateY: y.get() }, { scale: scale.get() }] }));
  return (
    <GestureDetector gesture={Gesture.Simultaneous(pinch, pan, twice)}>
      <Animated.View style={[{ flex: 1 }, style]}>{children}</Animated.View>
    </GestureDetector>
  );
}

function Pages({ a, look }: { a: Att; look: Extract<Look, { kind: 'pages' }> }) {
  const { width } = useWindowDimensions();
  const [close, setClose] = useState(false);
  const [at, setAt] = useState(1);
  const w = width - 20;
  return (
    <View style={{ flex: 1, overflow: 'hidden' }}>
      <Zoom onZoom={setClose}>
        <FlatList
          data={look.pages}
          keyExtractor={(_, i) => String(i)}
          scrollEnabled={!close}
          initialNumToRender={2}
          windowSize={5}
          contentContainerStyle={{ padding: 10, gap: 10, flexGrow: 1, justifyContent: 'center' }}
          onViewableItemsChanged={({ viewableItems }) => viewableItems[0] && setAt((viewableItems[0].index ?? 0) + 1)}
          renderItem={({ item: [pw, ph], index }) => (
            <Image source={{ uri: `${API_URL}/files/${a.id}/preview/${index + 1}`, headers: authHeaders() }} contentFit="contain" transition={120}
              style={{ width: w, height: (w * ph) / pw, backgroundColor: '#fff', borderRadius: 6 }} />
          )}
        />
      </Zoom>
      {look.pages.length > 1 ? (
        <View pointerEvents="none" style={{ position: 'absolute', bottom: 12, alignSelf: 'center', backgroundColor: 'rgba(0,0,0,0.6)', borderRadius: 14, paddingHorizontal: 12, paddingVertical: 5 }}>
          <T v="caption" style={{ color: '#fff' }}>{at} of {look.pages.length}{look.cut ? '+' : ''}</T>
        </View>
      ) : null}
    </View>
  );
}

function Sound({ a }: { a: Att }) {
  const player = useVideoPlayer({ uri: a.uri || `${API_URL}/files/${a.id}`, headers: a.uri ? undefined : authHeaders() } as any);
  return (
    <View style={{ flex: 1, alignItems: 'center', justifyContent: 'center', gap: 20, padding: 20 }}>
      <T v="heading" style={{ color: '#fff', textAlign: 'center' }}>{a.name}</T>
      <VideoView player={player} nativeControls style={{ width: '100%', height: 120 }} />
    </View>
  );
}

// Anything she made or you sent, opened inside the app. Save or share stays one
// tap away at the bottom, for when it is wanted elsewhere.
export function FilePreview({ a, onClose, onShare, sharing }: { a: Att; onClose: () => void; onShare: () => void; sharing: boolean }) {
  const t = useTheme();
  const insets = useSafeAreaInsets();
  const [look, setLook] = useState<Look | null>(null);
  const [tries, setTries] = useState(0);
  const [problem, setProblem] = useState(false);
  const image = a.type.startsWith('image/');
  const direct = image || isAudio(a);

  useEffect(() => {
    if (direct) return;
    let on = true;
    setProblem(false);
    api<Look>(`/files/${a.id}/preview`, { timeoutMs: 90000 })
      .then((r) => on && setLook(r))
      .catch(() => on && setProblem(true));
    return () => {
      on = false;
    };
  }, [a.id, direct, tries]);

  const round = { width: 44, height: 44, borderRadius: 22, backgroundColor: 'rgba(255,255,255,0.14)', alignItems: 'center', justifyContent: 'center' } as const;
  const say = (title: string, more?: string) => (
    <View style={{ flex: 1, alignItems: 'center', justifyContent: 'center', gap: 10, padding: 32 }}>
      <Icon name="file" color="#fff" size={44} weight={1.4} />
      <T v="heading" style={{ color: '#fff', textAlign: 'center' }}>{title}</T>
      {more ? <T v="callout" style={{ color: 'rgba(255,255,255,0.65)', textAlign: 'center' }}>{more}</T> : null}
    </View>
  );

  return (
    <Modal visible transparent animationType="fade" onRequestClose={onClose} statusBarTranslucent>
      <GestureHandlerRootView style={{ flex: 1, backgroundColor: 'rgba(8,9,12,0.97)', paddingTop: insets.top + 6, paddingBottom: insets.bottom + 10 }}>
        <View style={{ flexDirection: 'row', alignItems: 'center', gap: 12, paddingHorizontal: 14, paddingBottom: 8 }}>
          <T v="callout" numberOfLines={1} style={{ flex: 1, color: '#fff', fontWeight: '600' }}>{a.name}</T>
          <Press onPress={onClose} accessibilityLabel="Close" style={round}>
            <Icon name="close" color="#fff" size={18} weight={2.4} />
          </Press>
        </View>
        {image ? (
          <View style={{ flex: 1, overflow: 'hidden' }}>
            <Zoom>
              <Image source={a.uri ? { uri: a.uri } : { uri: `${API_URL}/files/${a.id}`, headers: authHeaders() }} contentFit="contain" style={{ flex: 1, margin: 8 }} />
            </Zoom>
          </View>
        ) : isAudio(a) ? (
          <Sound a={a} />
        ) : problem ? (
          <View style={{ flex: 1 }}>
            {say("Couldn't load the preview", 'Check your connection, or save it and open it in another app.')}
            <Press onPress={() => setTries((n) => n + 1)} style={[round, { width: undefined, paddingHorizontal: 22, alignSelf: 'center' }]}>
              <T style={{ color: '#fff', fontWeight: '600' }}>Try again</T>
            </Press>
          </View>
        ) : !look ? (
          <View style={{ flex: 1, alignItems: 'center', justifyContent: 'center', gap: 14 }}>
            <Spark size={34} live />
            <T v="callout" style={{ color: 'rgba(255,255,255,0.65)' }}>Opening…</T>
          </View>
        ) : look.kind === 'pages' ? (
          <Pages a={a} look={look} />
        ) : look.kind === 'web' && Platform.OS !== 'web' ? (
          <WebView source={{ html: look.text }} originWhitelist={['about:*']} javaScriptEnabled domStorageEnabled={false} allowFileAccess={false} setSupportMultipleWindows={false}
            style={{ flex: 1, backgroundColor: '#fff' }} />
        ) : look.kind === 'text' || look.kind === 'web' ? (
          <ScrollView style={{ flex: 1, marginHorizontal: 10, borderRadius: 12, backgroundColor: t.surface }} contentContainerStyle={{ padding: 16 }}>
            <T v="callout" selectable style={{ fontFamily: Platform.OS === 'ios' ? 'Menlo' : 'monospace', fontSize: 13, lineHeight: 19 }}>{look.text}</T>
            {look.cut ? <T v="caption" tone="ink3" style={{ paddingTop: 12 }}>Only the beginning is shown.</T> : null}
          </ScrollView>
        ) : (
          say("This kind of file can't be shown here", 'Open it in another app instead.')
        )}
        <Press haptic="light" onPress={onShare} accessibilityLabel="Save, share or open in another app"
          style={{ height: 46, paddingHorizontal: 24, borderRadius: 23, backgroundColor: 'rgba(255,255,255,0.14)', alignItems: 'center', justifyContent: 'center', alignSelf: 'center', marginTop: 10 }}>
          <T v="heading" style={{ color: '#fff' }}>{sharing ? 'One moment…' : 'Save or share'}</T>
        </Press>
      </GestureHandlerRootView>
    </Modal>
  );
}
