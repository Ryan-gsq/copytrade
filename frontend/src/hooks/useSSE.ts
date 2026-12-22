import { useEffect, useState } from 'react';
import { useQueryClient } from '@tanstack/react-query';
import { triggerUnauthorized } from '../api/client';
import type { FeedEvent } from '../api/types';

export function useSSE(enabled: boolean) {
  const qc = useQueryClient();
  const [connected, setConnected] = useState(false);
  const [lastEvent, setLastEvent] = useState<FeedEvent | null>(null);

  useEffect(() => {
    if (!enabled) {
      setConnected(false);
      return;
    }
    const es = new EventSource('/api/events/stream', { withCredentials: true });

    es.addEventListener('ready', () => setConnected(true));
    es.addEventListener('heartbeat', () => setConnected(true));
    es.addEventListener('unauthorized', () => {
      es.close();
      setConnected(false);
      triggerUnauthorized();
    });
    es.addEventListener('feed', (evt) => {
      setConnected(true);
      try {
        const parsed = JSON.parse((evt as MessageEvent).data) as FeedEvent;
        setLastEvent(parsed);
        void qc.invalidateQueries({ queryKey: ['feed'] });
        void qc.invalidateQueries({ queryKey: ['event-landing', parsed.id] });
        void qc.invalidateQueries({ queryKey: ['ledger', parsed.trader_id] });
        void qc.invalidateQueries({ queryKey: ['traders'] });
        if (parsed.trader_id) {
          void qc.invalidateQueries({ queryKey: ['trader', parsed.trader_id] });
          void qc.invalidateQueries({ queryKey: ['trader-analytics', parsed.trader_id] });
          void qc.invalidateQueries({ queryKey: ['trader-equity', parsed.trader_id] });
          void qc.invalidateQueries({ queryKey: ['trader-transfers', parsed.trader_id] });
          void qc.invalidateQueries({ queryKey: ['trader-closed-positions', parsed.trader_id] });
          void qc.invalidateQueries({ queryKey: ['trader-risk-history', parsed.trader_id] });
          void qc.invalidateQueries({ queryKey: ['trader-orders', parsed.trader_id] });
        }
      } catch {
        // ignore
      }
    });
    es.onerror = () => {
      setConnected(false);
    };

    return () => {
      es.close();
      setConnected(false);
    };
  }, [enabled, qc]);

  return { connected, lastEvent };
}
