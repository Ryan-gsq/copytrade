import { useEffect, useMemo, useState } from 'react';
import { triggerUnauthorized } from '../api/client';
import type { PositionSnapshot } from '../api/types';

interface LivePortfolio extends PositionSnapshot {
  traderId: string;
  source: 'ws' | 'rest';
  updatedAt: number;
  complete: boolean;
  partial?: boolean;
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
        const data = JSON.parse((evt as MessageEvent).data) as PositionSnapshot & {
          prices?: Record<string, string>;
          ts?: number;
          connected?: boolean;
          source?: 'ws' | 'rest';
        };
        if (!data.connected || !data.positions || !data.estimated_balance || !data.ts) {
          setLive(null);
          return;
        }
        const isComplete = data.positions.every((p) => Boolean(data.prices?.[p.symbol]));
        setLive((prev) => {
          if (isComplete) {
            return {
              ...data,
              traderId,
              source: data.source ?? 'ws',
              updatedAt: data.ts!,
              complete: true,
              partial: false,
            };
          }
          // Preserve last complete portfolio valuation with its original timestamp when quotes are partial.
          if (prev && prev.traderId === traderId && prev.complete) {
            return { ...prev, partial: true };
          }
          return null;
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
