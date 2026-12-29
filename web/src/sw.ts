/// <reference lib="webworker" />

import { clientsClaim } from 'workbox-core';
import { cleanupOutdatedCaches, precacheAndRoute } from 'workbox-precaching';
import { registerRoute } from 'workbox-routing';
import { NetworkFirst, NetworkOnly, StaleWhileRevalidate } from 'workbox-strategies';

declare const self: ServiceWorkerGlobalScope;

self.skipWaiting();
clientsClaim();
cleanupOutdatedCaches();

precacheAndRoute(self.__WB_MANIFEST);

// Never cache Cloudflare Access / CDN-CGI endpoints.
registerRoute(
  ({ url }) => url.pathname.startsWith('/cdn-cgi/'),
  new NetworkOnly(),
);

// Always bypass SW cache for API calls and auth probes.
registerRoute(
  ({ url }) => url.pathname.startsWith('/api/') || url.pathname.startsWith('/ws/'),
  new NetworkOnly(),
);

// Navigation requests: NetworkFirst with strict guard so expired CF Access
// redirects (302 -> /cdn-cgi/access/login) or non-200 replies never poison cache.
const navStrategy = new NetworkFirst({
  cacheName: 'aja-navigations',
  networkTimeoutSeconds: 4,
  plugins: [
    {
      cacheWillUpdate: async ({ response }) => {
        if (!response || response.status !== 200 || response.redirected) {
          return null;
        }
        const contentType = response.headers.get('content-type') || '';
        if (!contentType.includes('text/html')) {
          return null;
        }
        return response;
      },
    },
  ],
});

registerRoute(({ request }) => request.mode === 'navigate', navStrategy);

// Static icons & manifest: keep fresh in background.
registerRoute(
  ({ url }) =>
    url.pathname.startsWith('/icons/') ||
    url.pathname === '/manifest.webmanifest' ||
    url.pathname === '/favicon.ico',
  new StaleWhileRevalidate({
    cacheName: 'aja-static-meta',
    plugins: [
      {
        cacheWillUpdate: async ({ response }) => {
          if (!response || response.status !== 200 || response.redirected) {
            return null;
          }
          return response;
        },
      },
    ],
  }),
);

interface PushPayload {
  title?: string;
  body?: string;
  icon?: string;
  badge?: string;
  tag?: string;
  url?: string;
  kind?: string;
  notification_id?: string;
  renotify?: boolean;
  actions?: Array<{ action: string; title: string }>;
}

function safeTargetPath(raw: unknown): string {
  if (typeof raw !== 'string') return '/';
  const trimmed = raw.trim();
  if (!trimmed.startsWith('/') || trimmed.startsWith('//') || trimmed.includes('\\')) {
    return '/';
  }
  return trimmed;
}

self.addEventListener('push', (event) => {
  let payload: PushPayload = {};
  if (event.data) {
    try {
      const parsed = event.data.json() as unknown;
      if (parsed && typeof parsed === 'object') {
        payload = parsed as PushPayload;
      }
    } catch {
      payload = { body: event.data.text() };
    }
  }

  const title = (typeof payload.title === 'string' && payload.title.trim()) || 'AJA Console';
  const body = (typeof payload.body === 'string' && payload.body.trim()) || 'New operator notification.';
  const kind = typeof payload.kind === 'string' ? payload.kind : 'info';
  const tag = (typeof payload.tag === 'string' && payload.tag.trim()) || `aja-${kind}`;
  const targetUrl = safeTargetPath(payload.url || (kind === 'approval' ? '/approvals' : kind === 'reminder' || kind === 'briefing' ? '/schedule' : '/chat'));

  const options: NotificationOptions & {
    renotify?: boolean;
    actions?: Array<{ action: string; title: string }>;
  } = {
    body,
    icon: typeof payload.icon === 'string' ? payload.icon : '/icons/icon-192.png',
    badge: typeof payload.badge === 'string' ? payload.badge : '/icons/badge-96.png',
    tag,
    renotify: payload.renotify !== false,
    requireInteraction: kind === 'approval',
    data: {
      url: targetUrl,
      kind,
      notification_id: payload.notification_id || null,
    },
  };

  if (Array.isArray(payload.actions) && payload.actions.length > 0) {
    options.actions = payload.actions
      .filter((a) => a && typeof a.action === 'string' && typeof a.title === 'string')
      .slice(0, 2);
  } else if (kind === 'approval') {
    options.actions = [
      { action: 'review', title: 'Review' },
      { action: 'dismiss', title: 'Dismiss' },
    ];
  }

  event.waitUntil(self.registration.showNotification(title, options));
});

self.addEventListener('notificationclick', (event) => {
  event.notification.close();
  if (event.action === 'dismiss') {
    return;
  }
  const data = (event.notification.data || {}) as { url?: string };
  const targetPath = safeTargetPath(data.url || '/');
  const absoluteUrl = new URL(targetPath, self.location.origin).href;

  event.waitUntil(
    self.clients.matchAll({ type: 'window', includeUncontrolled: true }).then((clients) => {
      // Prefer focusing an already-open PWA window on the same origin.
      for (const client of clients) {
        if ('url' in client) {
          let sameOrigin = false;
          try {
            sameOrigin = new URL(client.url).origin === self.location.origin;
          } catch {
            sameOrigin = false;
          }
          if (sameOrigin && 'focus' in client) {
            return client.focus().then((focused) => {
              if (focused && 'navigate' in focused && focused.url !== absoluteUrl) {
                return focused.navigate(absoluteUrl);
              }
              return focused;
            });
          }
        }
      }
      return self.clients.openWindow(absoluteUrl);
    }),
  );
});
