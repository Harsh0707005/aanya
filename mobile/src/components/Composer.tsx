import { AudioModule, RecordingPresets, setAudioModeAsync, useAudioRecorder } from 'expo-audio';
import * as Clipboard from 'expo-clipboard';
import * as DocumentPicker from 'expo-document-picker';
import * as Haptics from 'expo-haptics';
import { Image } from 'expo-image';
import * as ImagePicker from 'expo-image-picker';
import { useEffect, useImperativeHandle, useRef, useState, type Ref } from 'react';
import { ActivityIndicator, Modal, Platform, StyleSheet, TextInput, View } from 'react-native';
import { useSafeAreaInsets } from 'react-native-safe-area-context';
import Animated from 'react-native-reanimated';
import { plainError, uploadFile, type Upload } from '@/lib/api';
import { EASE_OUT, radius, space, useTheme } from '@/theme';
import { Icon } from './Icon';
import { pastesFiles, readClipboard, type Incoming } from '@/lib/intake';
import { liveSpeechAvailable, startLiveSpeech, type LiveSpeech } from '@/lib/speech';
import { Press, T } from './ui';

type Picked = { uri: string; name: string; type: string; size?: number; upload?: Upload; failed?: boolean; part?: number };
const isImage = (p: Picked) => p.type.startsWith('image/');
const sizeText = (n?: number) => (!n ? '' : n < 1024 * 1024 ? `${Math.max(1, Math.round(n / 1024))} KB` : `${(n / 1024 / 1024).toFixed(1)} MB`);

export type ComposerHandle = { add: (files: Incoming[]) => void; busyWith: (on: boolean) => void };

