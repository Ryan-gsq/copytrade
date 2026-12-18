/// <reference lib="webworker" />
import { clientsClaim } from 'workbox-core';
import { precacheAndRoute, cleanupOutdatedCaches } from 'workbox-precaching';
import { NavigationRoute, registerRoute } from 'workbox-routing';
import { NetworkFirst } from 'workbox-strategies';

declare const self: ServiceWorkerGlobalScope & {
  __WB_MANIFEST: Array<{ url: string; revision: string | null }>;
};

self.skipWaiting();
clientsClaim();
cleanupOutdatedCaches();
precacheAndRoute(self.__WB_MANIFEST);

// Always try network first for HTML navigations so users get fresh deploys on normal refresh
registerRoute(
  new NavigationRoute(
    new NetworkFirst({
      cacheName: 'copytrade-pages-v1',
      networkTimeoutSeconds: 4,
    }),
    { denylist: [/^\/api\//] }
  )
);

interface PushPayload {
  title?: string;
  body?: string;
  tag?: string;
  url?: string;
  hasRisk?: boolean;
}

self.addEventListener('push', (event: PushEvent) => {
  let data: PushPayload = {};
  try {
    data = event.data ? (event.data.json() as PushPayload) : {};
  } catch {
    data = { title: 'Copytrade 监控台', body: event.data?.text() ?? '收到新的监控动态' };
  }

  const title = data.title || 'Copytrade 监控台';
  const options: NotificationOptions = {
    body: data.body || '',
    icon: '/pwa-192.png',
    badge: '/pwa-192.png',
    tag: data.tag || 'copytrade-event',
    renotify: Boolean(data.hasRisk),
    requireInteraction: Boolean(data.hasRisk),
    data: { url: data.url || '/feed' },
  } as NotificationOptions;

  event.waitUntil(self.registration.showNotification(title, options));
});

self.addEventListener('notificationclick', (event: NotificationEvent) => {
  event.notification.close();
  const targetUrl = (event.notification.data as { url?: string } | null)?.url || '/feed';

  event.waitUntil(
    self.clients.matchAll({ type: 'window', includeUncontrolled: true }).then((windowClients) => {
      for (const client of windowClients) {
        if ('focus' in client) {
          return client.navigate(targetUrl).then(() => client.focus()).catch(() => client.focus());
        }
      }
      return self.clients.openWindow(targetUrl);
    })
  );
});
