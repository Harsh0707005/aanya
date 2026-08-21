'use client';

// Push-to-speak: tap to start recording, tap again to stop + transcribe.
// Ported from client/app.js's startRecording/stopRecording/onRecordingStopped.
// One MediaRecorder session per tap, torn down immediately after — no
// always-listening / background mic use.

import { useCallback, useRef, useState } from 'react';
import { apiUrl } from '@/lib/api';
import { getToken } from '@/lib/storage';

export interface UseMicOptions {
  onTranscribed: (text: string) => void;
  onNotice: (text: string) => void;
}

export interface UseMicHandle {
  recording: boolean;
  supported: boolean;
  toggle: () => void;
}

function pickMimeType(): string {
  const candidates = ['audio/webm;codecs=opus', 'audio/webm', 'audio/mp4', 'audio/ogg;codecs=opus'];
  for (const c of candidates) {
    if (typeof window !== 'undefined' && window.MediaRecorder && MediaRecorder.isTypeSupported?.(c)) return c;
  }
  return '';
}

export function useMic({ onTranscribed, onNotice }: UseMicOptions): UseMicHandle {
  const [recording, setRecording] = useState(false);
  const recorderRef = useRef<MediaRecorder | null>(null);
  const chunksRef = useRef<Blob[]>([]);
  const streamRef = useRef<MediaStream | null>(null);

  const supported = typeof window !== 'undefined'
    && !!navigator.mediaDevices?.getUserMedia
    && typeof window.MediaRecorder !== 'undefined';

  const stopStreamTracks = useCallback(() => {
    streamRef.current?.getTracks().forEach((t) => t.stop());
    streamRef.current = null;
  }, []);

  const onStopped = useCallback(async () => {
    stopStreamTracks();
    const mimeType = recorderRef.current?.mimeType || 'audio/webm';
    const blob = new Blob(chunksRef.current, { type: mimeType || 'audio/webm' });
    chunksRef.current = [];
    if (blob.size < 500) {
      onNotice('Recording was too short — nothing sent.');
      return;
    }
    if (!getToken()) {
      onNotice('Enter your API token to send messages.');
      return;
    }

    const ext = mimeType.includes('mp4') ? 'm4a' : mimeType.includes('ogg') ? 'ogg' : 'webm';
    const form = new FormData();
    form.append('file', blob, `utterance.${ext}`);

    try {
      const res = await fetch(apiUrl('/transcribe'), {
        method: 'POST',
        headers: { Authorization: 'Bearer ' + getToken() },
        body: form,
      });
      const body = await res.json().catch(() => ({}));
      if (!res.ok) throw new Error(body.error || `HTTP ${res.status}`);
      const text = (body.text || '').trim();
      if (!text) {
        onNotice("Didn't catch anything — try again.");
        return;
      }
      onTranscribed(text);
    } catch (err) {
      onNotice(`Transcription failed: ${(err as Error).message}`);
    }
  }, [onNotice, onTranscribed, stopStreamTracks]);

  const start = useCallback(async () => {
    if (!navigator.mediaDevices?.getUserMedia) {
      onNotice('This browser cannot record audio.');
      return;
    }
    let stream: MediaStream;
    try {
      stream = await navigator.mediaDevices.getUserMedia({ audio: true });
    } catch (err) {
      onNotice(`Microphone permission denied or unavailable: ${(err as Error).message}`);
      return;
    }
    streamRef.current = stream;
    const mimeType = pickMimeType();
    chunksRef.current = [];
    let recorder: MediaRecorder;
    try {
      recorder = mimeType ? new MediaRecorder(stream, { mimeType }) : new MediaRecorder(stream);
    } catch (err) {
      onNotice(`Couldn't start recording: ${(err as Error).message}`);
      stopStreamTracks();
      return;
    }
    recorderRef.current = recorder;
    recorder.addEventListener('dataavailable', (e) => {
      if (e.data && e.data.size > 0) chunksRef.current.push(e.data);
    });
    recorder.addEventListener('stop', onStopped);
    recorder.start();
    setRecording(true);
  }, [onNotice, onStopped, stopStreamTracks]);

  const stop = useCallback(() => {
    if (recorderRef.current && recorderRef.current.state !== 'inactive') {
      recorderRef.current.stop();
    }
    setRecording(false);
  }, []);

  const toggle = useCallback(() => {
    if (recording) stop();
    else start();
  }, [recording, start, stop]);

  return { recording, supported, toggle };
}
