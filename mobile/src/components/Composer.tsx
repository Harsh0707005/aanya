import { AudioModule, RecordingPresets, setAudioModeAsync, useAudioRecorder } from 'expo-audio';
import * as Clipboard from 'expo-clipboard';
import * as DocumentPicker from 'expo-document-picker';
import { File, Paths } from 'expo-file-system';
import * as Haptics from 'expo-haptics';
import { Image } from 'expo-image';
import * as ImagePicker from 'expo-image-picker';
import { useEffect, useRef, useState } from 'react';
import { Modal, StyleSheet, TextInput, View, type GestureResponderEvent } from 'react-native';
import { useSafeAreaInsets } from 'react-native-safe-area-context';
import Animated from 'react-native-reanimated';
import { plainError, uploadFile, type Upload } from '@/lib/api';
import { EASE_OUT, radius, space, useTheme } from '@/theme';
import { Icon } from './Icon';
import { MessageMenu, type MenuAction, type MenuAt } from './MessageMenu';
import { Press, T } from './ui';

type Picked = { uri: string; name: string; type: string; size?: number; upload?: Upload; failed?: boolean };
const isImage = (p: Picked) => p.type.startsWith('image/');
const sizeText = (n?: number) => (!n ? '' : n < 1024 * 1024 ? `${Math.max(1, Math.round(n / 1024))} KB` : `${(n / 1024 / 1024).toFixed(1)} MB`);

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
  const [menu, setMenu] = useState<{ at: MenuAt; actions: MenuAction[] } | null>(null);
  const [viewing, setViewing] = useState<Picked | null>(null);
  const insets = useSafeAreaInsets();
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

  // Whatever the source, an attachment is shown at once and uploaded behind it.
  function add(items: Picked[]) {
    if (!items.length) return;
    setFiles((f) => [...f, ...items.filter((p) => !f.some((x) => x.uri === p.uri))].slice(0, 8));
    for (const p of items) {
      uploadFile(p.uri, p.name, p.type)
        .then((upload) => setFiles((f) => f.map((x) => (x.uri === p.uri ? { ...x, upload } : x))))
        .catch((e) => {
          setNote(plainError(e));
          setFiles((f) => f.map((x) => (x.uri === p.uri ? { ...x, failed: true } : x)));
        });
    }
  }

  async function pickPhotos() {
    const res = await ImagePicker.launchImageLibraryAsync({ mediaTypes: ['images'], quality: 0.85, allowsMultipleSelection: true, selectionLimit: 4 });
    if (!res.canceled) add(res.assets.map((a, i) => ({ uri: a.uri, name: a.fileName || `photo-${Date.now()}-${i}.jpg`, type: a.mimeType || 'image/jpeg', size: a.fileSize })));
  }

  async function pickFiles() {
    const res = await DocumentPicker.getDocumentAsync({ multiple: true, copyToCacheDirectory: true });
    if (!res.canceled) add(res.assets.map((a) => ({ uri: a.uri, name: a.name || 'file', type: a.mimeType || 'application/octet-stream', size: a.size })));
  }

  // A photo copied in another app. iOS shows its own "pasted from" notice.
  async function pastePhoto() {
    try {
      const img = await Clipboard.getImageAsync({ format: 'jpeg', jpegQuality: 0.9 });
      const data = img?.data?.replace(/^data:image\/\w+;base64,/, '');
      if (!data) return setNote('There is no photo on the clipboard.');
      const file = new File(Paths.cache, `pasted-${Date.now()}.jpg`);
      file.write(data, { encoding: 'base64' });
      add([{ uri: file.uri, name: file.name, type: 'image/jpeg', size: file.size ?? undefined }]);
    } catch {
      setNote("Couldn't read the clipboard.");
    }
  }

  // The + button: photos, files, and the clipboard's photo when there is one.
  async function openMenu(e: GestureResponderEvent) {
    const at = { x: e.nativeEvent.pageX, y: e.nativeEvent.pageY, mine: false };
    const actions: MenuAction[] = [
      { label: 'Photos', icon: 'photo', onPress: pickPhotos },
      { label: 'Files', icon: 'file', onPress: pickFiles },
    ];
    const copied = await Clipboard.hasImageAsync().catch(() => false);
    if (copied) actions.push({ label: 'Paste photo', icon: 'paste', onPress: pastePhoto });
    setMenu({ at, actions });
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

  const remove = (f: Picked) => {
    setFiles((x) => x.filter((y) => y.uri !== f.uri));
    setViewing(null);
  };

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
          <View style={{ flexDirection: 'row', flexWrap: 'wrap', gap: 10, padding: 6 }}>
            {files.map((f) => (
              <View key={f.uri}>
                <Press onPress={() => setViewing(f)} accessibilityLabel={`Preview ${f.name}`}>
                  {isImage(f) ? (
                    <Image source={{ uri: f.uri }} style={{ width: 60, height: 60, borderRadius: 12, opacity: f.upload ? 1 : 0.5 }} />
                  ) : (
                    <View style={{ height: 60, maxWidth: 190, paddingHorizontal: 12, borderRadius: 12, backgroundColor: t.sunken, flexDirection: 'row', alignItems: 'center', gap: 8, opacity: f.upload ? 1 : 0.5 }}>
                      <Icon name="file" color={t.ink2} size={22} weight={1.7} />
                      <View style={{ flexShrink: 1 }}>
                        <T v="caption" numberOfLines={1} style={{ fontWeight: '600', color: t.ink }}>{f.name}</T>
                        <T v="caption" tone={f.failed ? 'danger' : 'ink3'}>{f.failed ? "Couldn't add" : f.upload ? sizeText(f.size) : 'Adding…'}</T>
                      </View>
                    </View>
                  )}
                </Press>
                <Press onPress={() => remove(f)} hitSlop={10} accessibilityLabel={`Remove ${f.name}`}
                  style={{ position: 'absolute', top: -7, right: -7, width: 22, height: 22, borderRadius: 11, backgroundColor: t.ink, alignItems: 'center', justifyContent: 'center', borderWidth: 2, borderColor: t.surface }}>
                  <Icon name="close" color={t.bg} size={11} weight={3} />
                </Press>
              </View>
            ))}
          </View>
        ) : null}
        <View style={{ flexDirection: 'row', alignItems: 'flex-end', gap: 2 }}>
          <Press dim onPress={openMenu} accessibilityLabel="Add a photo or file" style={styles.side}>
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
      <MessageMenu at={menu?.at ?? null} actions={menu?.actions ?? []} onClose={() => setMenu(null)} />
      {/* Tap an attachment to see it properly before sending, and to take it off. */}
      <Modal visible={!!viewing} transparent animationType="fade" onRequestClose={() => setViewing(null)} statusBarTranslucent>
        <View style={{ flex: 1, backgroundColor: 'rgba(8,9,12,0.94)', paddingTop: insets.top + 8, paddingBottom: insets.bottom + 16 }}>
          <View style={{ flexDirection: 'row', justifyContent: 'flex-end', paddingHorizontal: 16 }}>
            <Press onPress={() => setViewing(null)} accessibilityLabel="Close preview" style={{ width: 40, height: 40, borderRadius: 20, backgroundColor: 'rgba(255,255,255,0.14)', alignItems: 'center', justifyContent: 'center' }}>
              <Icon name="close" color="#ffffff" size={18} weight={2.4} />
            </Press>
          </View>
          <View style={{ flex: 1, alignItems: 'center', justifyContent: 'center', padding: 16 }}>
            {viewing && isImage(viewing) ? (
              <Image source={{ uri: viewing.uri }} contentFit="contain" style={{ width: '100%', height: '100%' }} />
            ) : viewing ? (
              <View style={{ alignItems: 'center', gap: 14 }}>
                <View style={{ width: 96, height: 96, borderRadius: 24, backgroundColor: 'rgba(255,255,255,0.1)', alignItems: 'center', justifyContent: 'center' }}>
                  <Icon name="file" color="#ffffff" size={44} weight={1.4} />
                </View>
                <T v="heading" style={{ color: '#ffffff', textAlign: 'center' }}>{viewing.name}</T>
                <T v="callout" style={{ color: 'rgba(255,255,255,0.6)' }}>{sizeText(viewing.size)}</T>
              </View>
            ) : null}
          </View>
          <View style={{ alignItems: 'center' }}>
            <Press haptic="light" onPress={() => viewing && remove(viewing)} accessibilityLabel="Remove this attachment" style={{ height: 46, paddingHorizontal: 22, borderRadius: 23, backgroundColor: 'rgba(255,255,255,0.14)', flexDirection: 'row', alignItems: 'center', gap: 8 }}>
              <Icon name="close" color="#ff8a94" size={16} weight={2.6} />
              <T v="heading" style={{ color: '#ff8a94' }}>Remove</T>
            </Press>
          </View>
        </View>
      </Modal>
    </View>
  );
}

const styles = StyleSheet.create({ side: { width: 40, height: 40, alignItems: 'center', justifyContent: 'center' } });