export function Composer({
  handle,
  onSend,
  busy,
  initial = '',
  autoFocus,
  placeholder = 'Ask aanya',
  bottom = 0,
  context,
  onClearContext,
}: {
  // Lets the screen hand over files dropped anywhere on it, or pasted in the box.
  handle?: Ref<ComposerHandle>;
  // A message being quoted or edited, shown above the box until sent or cleared.
  context?: { kind: 'quote' | 'edit'; text: string } | null;
  onClearContext?: () => void;
  onSend: (text: string, files: Upload[]) => void;
  busy?: boolean;
  initial?: string;
  autoFocus?: boolean;
  placeholder?: string;
  bottom?: number; // room left under the box, for the phone's own bar
}) {
  const t = useTheme();
  const [text, setText] = useState(initial);
  const [files, setFiles] = useState<Picked[]>([]);
  const [listening, setListening] = useState(false);
  const [hearing, setHearing] = useState(false);
  const [note, setNote] = useState('');
  const [menu, setMenu] = useState(false);
  const live = useRef<LiveSpeech | null>(null);
  const spokenOver = useRef('');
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

  useEffect(() => () => live.current?.cancel(), []);

  const uploading = files.some((f) => !f.upload && !f.failed);
  const broken = files.some((f) => f.failed);
  // Never sent without something you attached: she would say she got nothing.
  const ready = (text.trim().length > 0 || files.some((f) => f.upload)) && !uploading && !broken && !busy;

  useImperativeHandle(handle, () => ({ add, busyWith: (on) => setNote(on ? 'Bringing it in…' : '') }));

  // Whatever the source, an attachment is shown at once and uploaded behind it.
  function add(items: Picked[]) {
    if (!items.length) return;
    setFiles((f) => [...f, ...items.filter((p) => !f.some((x) => x.uri === p.uri))].slice(0, 8));
    for (const p of items) upload(p);
  }

  // Tried twice (a phone changes networks mid-upload often enough); after that
  // it says so on the item itself, and tapping it tries again.
  function upload(p: Picked, tries = 2) {
    setFiles((f) => f.map((x) => (x.uri === p.uri ? { ...x, failed: false } : x)));
    uploadFile(p.uri, p.name, p.type, '/upload', (part) => setFiles((f) => f.map((x) => (x.uri === p.uri && Math.round((x.part || 0) * 20) !== Math.round(part * 20) ? { ...x, part } : x))))
      .then((done) => {
        setNote('');
        setFiles((f) => f.map((x) => (x.uri === p.uri ? { ...x, upload: { ...done, uri: p.uri }, failed: false } : x)));
      })
      .catch((e) => {
        if (tries > 1 && (!e?.status || e.status >= 500)) return void setTimeout(() => upload(p, tries - 1), 1200);
        setNote(`${p.name}: ${plainError(e)} Tap it to try again, or remove it.`);
        setFiles((f) => f.map((x) => (x.uri === p.uri ? { ...x, failed: true } : x)));
      });
  }

  async function pickPhotos() {
    const res = await ImagePicker.launchImageLibraryAsync({ mediaTypes: ['images', 'videos'], quality: 0.85, allowsMultipleSelection: true, selectionLimit: 8 });
    if (!res.canceled) add(res.assets.map((a, i) => ({ uri: a.uri, name: a.fileName || (a.type === 'video' ? `video-${Date.now()}-${i}.mp4` : `photo-${Date.now()}-${i}.jpg`), type: a.mimeType || (a.type === 'video' ? 'video/mp4' : 'image/jpeg'), size: a.fileSize })));
  }

  async function pickFiles() {
    const res = await DocumentPicker.getDocumentAsync({ multiple: true, copyToCacheDirectory: true });
    if (!res.canceled) add(res.assets.map((a) => ({ uri: a.uri, name: a.name || 'file', type: a.mimeType || 'application/octet-stream', size: a.size })));
  }

  // Whatever was copied anywhere: files and photos become attachments, words go
  // into the box. iOS shows its own "pasted from" notice.
  async function paste() {
    try {
      const { files: got, text: words } = await readClipboard();
      if (got.length) return add(got);
      if (words) return setText((v) => (v ? `${v}${v.endsWith(' ') || v.endsWith('\n') ? '' : ' '}${words}` : words));
      setNote(pastesFiles ? "There's nothing on the clipboard to paste." : "Expo Go can't read a copied file. Use Files here; the installed app can paste it.");
    } catch {
      setNote("Couldn't read the clipboard.");
    }
  }

  // The + menu sits above the box with the keyboard left as it is. A choice
  // closes the menu first, so the picker is not opened from under it.
  const choose = (run: () => void) => () => {
    setMenu(false);
    setNote('');
    setTimeout(run, 60);
  };

  async function mic() {
    setNote('');
    setMenu(false);
    // The phone's own recogniser writes the words into the box as they are said.
    if (live.current) {
      live.current.stop();
      Haptics.impactAsync(Haptics.ImpactFeedbackStyle.Light).catch(() => {});
      return;
    }
    if (!listening && liveSpeechAvailable()) {
      spokenOver.current = text.trim();
      const session = await startLiveSpeech({
        onText: (heard) => setText(spokenOver.current ? `${spokenOver.current} ${heard}` : heard),
        onEnd: () => {
          live.current = null;
          setListening(false);
        },
        onError: setNote,
      });
      if (session) {
        live.current = session;
        setListening(true);
        Haptics.impactAsync(Haptics.ImpactFeedbackStyle.Light).catch(() => {});
      }
      return;
    }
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
    live.current?.cancel();
    Haptics.selectionAsync().catch(() => {});
    onSend(text.trim(), files.filter((f) => f.upload).map((f) => f.upload!) as Upload[]);
    setText('');
    setFiles([]);
    setNote('');
  }

  return (
    // The menu is part of this view, which reaches up over the chat while it is
    // open. Hung outside its edge instead, Android cuts it off. flexShrink keeps a
    // long chat above from squeezing the box away.
    <View
      pointerEvents="box-none"
      style={{ flexShrink: 0, paddingHorizontal: space.md, paddingTop: space.sm, paddingBottom: space.sm + bottom, gap: 6, marginTop: menu ? -(MENU_HEIGHT + 6) : 0 }}>
      {menu ? (
        <Animated.View
          accessibilityViewIsModal
          style={
            {
              alignSelf: 'flex-start',
              height: MENU_HEIGHT,
              minWidth: 210,
              paddingVertical: 6,
              borderRadius: 20,
              backgroundColor: t.surface,
              borderWidth: StyleSheet.hairlineWidth,
              borderColor: t.line,
              shadowColor: '#000',
              shadowOpacity: 0.14,
              shadowRadius: 18,
              shadowOffset: { width: 0, height: 8 },
              elevation: 8,
              transformOrigin: 'left bottom',
              animationName: { from: { opacity: 0, transform: [{ scale: 0.95 }] }, to: { opacity: 1, transform: [{ scale: 1 }] } },
              animationDuration: 160,
              animationTimingFunction: EASE_OUT,
            } as any
          }>
          {(
            [
              ['Photos', 'photo', pickPhotos],
              ['Files', 'file', pickFiles],
              ['Paste', 'paste', paste],
            ] as const
          ).map(([label, icon, run]) => (
            <Press key={label} dim haptic="select" onPress={choose(run)} accessibilityRole="menuitem" style={{ height: 48, paddingHorizontal: 16, flexDirection: 'row', alignItems: 'center', gap: 14 }}>
              <Icon name={icon} color={t.ink} size={22} weight={1.8} />
              <T style={{ fontWeight: '500' }}>{label}</T>
            </Press>
          ))}
        </Animated.View>
      ) : null}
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
                <Press onPress={() => (f.failed ? upload(f) : setViewing(f))} accessibilityLabel={f.failed ? `Try ${f.name} again` : `Preview ${f.name}`}>
                  {isImage(f) ? (
                    <View>
                      <Image source={{ uri: f.uri }} style={{ width: 60, height: 60, borderRadius: 12, opacity: f.upload ? 1 : 0.45, borderWidth: f.failed ? 2 : 0, borderColor: t.danger }} />
                      {f.upload ? null : (
                        <View pointerEvents="none" style={[StyleSheet.absoluteFill, { alignItems: 'center', justifyContent: 'center' }]}>
                          {f.failed ? <T v="caption" tone="danger" style={{ fontWeight: '700' }}>Retry</T> : <ActivityIndicator size="small" color={t.ink2} />}
                        </View>
                      )}
                    </View>
                  ) : (
                    <View style={{ height: 60, maxWidth: 190, paddingHorizontal: 12, borderRadius: 12, backgroundColor: t.sunken, flexDirection: 'row', alignItems: 'center', gap: 8, opacity: f.upload ? 1 : 0.5 }}>
                      <Icon name="file" color={t.ink2} size={22} weight={1.7} />
                      <View style={{ flexShrink: 1 }}>
                        <T v="caption" numberOfLines={1} style={{ fontWeight: '600', color: t.ink }}>{f.name}</T>
                        <T v="caption" tone={f.failed ? 'danger' : 'ink3'}>{f.failed ? "Didn't upload. Retry" : f.upload ? sizeText(f.size) : f.part ? `${Math.round(f.part * 100)}%` : 'Adding…'}</T>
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
          <Press dim onPress={() => setMenu((m) => !m)} accessibilityLabel="Add a photo or file" accessibilityState={{ expanded: menu }} style={styles.side}>
            <Animated.View style={{ transform: [{ rotate: menu ? '45deg' : '0deg' }], transitionProperty: ['transform'], transitionDuration: 160, transitionTimingFunction: EASE_OUT } as any}>
              <Icon name="plus" color={menu ? t.ink : t.ink2} />
            </Animated.View>
          </Press>
          <TextInput
            ref={input}
            value={text}
            onChangeText={setText}
            onFocus={() => setMenu(false)}
            editable={!listening && !hearing}
            placeholder={listening ? 'Listening…' : hearing ? 'Writing it down…' : placeholder}
            placeholderTextColor={listening ? t.ember : t.ink3}
            multiline
            autoFocus={autoFocus}
            textAlignVertical="top"
            // The phone sizes the box to its words, between these two limits, and
            // scrolls inside past the second. Setting the height from the measured
            // content fed back on itself on iPhone and made the whole chat jump.
            style={{ flex: 1, minHeight: MIN_HEIGHT, maxHeight: MAX_HEIGHT, ...(Platform.OS === 'web' ? ({ fieldSizing: 'content' } as any) : null), paddingTop: PAD, paddingBottom: PAD, paddingHorizontal: 6, fontSize: 17, lineHeight: LINE, letterSpacing: -0.2, color: t.ink }}
          />
          {ready && !listening ? null : (
            <Press dim onPress={mic} disabled={hearing} accessibilityLabel={listening ? 'Stop listening' : 'Speak a message'} style={styles.side}>
              <Icon name={listening ? 'stop' : 'mic'} color={listening ? t.ember : t.ink2} />
            </Press>
          )}
          <Animated.View
            pointerEvents={ready && !listening ? 'auto' : 'none'}
            style={
              {
                width: ready && !listening ? 40 : 0,
                opacity: ready && !listening ? 1 : 0,
                transform: [{ scale: ready && !listening ? 1 : 0.9 }],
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

const MENU_HEIGHT = 48 * 3 + 14;
const LINE = 22;
const PAD = 9;
const MIN_HEIGHT = LINE + PAD * 2;
const MAX_HEIGHT = LINE * 8 + PAD * 2;

const styles = StyleSheet.create({ side: { width: 40, height: 40, alignItems: 'center', justifyContent: 'center' } });
