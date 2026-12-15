import * as Clipboard from 'expo-clipboard';
import { File, Paths } from 'expo-file-system';
import { requireNativeView, requireOptionalNativeModule } from 'expo';
import type { ReactNode } from 'react';
import { View, type StyleProp, type ViewStyle } from 'react-native';

// Files brought in by paste or drag. The native half (modules/aanya-intake) is
// in the installed app only; Expo Go does not carry it, and falls back to what
// its own clipboard can read.
export type Incoming = { uri: string; name: string; type: string; size?: number };
type Native = { hasFilesAsync(): Promise<boolean>; readClipboardAsync(): Promise<Incoming[]> };

const native = requireOptionalNativeModule<Native>('AanyaIntake');
const NativeView: any = native ? requireNativeView('AanyaIntake') : null;

export function Intake({ children, style, onFiles, onLoading, onOver }: {
  children: ReactNode; style?: StyleProp<ViewStyle>; onFiles: (files: Incoming[]) => void; onLoading?: (on: boolean) => void; onOver?: (over: boolean) => void;
}) {
  if (!NativeView) return <View style={style}>{children}</View>;
  return (
    <NativeView
      style={style}
      onDragOver={(e: any) => onOver?.(!!e.nativeEvent.over)}
      onFiles={(e: any) => {
        const { files, loading } = e.nativeEvent as { files: Incoming[]; loading: boolean };
        onLoading?.(loading);
        if (!loading) onFiles(files);
      }}>
      {children}
    </NativeView>
  );
}

const TYPES: Record<string, string> = { pdf: 'application/pdf', png: 'image/png', jpg: 'image/jpeg', jpeg: 'image/jpeg', heic: 'image/heic', mp4: 'video/mp4', mov: 'video/quicktime', csv: 'text/csv', txt: 'text/plain' };

// Whatever is on the clipboard: files, a picture, a file's address, or words.
export async function readClipboard(): Promise<{ files: Incoming[]; text: string }> {
  if (native) {
    const files = await native.readClipboardAsync().catch(() => [] as Incoming[]);
    if (files.length) return { files, text: '' };
  }
  if (await Clipboard.hasImageAsync().catch(() => false)) {
    const img = await Clipboard.getImageAsync({ format: 'jpeg', jpegQuality: 0.9 });
    const data = img?.data?.replace(/^data:image\/\w+;base64,/, '');
    if (data) {
      const file = new File(Paths.cache, `pasted-${Date.now()}.jpg`);
      file.write(data, { encoding: 'base64' });
      return { files: [{ uri: file.uri, name: file.name, type: 'image/jpeg', size: file.size ?? undefined }], text: '' };
    }
  }
  const url = (await Clipboard.getUrlAsync?.().catch(() => null)) || '';
  const words = (await Clipboard.getStringAsync().catch(() => '')).trim();
  const address = [url, words].find((x) => x.startsWith('file://'));
  if (address) {
    try {
      const from = new File(address);
      const copy = new File(Paths.cache, `${Date.now()}-${from.name}`);
      await from.copy(copy);
      return { files: [{ uri: copy.uri, name: decodeURIComponent(from.name), type: TYPES[from.name.split('.').pop()?.toLowerCase() || ''] || 'application/octet-stream', size: copy.size ?? undefined }], text: '' };
    } catch {
      return { files: [], text: '' };       // the phone won't let this app open it
    }
  }
  return { files: [], text: words || url };
}

export const pastesFiles = !!native;
