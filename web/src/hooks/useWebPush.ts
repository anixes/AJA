import { useCallback, useEffect, useState } from 'react';
import {
  deletePushSubscription,
  fetchVapidKey,
  registerPushSubscription,
  sendTestPush,
} from '../api';
import type { PushTestResponse, VapidKeyStatus } from '../types';

export type WebPushState =
  | 'loading'
  | 'unsupported'
  | 'blocked'
  | 'unavailable'
  | 'ready'
  | 'subscribed';

function urlBase64ToUint8Array(base64String: string): Uint8Array<ArrayBuffer> {
  const padding = '='.repeat((4 - (base64String.length % 4)) % 4);
  const base64 = (base64String + padding).replace(/-/g, '+').replace(/_/g, '/');
  const raw = window.atob(base64);
  const buffer = new ArrayBuffer(raw.length);
  const bytes = new Uint8Array(buffer);
  for (let i = 0; i < raw.length; i += 1) {
    bytes[i] = raw.charCodeAt(i);
  }
  return bytes;
}

function isBrowserPushSupported(): boolean {
  return (
    typeof window !== 'undefined' &&
    'serviceWorker' in navigator &&
    'PushManager' in window &&
    'Notification' in window
  );
}

function uint8ArraysEqual(a: Uint8Array, b: Uint8Array): boolean {
  if (a.length !== b.length) return false;
  for (let i = 0; i < a.length; i += 1) {
    if (a[i] !== b[i]) return false;
  }
  return true;
}

async function waitForServiceWorkerReady(timeoutMs = 8000): Promise<ServiceWorkerRegistration> {
  let timer: number | undefined;
  try {
    return await Promise.race([
      navigator.serviceWorker.ready,
      new Promise<ServiceWorkerRegistration>((_, reject) => {
        timer = window.setTimeout(
          () => reject(new Error('Service worker is not ready yet. Reload and try again.')),
          timeoutMs,
        );
      }),
    ]);
  } finally {
    if (timer !== undefined) window.clearTimeout(timer);
  }
}

