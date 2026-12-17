import * as Haptics from 'expo-haptics';
import { Image } from 'expo-image';
import * as WebBrowser from 'expo-web-browser';
import { useRef, useState } from 'react';
import { ScrollView, TextInput, View } from 'react-native';
import { KeyboardLift } from '@/components/KeyboardLift';
import Animated, { FadeIn, FadeInDown, useReducedMotion } from 'react-native-reanimated';
import { useSafeAreaInsets } from 'react-native-safe-area-context';
import { Button, Press, T } from '@/components/ui';
import { ApiError, plainError } from '@/lib/api';
import { useAuth } from '@/lib/auth';
import { radius, space, useTheme } from '@/theme';

export default function SignIn() {
  const t = useTheme();
  const insets = useSafeAreaInsets();
  const reduced = useReducedMotion();
  const { signIn, signUp } = useAuth();
  const [mode, setMode] = useState<'in' | 'new'>('in');
  const [name, setName] = useState('');
  const [email, setEmail] = useState('');
  const [password, setPassword] = useState('');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [waiting, setWaiting] = useState(false);
  const emailRef = useRef<any>(null);
  const passRef = useRef<any>(null);

  const field = { height: 54, borderRadius: radius.md, backgroundColor: t.surface, paddingHorizontal: space.lg, fontSize: 17, color: t.ink, borderWidth: 1, borderColor: t.line };
  // Nothing to run when the phone's animations are off: an entrance that never
  // starts leaves what it was bringing in invisible.
  const enter = (i: number) => (reduced ? undefined : FadeInDown.duration(420).delay(60 + i * 55));

  async function submit() {
    if (busy) return;
    setError('');
    if (!email.trim() || !password) return setError('Enter your email and password.');
    if (mode === 'new' && password.length < 8) return setError('Use a password of at least 8 characters.');
    setBusy(true);
    try {
      if (mode === 'in') await signIn(email.trim(), password);
      else if (await signUp(name.trim(), email.trim(), password)) setWaiting(true);
      Haptics.notificationAsync(Haptics.NotificationFeedbackType.Success).catch(() => {});
    } catch (e) {
      Haptics.notificationAsync(Haptics.NotificationFeedbackType.Error).catch(() => {});
      if (e instanceof ApiError && e.status === 401) setError("That email and password don't match.");
      else if (e instanceof ApiError && e.status === 403) setError('Your account is waiting for approval. You will get an email when it is ready.');
      else if (e instanceof ApiError && e.status === 409) setError('There is already an account with that email. Sign in instead.');
      else setError(plainError(e));
    } finally {
      setBusy(false);
    }
  }

  return (
    <KeyboardLift style={{ backgroundColor: t.bg }}>
      <ScrollView keyboardShouldPersistTaps="handled" contentContainerStyle={{ flexGrow: 1, justifyContent: 'center', paddingHorizontal: space.xxl, paddingTop: insets.top + 24, paddingBottom: insets.bottom + 24, gap: space.xxl }}>
        <Animated.View entering={enter(0)} style={{ gap: space.lg }}>
          <Image source={require('../../assets/icon.png')} style={{ width: 60, height: 60, borderRadius: 15 }} />
          <View style={{ gap: 6 }}>
            <T v="display">{waiting ? 'You are on the list.' : mode === 'in' ? 'Welcome back.' : 'Meet aanya.'}</T>
            <T v="body" tone="ink2">
              {waiting
                ? 'Your account is waiting for approval. You will get an email as soon as it is ready.'
                : mode === 'in'
                  ? 'She has been keeping track while you were away.'
                  : 'An assistant who remembers, looks into things on her own, and does the work.'}
            </T>
          </View>
        </Animated.View>

        {waiting ? (
          <Button label="Back to sign in" onPress={() => { setWaiting(false); setMode('in'); }} />
        ) : (
          <>
            <Animated.View entering={enter(1)} style={{ gap: space.md }}>
              {mode === 'new' ? (
                <TextInput value={name} onChangeText={setName} placeholder="Your name" placeholderTextColor={t.ink3} autoComplete="name" textContentType="name" returnKeyType="next" onSubmitEditing={() => emailRef.current?.focus()} style={field} />
              ) : null}
              <TextInput ref={emailRef} value={email} onChangeText={setEmail} placeholder="Email" placeholderTextColor={t.ink3} autoCapitalize="none" autoCorrect={false} keyboardType="email-address" autoComplete="email" textContentType="username" returnKeyType="next" onSubmitEditing={() => passRef.current?.focus()} style={field} />
              <TextInput ref={passRef} value={password} onChangeText={setPassword} placeholder="Password" placeholderTextColor={t.ink3} secureTextEntry autoComplete={mode === 'in' ? 'current-password' : 'new-password'} textContentType={mode === 'in' ? 'password' : 'newPassword'} returnKeyType="go" onSubmitEditing={submit} style={field} />
              {error ? (
                <T v="callout" tone="danger" accessibilityLiveRegion="polite">
                  {error}
                </T>
              ) : null}
            </Animated.View>
            <Animated.View entering={enter(2)} style={{ gap: space.sm }}>
              <Button label={mode === 'in' ? 'Sign in' : 'Create account'} busy={busy} onPress={submit} />
              <Button kind="quiet" label={mode === 'in' ? 'New here? Create an account' : 'I already have an account'} onPress={() => { setError(''); setMode(mode === 'in' ? 'new' : 'in'); }} />
              {mode === 'in' ? (
                <Press dim onPress={() => WebBrowser.openBrowserAsync('https://doitaanya.com/forgot-password')} style={{ alignItems: 'center', paddingVertical: 8 }}>
                  <T v="callout" tone="ink3">
                    Forgot your password?
                  </T>
                </Press>
              ) : null}
            </Animated.View>
          </>
        )}
      </ScrollView>
    </KeyboardLift>
  );
}
