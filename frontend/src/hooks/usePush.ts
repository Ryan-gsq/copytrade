import { useCallback, useMemo, useState } from 'react';
import { api } from '../api/client';

function urlBase64ToUint8Array(base64String: string): Uint8Array<ArrayBuffer> {
  const padding = '='.repeat((4 - (base64String.length % 4)) % 4);
  const base64 = (base64String + padding).replace(/-/g, '+').replace(/_/g, '/');
  const raw = window.atob(base64);
  const buffer = new ArrayBuffer(raw.length);
  const output = new Uint8Array(buffer);
  for (let i = 0; i < raw.length; i += 1) {
    output[i] = raw.charCodeAt(i);
  }
  return output;
}

function arrayBufferToBase64Url(buf: ArrayBuffer | null): string {
  if (!buf) return '';
  const bytes = new Uint8Array(buf);
  let binary = '';
  for (let i = 0; i < bytes.byteLength; i += 1) {
    binary += String.fromCharCode(bytes[i]);
  }
  return window.btoa(binary).replace(/\+/g, '-').replace(/\//g, '_').replace(/=+$/, '');
}

export function usePush() {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const supported = useMemo(
    () => typeof window !== 'undefined' && 'serviceWorker' in navigator && 'PushManager' in window && 'Notification' in window,
    []
  );

  const isIosStandaloneNeeded = useMemo(() => {
    if (typeof window === 'undefined') return false;
    const ua = navigator.userAgent || '';
    const isIos = /iPad|iPhone|iPod/.test(ua);
    const standalone = window.matchMedia?.('(display-mode: standalone)').matches || (navigator as { standalone?: boolean }).standalone === true;
    return isIos && !standalone;
  }, []);

  const isSecure = useMemo(
    () => typeof window !== 'undefined' && (window.isSecureContext || location.hostname === 'localhost' || location.hostname === '127.0.0.1'),
    []
  );

  const subscribe = useCallback(async (label: string) => {
    setError(null);
    if (!supported) {
      setError('当前浏览器不支持 Web Push 推送');
      return null;
    }
    if (!isSecure) {
      setError('Web Push 需要 HTTPS 安全域名（iPhone 需先通过 Safari 添加到主屏幕）');
      return null;
    }
    setBusy(true);
    try {
      const perm = await Notification.requestPermission();
      if (perm !== 'granted') {
        setError('通知权限未授予，请在浏览器或系统设置中开启');
        return null;
      }
      const { public_key } = await api.getVapidKey();
      if (!public_key) {
        setError('服务端尚未配置 VAPID 公钥');
        return null;
      }
      const reg = await navigator.serviceWorker.ready;
      let sub = await reg.pushManager.getSubscription();
      if (!sub) {
        sub = await reg.pushManager.subscribe({
          userVisibleOnly: true,
          applicationServerKey: urlBase64ToUint8Array(public_key),
        });
      }
      const p256dh = arrayBufferToBase64Url(sub.getKey('p256dh'));
      const auth = arrayBufferToBase64Url(sub.getKey('auth'));
      // Default ALL 3 topics ON (position, funds, risk) per user preference
      return await api.addWebPushTarget({
        label: label.trim() || '当前 PWA 设备',
        endpoint: sub.endpoint,
        p256dh,
        auth,
        default_position: true,
        default_funds: true,
        default_risk: true,
      });
    } catch (err) {
      setError(err instanceof Error ? err.message : '订阅失败');
      return null;
    } finally {
      setBusy(false);
    }
  }, [supported, isSecure]);

  return { supported, isSecure, isIosStandaloneNeeded, busy, error, subscribe };
}
