// Live speech to text using the phone's own recogniser (Apple's on iPhone,
// Google's on Android). Words appear while the person is still talking.
// The native module is missing in Expo Go and on a phone with no recogniser;
// callers then fall back to recording and sending the clip to the server.
let mod: any = null;
try {
  mod = require('expo-speech-recognition').ExpoSpeechRecognitionModule;
} catch {
  mod = null;
}

export function liveSpeechAvailable(): boolean {
  try {
    return !!mod && !!mod.isRecognitionAvailable();
  } catch {
    return false;
  }
}

export type LiveSpeech = { stop: () => void; cancel: () => void };

const REASONS: Record<string, string> = {
  'not-allowed': 'Allow the microphone and speech recognition for aanya in Settings to speak a message.',
  'service-not-allowed': 'Speech recognition is turned off on this phone.',
  'language-not-supported': "This phone can't recognise speech in its current language.",
  'audio-capture': "The microphone isn't available right now.",
  network: 'Speech recognition needs a connection right now.',
};

// `onText` gets everything heard so far in this session, each time it changes.
export async function startLiveSpeech(handlers: { onText: (text: string) => void; onEnd: () => void; onError: (message: string) => void }): Promise<LiveSpeech | null> {
  if (!liveSpeechAvailable()) return null;
  const perm = await mod.requestPermissionsAsync();
  if (!perm?.granted) {
    handlers.onError(REASONS['not-allowed']);
    return null;
  }
  let settled = '';
  let ended = false;
  const subs: { remove: () => void }[] = [];
  const finish = () => {
    if (ended) return;
    ended = true;
    subs.forEach((s) => s.remove());
    handlers.onEnd();
  };
  subs.push(
    mod.addListener('result', (e: any) => {
      const heard = String(e?.results?.[0]?.transcript || '').trim();
      if (!heard) return;
      const joined = settled ? `${settled} ${heard}` : heard;
      // Android closes one phrase at a time; iPhone keeps one growing transcript.
      if (e.isFinal) settled = joined;
      handlers.onText(joined);
    }),
    mod.addListener('error', (e: any) => {
      // Silence and a deliberate stop are not problems worth a message.
      if (e?.error && !['aborted', 'no-speech', 'speech-timeout'].includes(e.error)) handlers.onError(REASONS[e.error] || "I couldn't hear that. Try again.");
    }),
    mod.addListener('end', finish),
  );
  let onDevice = false;
  try {
    onDevice = !!mod.supportsOnDeviceRecognition();
  } catch {}
  try {
    mod.start({ interimResults: true, continuous: true, addsPunctuation: true, requiresOnDeviceRecognition: onDevice });
  } catch {
    finish();
    handlers.onError("The microphone isn't available right now.");
    return null;
  }
  return {
    stop: () => {
      try {
        mod.stop();
      } catch {
        finish();
      }
    },
    cancel: () => {
      try {
        mod.abort();
      } catch {}
      finish();
    },
  };
}
