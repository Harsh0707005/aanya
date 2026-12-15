import { File, Paths } from 'expo-file-system';
import * as Haptics from 'expo-haptics';
import { Image } from 'expo-image';
import * as Sharing from 'expo-sharing';
import { useVideoPlayer, VideoView } from 'expo-video';
import { useState } from 'react';
import { ActivityIndicator, Platform, StyleSheet, View } from 'react-native';
import { API_URL, authHeaders } from '@/lib/api';
import type { Att } from '@/lib/chatData';
import { radius, useTheme } from '@/theme';
import { FilePreview } from './FilePreview';
import { Icon } from './Icon';
import { Press, T } from './ui';

const url = (a: Att) => a.uri || `${API_URL}/files/${a.id}`;
const source = (a: Att) => (a.uri ? { uri: a.uri } : { uri: url(a), headers: authHeaders() });
const sizeText = (n?: number) => (!n ? '' : n < 1024 * 1024 ? `${Math.max(1, Math.round(n / 1024))} KB` : `${(n / 1024 / 1024).toFixed(1)} MB`);

const KINDS: [RegExp, string, string][] = [
  [/\.(xlsx?|csv|tsv|ods)$/i, 'Spreadsheet', '#1f7a4d'],
  [/\.(pptx?|key)$/i, 'Presentation', '#c2542d'],
  [/\.(docx?|rtf|odt|txt|md)$/i, 'Document', '#2f5d8a'],
  [/\.pdf$/i, 'PDF', '#b3363c'],
  [/\.(zip|rar|7z|tar|gz)$/i, 'Archive', '#6b7280'],
  [/\.(mp3|m4a|wav|aac|ogg)$/i, 'Audio', '#7a4fa3'],
  [/\.(mp4|mov|m4v|webm)$/i, 'Video', '#7a4fa3'],
  [/\.(html?|py|js|ts|json|css)$/i, 'Code', '#4b5563'],
];

// Brings a file onto the phone and hands it to the phone's own sheet, where it
// can be opened in another app, saved to Files or Photos, or sent on.
async function openWith(a: Att) {
  let uri = a.uri;
  if (!uri) {
    const safe = (a.name || 'file').replace(/[^\w.\- ()]+/g, '_').slice(-90);
    const dir = Paths.cache;
    const target = new File(dir, `${a.id.slice(0, 8)}-${safe}`);
    if (!target.exists) {
      const got = await File.downloadFileAsync(url(a), target, { headers: authHeaders() });
      uri = got.uri;
    } else uri = target.uri;
  }
  await Sharing.shareAsync(uri, { mimeType: a.type || undefined, dialogTitle: a.name });
}

function useOpen(a: Att) {
  const [busy, setBusy] = useState(false);
  const [failed, setFailed] = useState(false);
  const open = async () => {
    if (busy) return;
    setBusy(true);
    setFailed(false);
    try {
      await openWith(a);
    } catch {
      setFailed(true);
      Haptics.notificationAsync(Haptics.NotificationFeedbackType.Warning).catch(() => {});
    } finally {
      setBusy(false);
    }
  };
  return { busy, failed, open };
}

export function FileCard({ a }: { a: Att }) {
  const t = useTheme();
  const { busy, failed, open } = useOpen(a);
  const [looking, setLooking] = useState(false);
  const [, label, tint] = KINDS.find(([re]) => re.test(a.name)) || [null, 'File', t.ink2];
  return (
    <>
    <Press onPress={() => setLooking(true)} haptic="light" accessibilityRole="button" accessibilityLabel={`Open ${a.name}`}
      style={{ flexDirection: 'row', alignItems: 'center', gap: 12, backgroundColor: t.surface, borderWidth: StyleSheet.hairlineWidth, borderColor: t.line, borderRadius: 16, paddingLeft: 12, paddingRight: 14, paddingVertical: 11, maxWidth: 340, alignSelf: 'flex-start' }}>
      <View style={{ width: 40, height: 40, borderRadius: 11, backgroundColor: `${tint}1f`, alignItems: 'center', justifyContent: 'center' }}>
        <Icon name="file" color={String(tint)} size={21} weight={1.9} />
      </View>
      <View style={{ flexShrink: 1 }}>
        <T v="callout" numberOfLines={1} style={{ fontWeight: '600' }}>{a.name}</T>
        <T v="caption" tone={failed ? 'danger' : 'ink3'}>{failed ? "Couldn't open it. Tap to try again." : busy ? 'Opening…' : [label, sizeText(a.size)].filter(Boolean).join(' · ')}</T>
      </View>
      {busy ? <ActivityIndicator size="small" color={t.ink3} /> : null}
    </Press>
    {looking ? <FilePreview a={a} onClose={() => setLooking(false)} onShare={open} sharing={busy} /> : null}
    </>
  );
}

function Video({ a }: { a: Att }) {
  const t = useTheme();
  const player = useVideoPlayer(source(a) as any, (p) => {
    p.loop = false;
  });
  const { busy, open } = useOpen(a);
  return (
    <View style={{ gap: 6, alignSelf: 'flex-start' }}>
      <VideoView player={player} nativeControls contentFit="contain" style={{ width: 264, height: 330, borderRadius: radius.md, backgroundColor: '#000', overflow: 'hidden' }} />
      <Press dim onPress={open} accessibilityLabel="Save or share this video" style={{ alignSelf: 'flex-start', paddingVertical: 4, paddingHorizontal: 2 }}>
        <T v="caption" style={{ color: t.ember, fontWeight: '600' }}>{busy ? 'Getting it ready…' : 'Save or share'}</T>
      </Press>
    </View>
  );
}

function Viewer({ a, onClose }: { a: Att; onClose: () => void }) {
  const { busy, open } = useOpen(a);
  return <FilePreview a={a} onClose={onClose} onShare={open} sharing={busy} />;
}

// Everything attached to one message, yours or hers: pictures as a tidy grid
// that opens full screen, videos that play in place, files as cards that open.
export function Attachments({ items, mine }: { items: Att[]; mine?: boolean }) {
  const t = useTheme();
  const [viewing, setViewing] = useState<number | null>(null);
  const images = items.filter((a) => a.type.startsWith('image/'));
  const videos = items.filter((a) => a.type.startsWith('video/'));
  const files = items.filter((a) => !a.type.startsWith('image/') && !a.type.startsWith('video/'));
  const tile = images.length <= 1 ? 220 : images.length === 2 ? 130 : 92;
  return (
    <View style={{ gap: 8, alignItems: mine ? 'flex-end' : 'flex-start' }}>
      {images.length ? (
        <View style={{ flexDirection: 'row', flexWrap: 'wrap', gap: 6, justifyContent: mine ? 'flex-end' : 'flex-start' }}>
          {images.map((a, i) => (
            <Press key={a.id + i} onPress={() => setViewing(i)} accessibilityLabel={`View ${a.name}`}>
              <Image source={source(a)} contentFit="cover" transition={160} recyclingKey={a.id} style={{ width: tile, height: tile, borderRadius: images.length > 1 ? 14 : radius.md, backgroundColor: t.sunken }} />
            </Press>
          ))}
        </View>
      ) : null}
      {videos.map((a, i) => (Platform.OS === 'web' || mine ? <FileCard key={a.id + i} a={a} /> : <Video key={a.id + i} a={a} />))}
      {files.map((a, i) => (
        <FileCard key={a.id + i} a={a} />
      ))}
      {viewing !== null && images[viewing] ? <Viewer a={images[viewing]} onClose={() => setViewing(null)} /> : null}
    </View>
  );
}
