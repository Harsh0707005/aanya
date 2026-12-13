import { AudioModule, RecordingPresets, setAudioModeAsync, useAudioRecorder } from 'expo-audio';
import * as Haptics from 'expo-haptics';
import { Image } from 'expo-image';
import * as ImagePicker from 'expo-image-picker';
import { useEffect, useRef, useState } from 'react';
import { StyleSheet, TextInput, View } from 'react-native';
import Animated from 'react-native-reanimated';
import { plainError, uploadFile, type Upload } from '@/lib/api';
import { EASE_OUT, radius, space, useTheme } from '@/theme';
import { Icon } from './Icon';
import { Press, T } from './ui';

type Picked = { uri: string; name: string; type: string; upload?: Upload; failed?: boolean };

export function Composer({
  onSend,
  busy,
  initial = '',
  autoFocus,
  placeholder = 'Ask aanya',
  context,
  onClearContext,
}: {
  // A message being quoted or edited, shown above the box until sent or cleared.
  context?: { kind: 'quote' | 'edit'; text: string } | null;
  onClearContext?: () => void;
  onSend: (text: string, files: Upload[]) => void;
  busy?: boolean;
  initial?: string;
  autoFocus?: boolean;
  placeholder?: string;
}) {
  const t = useTheme();
  const [text, setText] = useState(initial);
  const [files, setFiles] = useState<Picked[]>([]);
  const [listening, setListening] = useState(false);
  const [hearing, setHearing] = useState(false);
  const [note, setNote] = useState('');
  const recorder = useAudioRecorder(RecordingPresets.HIGH_QUALITY);
  const input = useRef<any>(null);

  // Editing puts the old words in the box; quoting just opens the keyboard.
  useEffect(() => {
    if (!context) return;
    if (context.kind === 'edit') setText(context.text);
    const timer = setTimeout(() => input.current?.focus(), 60);
    return () => clearTimeout(timer);
  }, [context]);

  const uploading = files.some((f) => !f.upload && !f.failed);
  const ready = (text.trim().length > 0 || files.some((f) => f.upload)) && !uploading && !busy;

  async function pick() {
    const res = await ImagePicker.launchImageLibraryAsync({ mediaTypes: ['images'], quality: 0.85, allowsMultipleSelection: true, selectionLimit: 4 });
    if (res.canceled) return;
    const added: Picked[] = res.assets.map((a, i) => ({ uri: a.uri, name: a.fileName || `photo-${Date.now()}-${i}.jpg`, type: a.mimeType || 'image/jpeg' }));
    setFiles((f) => [...f, ...added]);
    for (const p of added) {
      uploadFile(p.uri, p.name, p.type)
        .then((upload) => setFiles((f) => f.map((x) => (x.uri === p.uri ? { ...x, upload } : x))))
        .catch((e) => {
          setNote(plainError(e));
          setFiles((f) => f.map((x) => (x.uri === p.uri ? { ...x, failed: true } : x)));
        });
    }
  }

  async function mic() {
    setNote('');
    if (listening) {
      setListening(false);
      setHearing(true);
      Haptics.impactAsync(Haptics.ImpactFeedbackStyle.Light).catch(() => {});
      try {
        await recorder.stop();
        const uri = recorder.uri;
        if (uri) {
          const res = await uploadFile(uri, 'speech.m4a', 'audio/m4a', '/transcribe');
          const heard = String(res?.text || '').trim();
          if (heard) setText((v) => (v.trim() ? `${v.trim()} ${heard}` : heard));
          else setNote("I didn't catch that. Try again a little closer.");
        }
      } catch (e) {
        setNote(plainError(e));
      } finally {
        setHearing(false);
      }
      return;
    }
    const perm = await AudioModule.requestRecordingPermissionsAsync();
    if (!perm.granted) {
      setNote('Allow the microphone for aanya in Settings to speak a message.');
      return;
    }
    try {
      await setAudioModeAsync({ allowsRecording: true, playsInSilentMode: true });
      await recorder.prepareToRecordAsync();
      recorder.record();
      Haptics.impactAsync(Haptics.ImpactFeedbackStyle.Light).catch(() => {});
      setListening(true);
    } catch {
      setNote("The microphone isn't available right now.");
    }
  }

  function send() {
    if (!ready) return;
    onSend(text.trim(), files.filter((f) => f.upload).map((f) => f.upload!) as Upload[]);
    setText('');
    setFiles([]);
    setNote('');
  }

  return (
    <View style={{ paddingHorizontal: space.md, paddingTop: space.sm, paddingBottom: space.sm, gap: 6 }}>
      {note ? (
        <T v="caption" tone="ink3" style={{ paddingHorizontal: space.sm }}>
          {note}
        </T>
      ) : null}
      <View style={{ backgroundColor: t.surface, borderRadius: radius.xl, borderWidth: StyleSheet.hairlineWidth, borderColor: t.line, paddingHorizontal: 6, paddingVertical: 6 }}>
        {context ? (
          <View style={{ flexDirection: 'row', alignItems: 'center', gap: 8, paddingLeft: 10, paddingRight: 2, paddingTop: 2, paddingBottom: 6 }}>
            <View style={{ width: 3, alignSelf: 'stretch', borderRadius: 2, backgroundColor: t.ember }} />
            <View style={{ flex: 1 }}>
              <T v="caption" tone="ember" style={{ fontWeight: '600' }}>{context.kind === 'edit' ? 'Editing your message' : 'Quoting'}</T>
              {context.kind === 'quote' ? <T v="caption" tone="ink3" numberOfLines={2}>{context.text}</T> : null}
            </View>
            <Press dim onPress={() => { if (context.kind === 'edit') setText(''); onClearContext?.(); }} accessibilityLabel="Cancel" style={styles.side}>
              <Icon name="close" color={t.ink3} size={18} />
            </Press>
          </View>
        ) : null}
        {files.length ? (
          <View style={{ flexDirection: 'row', gap: 8, padding: 6 }}>
            {files.map((f) => (
              <Press key={f.uri} onPress={() => setFiles((x) => x.filter((y) => y.uri !== f.uri))} accessibilityLabel="Remove photo">
                <Image source={{ uri: f.uri }} style={{ width: 56, height: 56, borderRadius: 12, opacity: f.upload ? 1 : 0.45 }} />
              </Press>
            ))}
          </View>
        ) : null}
        <View style={{ flexDirection: 'row', alignItems: 'flex-end', gap: 2 }}>
          <Press dim onPress={pick} accessibilityLabel="Add a photo" style={styles.side}>
            <Icon name="plus" color={t.ink2} />
          </Press>
          <TextInput
            ref={input}
            value={listening ? '' : text}
            onChangeText={setText}
            editable={!listening && !hearing}
            placeholder={listening ? 'Listening… tap the mic when you are done' : hearing ? 'Writing down what you said…' : placeholder}
            placeholderTextColor={listening ? t.ember : t.ink3}
            multiline
            rows={1}
            autoFocus={autoFocus}
            style={{ flex: 1, maxHeight: 132, minHeight: 40, paddingTop: 9, paddingBottom: 9, paddingHorizontal: 6, fontSize: 17, lineHeight: 22, letterSpacing: -0.2, color: t.ink }}
          />
          {ready ? null : (
            <Press dim onPress={mic} disabled={hearing} accessibilityLabel={listening ? 'Stop listening' : 'Speak a message'} style={styles.side}>
              <Icon name={listening ? 'stop' : 'mic'} color={listening ? t.ember : t.ink2} />
            </Press>
          )}
          <Animated.View
            pointerEvents={ready ? 'auto' : 'none'}
            style={
              {
                width: ready ? 40 : 0,
                opacity: ready ? 1 : 0,
                transform: [{ scale: ready ? 1 : 0.9 }],
                transitionProperty: ['opacity', 'transform'],
                transitionDuration: 160,
                transitionTimingFunction: EASE_OUT,
              } as any
            }>
            <Press haptic="light" onPress={send} accessibilityLabel="Send" style={[styles.side, { backgroundColor: t.ember, borderRadius: 20 }]}>
              <Icon name="up" color={t.onEmber} size={20} weight={2.4} />
            </Press>
          </Animated.View>
        </View>
      </View>
    </View>
  );
}

const styles = StyleSheet.create({ side: { width: 40, height: 40, alignItems: 'center', justifyContent: 'center' } });
