import { BricolageGrotesque_500Medium, BricolageGrotesque_600SemiBold, useFonts } from '@expo-google-fonts/bricolage-grotesque';
import { Stack, useRouter, useSegments } from 'expo-router';
import { StatusBar } from 'expo-status-bar';
import * as SystemUI from 'expo-system-ui';
import { useEffect, useState } from 'react';
import { View } from 'react-native';
import { GestureHandlerRootView } from 'react-native-gesture-handler';
import { KeyboardProvider } from 'react-native-keyboard-controller';
import { useReducedMotion } from 'react-native-reanimated';
import { Spark } from '@/components/Spark';
import { AuthProvider, useAuth } from '@/lib/auth';
import { useTheme } from '@/theme';

function Gate() {
  const t = useTheme();
  const { ready, user } = useAuth();
  const segments = useSegments();
  const router = useRouter();
  const reduced = useReducedMotion();
  // The heading font is a nicety. If it fails to load, or takes more than a
  // couple of seconds, carry on with the system font and never sit on the launch screen.
  const [fontsLoaded, fontError] = useFonts({ BricolageGrotesque_500Medium, BricolageGrotesque_600SemiBold });
  const [waited, setWaited] = useState(false);
  useEffect(() => {
    const timer = setTimeout(() => setWaited(true), 2500);
    return () => clearTimeout(timer);
  }, []);
  const fonts = fontsLoaded || !!fontError || waited;

  useEffect(() => {
    SystemUI.setBackgroundColorAsync(t.bg).catch(() => {});
  }, [t.bg]);

  useEffect(() => {
    if (!ready) return;
    const onSignIn = segments[0] === 'sign-in';
    if (!user && !onSignIn) router.replace('/sign-in');
    if (user && onSignIn) router.replace('/');
  }, [ready, user, segments, router]);

  if (!ready || !fonts) {
    return (
      <View style={{ flex: 1, backgroundColor: t.bg, alignItems: 'center', justifyContent: 'center' }}>
        <Spark size={56} live />
      </View>
    );
  }
  const sheet = { presentation: 'formSheet' as const, sheetGrabberVisible: true, sheetCornerRadius: 26, headerShown: false, contentStyle: { backgroundColor: t.bg } };
  return (
    <>
      <StatusBar style={t.dark ? 'light' : 'dark'} />
      <Stack
        screenOptions={{
          headerShadowVisible: false,
          headerStyle: { backgroundColor: t.bg },
          headerTintColor: t.ink,
          headerTitleStyle: { fontWeight: '600', fontSize: 17 },
          headerBackButtonDisplayMode: 'minimal',
          contentStyle: { backgroundColor: t.bg },
          animation: reduced ? 'fade' : 'default',
        }}>
        {/* The title is what the back button's hold menu shows for this level. */}
        <Stack.Screen name="(tabs)" options={{ headerShown: false, title: 'aanya' }} />
        <Stack.Screen name="sign-in" options={{ headerShown: false, animation: 'fade' }} />
        <Stack.Screen name="chat/[id]" options={{ title: '' }} />
        <Stack.Screen name="apps" options={{ title: 'Your apps' }} />
        <Stack.Screen name="watching" options={{ title: 'Keeping an eye on' }} />
        <Stack.Screen name="profile" options={{ title: 'About you' }} />
        <Stack.Screen name="edit-memory" options={{ ...sheet, sheetAllowedDetents: [0.6, 1] }} />
        <Stack.Screen name="select-text" options={{ ...sheet, sheetAllowedDetents: [0.6, 1] }} />
        <Stack.Screen name="help" options={{ title: 'Help' }} />
        <Stack.Screen name="sources" options={{ ...sheet, sheetAllowedDetents: [0.5, 1] }} />
        <Stack.Screen name="app-detail" options={{ ...sheet, sheetAllowedDetents: [0.62, 1] }} />
      </Stack>
    </>
  );
}

export default function Root() {
  return (
    <GestureHandlerRootView style={{ flex: 1 }}>
      <KeyboardProvider>
        <AuthProvider>
          <Gate />
        </AuthProvider>
      </KeyboardProvider>
    </GestureHandlerRootView>
  );
}
