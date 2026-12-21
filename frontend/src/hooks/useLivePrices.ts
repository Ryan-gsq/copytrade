import { useEffect, useMemo, useState } from 'react';
import { triggerUnauthorized } from '../api/client';
import type { ActivePosition } from '../api/types';

interface LivePortfolio {
  traderId: string;
  equity: string;
  positions: ActivePosition[];
  source: 'ws' | 'rest';
  updatedAt: number;
  complete: boolean;
}

export function useLivePrices(traderId: string, symbols: string[], enabled: boolean) {
  const key = useMemo(
    () => Array.from(new Set(symbols.map((s) => s.trim().toUpperCase()).filter(Boolean))).sort().join(','),
    [symbols]
  );
  const [live, setLive] = useState<LivePortfolio | null>(null);

  useEffect(() => {
    if (!enabled || !key) {
      setLive(null);
      return;
    }
    const params = new URLSearchParams({ symbols: key, trader_id: traderId });
    const es = new EventSource(`/api/prices/stream?${params}`, {
      withCredentials: true,
    });
    es.addEventListener('prices', (evt) => {
      try {
        const data = JSON.parse((evt as MessageEvent).data) as {
          prices?: Record<string, string>;
          ts?: number;
          connected?: boolean;
          source?: 'ws' | 'rest';
          equity?: string;
          positions?: ActivePosition[];
        };
        if (!data.connected || !data.positions || !data.equity || !data.ts) {
          setLive(null);
          return;
        }
        setLive({
          traderId, equity: data.equity, positions: data.positions,
          source: data.source ?? 'ws', updatedAt: data.ts,
          complete: data.positions.every(p => Boolean(data.prices?.[p.symbol])),
        });
      } catch {
        setLive(null);
      }
    });
    es.addEventListener('unauthorized', () => {
      es.close();
      setLive(null);
      triggerUnauthorized();
    });
    es.onerror = () => setLive(null);
    return () => {
      es.close();
      setLive(null);
    };
  }, [enabled, key, traderId]);

  return enabled && live?.traderId === traderId ? live : null;
}
