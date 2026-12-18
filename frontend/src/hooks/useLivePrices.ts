import { useEffect, useMemo, useState } from 'react';

export function useLivePrices(symbols: string[], enabled: boolean) {
  const key = useMemo(
    () => Array.from(new Set(symbols.map((s) => s.trim().toUpperCase()).filter(Boolean))).sort().join(','),
    [symbols]
  );
  const [prices, setPrices] = useState<Record<string, number>>({});
  const [connected, setConnected] = useState(false);
  const [source, setSource] = useState<'ws' | 'rest'>('ws');
  const [updatedAt, setUpdatedAt] = useState<number | null>(null);

  useEffect(() => {
    if (!enabled || !key) {
      setConnected(false);
      setPrices({});
      return;
    }
    const es = new EventSource(`/api/prices/stream?symbols=${encodeURIComponent(key)}`, {
      withCredentials: true,
    });
    es.addEventListener('prices', (evt) => {
      try {
        const data = JSON.parse((evt as MessageEvent).data) as {
          prices?: Record<string, string>;
          ts?: number;
          connected?: boolean;
          source?: 'ws' | 'rest';
        };
        const next: Record<string, number> = {};
        if (data.prices) {
          for (const [sym, val] of Object.entries(data.prices)) {
            const n = Number(val);
            if (Number.isFinite(n) && n > 0) next[sym] = n;
          }
        }
        // Replace (do not merge) so individually expired symbols drop back to trusted DB snapshot prices
        setPrices(next);
        const hasAny = Object.keys(next).length > 0;
        setConnected(Boolean(data.connected && hasAny));
        if (data.source) setSource(data.source);
        if (data.ts && hasAny) setUpdatedAt(data.ts);
      } catch {
        // ignore
      }
    });
    es.onerror = () => {
      setConnected(false);
      setPrices({});
    };
    return () => {
      es.close();
      setConnected(false);
      setPrices({});
    };
  }, [enabled, key]);

  return { prices, connected, source, updatedAt };
}
