import { useCallback, useEffect, useRef, useState } from 'react';
import { transcribeAudioBlob } from '../api';

export interface VoiceRecorderState {
  recording: boolean;
  transcribing: boolean;
  error: string | null;
  supported: boolean;
  start: () => Promise<void>;
  stop: () => void;
  clearError: () => void;
}

export function useVoiceRecorder(onTranscript: (text: string) => void): VoiceRecorderState {
  const [recording, setRecording] = useState(false);
  const [transcribing, setTranscribing] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const recorderRef = useRef<MediaRecorder | null>(null);
  const streamRef = useRef<MediaStream | null>(null);
  const chunksRef = useRef<Blob[]>([]);
  const onTranscriptRef = useRef(onTranscript);
  onTranscriptRef.current = onTranscript;

  const supported =
    typeof window !== 'undefined' &&
    typeof navigator !== 'undefined' &&
    Boolean(navigator.mediaDevices?.getUserMedia) &&
    typeof MediaRecorder !== 'undefined';

  const cleanupStream = useCallback(() => {
    if (streamRef.current) {
      for (const track of streamRef.current.getTracks()) {
        track.stop();
      }
      streamRef.current = null;
    }
  }, []);

  useEffect(() => {
    return () => {
      if (recorderRef.current && recorderRef.current.state !== 'inactive') {
        try {
          recorderRef.current.stop();
        } catch {
          // ignore
        }
      }
      cleanupStream();
    };
  }, [cleanupStream]);

  const stop = useCallback(() => {
    const rec = recorderRef.current;
    if (rec && rec.state !== 'inactive') {
      rec.stop();
    }
  }, []);

  const start = useCallback(async () => {
    if (!supported) {
      setError('Voice recording is not supported in this browser.');
      return;
    }
    setError(null);
    chunksRef.current = [];
    try {
      const stream = await navigator.mediaDevices.getUserMedia({ audio: true });
      streamRef.current = stream;

      const preferredTypes = [
        'audio/webm;codecs=opus',
        'audio/webm',
        'audio/ogg;codecs=opus',
        'audio/mp4',
      ];
      const mimeType = preferredTypes.find((t) => MediaRecorder.isTypeSupported(t)) || '';
      const recorder = mimeType
        ? new MediaRecorder(stream, { mimeType })
        : new MediaRecorder(stream);
      recorderRef.current = recorder;

      recorder.ondataavailable = (ev) => {
        if (ev.data && ev.data.size > 0) {
          chunksRef.current.push(ev.data);
        }
      };

      recorder.onstop = async () => {
        setRecording(false);
        cleanupStream();
        const type = recorder.mimeType || 'audio/webm';
        const blob = new Blob(chunksRef.current, { type });
        chunksRef.current = [];
        if (blob.size < 256) {
          setError('Recording was too short.');
          return;
        }
        const ext = type.includes('ogg') ? 'ogg' : type.includes('mp4') ? 'm4a' : 'webm';
        setTranscribing(true);
        try {
          const result = await transcribeAudioBlob(blob, `voice.${ext}`);
          if (result.text) {
            onTranscriptRef.current(result.text);
          } else {
            setError('No speech detected.');
          }
        } catch (err) {
          setError(err instanceof Error ? err.message : 'Transcription failed.');
        } finally {
          setTranscribing(false);
        }
      };

      recorder.onerror = () => {
        setRecording(false);
        cleanupStream();
        setError('Microphone recording error.');
      };

      recorder.start();
      setRecording(true);
    } catch (err) {
      cleanupStream();
      setRecording(false);
      setError(
        err instanceof Error && err.name === 'NotAllowedError'
          ? 'Microphone permission denied.'
          : 'Could not start microphone.',
      );
    }
  }, [cleanupStream, supported]);

  const clearError = useCallback(() => setError(null), []);

  return { recording, transcribing, error, supported, start, stop, clearError };
}