export function useWebPush(enabled: boolean) {
  const [state, setState] = useState<WebPushState>('loading');
  const [serverStatus, setServerStatus] = useState<VapidKeyStatus | null>(null);
  const [busy, setBusy] = useState(false);
  const [feedback, setFeedback] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);

  const refresh = useCallback(async () => {
    if (!enabled) return;
    if (!isBrowserPushSupported()) {
      setState('unsupported');
      return;
    }

    try {
      const status = await fetchVapidKey();
      setServerStatus(status);

      if (!status.enabled || !status.push_available || !status.public_key) {
        setState('unavailable');
        return;
      }
      if (Notification.permission === 'denied') {
        setState('blocked');
        return;
      }

      const registration = await navigator.serviceWorker.getRegistration();
      const existing = registration ? await registration.pushManager.getSubscription() : null;
      if (existing && status.subscription_count > 0) {
        const expectedKey = urlBase64ToUint8Array(status.public_key);
        const existingKey = existing.options?.applicationServerKey;
        const keyMatches = !existingKey || uint8ArraysEqual(new Uint8Array(existingKey), expectedKey);
        setState(keyMatches ? 'subscribed' : 'ready');
      } else {
        setState('ready');
      }
    } catch (err) {
      setState('unavailable');
      setError(err instanceof Error ? err.message : 'Unable to check push status.');
    }
  }, [enabled]);

  useEffect(() => {
    if (!enabled) {
      setState('loading');
      setServerStatus(null);
      setBusy(false);
      setFeedback(null);
      setError(null);
      return;
    }
    void refresh();
  }, [enabled, refresh]);

  const subscribe = useCallback(async () => {
    setError(null);
    setFeedback(null);
    if (!isBrowserPushSupported()) {
      setState('unsupported');
      setError('This browser does not support Web Push.');
      return;
    }

    setBusy(true);
    try {
      const status = serverStatus ?? (await fetchVapidKey());
      setServerStatus(status);
      if (!status.enabled || !status.push_available || !status.public_key) {
        setState('unavailable');
        setError('Server Web Push is unavailable (check pywebpush install and VAPID config).');
        return;
      }

      const permission = await Notification.requestPermission();
      if (permission !== 'granted') {
        setState(permission === 'denied' ? 'blocked' : 'ready');
        setError(
          permission === 'denied'
            ? 'Notifications are blocked in browser settings.'
            : 'Notification permission was dismissed.',
        );
        return;
      }

      const expectedKey = urlBase64ToUint8Array(status.public_key);
      const registration = await waitForServiceWorkerReady();
      let subscription = await registration.pushManager.getSubscription();
      if (subscription) {
        const existingKey = subscription.options?.applicationServerKey;
        if (existingKey && !uint8ArraysEqual(new Uint8Array(existingKey), expectedKey)) {
          await subscription.unsubscribe().catch(() => false);
          subscription = null;
        }
      }
      if (!subscription) {
        subscription = await registration.pushManager.subscribe({
          userVisibleOnly: true,
          applicationServerKey: expectedKey,
        });
      }

      const json = subscription.toJSON();
      if (!json.endpoint || !json.keys?.p256dh || !json.keys?.auth) {
        throw new Error('Browser returned an incomplete push subscription.');
      }

      const res = await registerPushSubscription({
        endpoint: json.endpoint,
        expirationTime: json.expirationTime ?? null,
        keys: {
          p256dh: json.keys.p256dh,
          auth: json.keys.auth,
        },
        device_label: navigator.userAgent.includes('Android') ? 'Android Chrome' : 'Browser',
      });

      setState('subscribed');
      setServerStatus((prev) =>
        prev ? { ...prev, subscription_count: res.subscription_count } : prev,
      );
      setFeedback('Push notifications enabled on this device.');
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Failed to enable push notifications.');
      void refresh();
    } finally {
      setBusy(false);
    }
  }, [refresh, serverStatus]);

  const unsubscribe = useCallback(async () => {
    setError(null);
    setFeedback(null);
    setBusy(true);
    try {
      let endpoint = '';
      if (isBrowserPushSupported()) {
        const registration = await navigator.serviceWorker.getRegistration();
        const existing = registration ? await registration.pushManager.getSubscription() : null;
        if (existing) {
          endpoint = existing.endpoint;
          await existing.unsubscribe().catch(() => false);
        }
      }
      if (endpoint) {
        const res = await deletePushSubscription(endpoint);
        setServerStatus((prev) =>
          prev ? { ...prev, subscription_count: res.subscription_count } : prev,
        );
      }
      setState(
        !isBrowserPushSupported()
          ? 'unsupported'
          : Notification.permission === 'denied'
            ? 'blocked'
            : serverStatus?.push_available && serverStatus?.enabled && serverStatus?.public_key
              ? 'ready'
              : 'unavailable',
      );
      setFeedback('Push notifications disabled for this device.');
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Failed to disable push notifications.');
    } finally {
      setBusy(false);
    }
  }, [serverStatus]);

  const sendTest = useCallback(async (): Promise<PushTestResponse | null> => {
    setError(null);
    setFeedback(null);
    setBusy(true);
    try {
      const res = await sendTestPush();
      const d = res.delivery;
      if (!d.push_available) {
        setFeedback('Recorded in inbox. Push transport unavailable on server.');
      } else if (d.attempted === 0) {
        setFeedback('Recorded in inbox. No subscribed devices yet.');
      } else {
        setFeedback(
          `Test sent: ${d.sent}/${d.attempted} delivered` +
            (d.pruned > 0 ? `, ${d.pruned} stale pruned` : '') +
            (d.failed > 0 ? `, ${d.failed} failed` : '') +
            '.',
        );
      }
      return res;
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Failed to send test notification.');
      return null;
    } finally {
      setBusy(false);
    }
  }, []);

  return {
    state,
    serverStatus,
    busy,
    feedback,
    error,
    refresh,
    subscribe,
    unsubscribe,
    sendTest,
  };
}
