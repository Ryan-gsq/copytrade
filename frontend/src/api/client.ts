import type {
  AnalyticsData,
  AuthUser,
  ClosedPosition,
  DiscoverPreview,
  DiscoverSearch,
  EquityCashflow,
  EventLanding,
  FeedPage,
  LoginResponse,
  LedgerPage,
  OperationsFundsData,
  Round,
  Snapshots,
  NotificationTarget,
  OrdersPage,
  OverrideState,
  PerformanceRange,
  ProxyNode,
  QuietHours,
  RiskHistoryItem,
  RiskRule,
  SystemHealth,
  TargetMatrixRow,
  Topic,
  TraderDetail,
  TraderSummary,
  TransfersPage,
} from './types';

export class ApiError extends Error {
  status: number;
  constructor(status: number, message: string) {
    super(message);
    this.status = status;
  }
}

let unauthorizedHandler: (() => void) | null = null;

export function setUnauthorizedHandler(fn: () => void) {
  unauthorizedHandler = fn;
}

export function triggerUnauthorized() {
  unauthorizedHandler?.();
}

async function request<T>(path: string, init: RequestInit = {}): Promise<T> {
  const headers = new Headers(init.headers);
  if (init.body && !headers.has('Content-Type')) {
    headers.set('Content-Type', 'application/json');
  }
  const resp = await fetch(path, {
    ...init,
    headers,
    credentials: 'include',
  });
  if (resp.status === 401 && !path.startsWith('/api/auth/login') && !path.startsWith('/api/auth/me')) {
    unauthorizedHandler?.();
  }
  if (!resp.ok) {
    let detail = `请求失败 (${resp.status})`;
    try {
      const data = (await resp.json()) as { detail?: string };
      if (data?.detail) detail = data.detail;
    } catch {
      // ignore
    }
    throw new ApiError(resp.status, detail);
  }
  if (resp.status === 204) return undefined as T;
  return (await resp.json()) as T;
}

export const api = {
  // Auth
  login: (username: string, password: string) =>
    request<LoginResponse>('/api/auth/login', {
      method: 'POST',
      body: JSON.stringify({ username, password }),
    }),
  me: () => request<AuthUser>('/api/auth/me'),
  logout: () => request<{ ok: boolean }>('/api/auth/logout', { method: 'POST' }),
  changePassword: (current_password: string, new_password: string) =>
    request<{ ok: boolean }>('/api/auth/change-password', {
      method: 'POST',
      body: JSON.stringify({ current_password, new_password }),
    }),

  // Traders
  listTraders: (sort = 'risk') => request<TraderSummary[]>(`/api/traders?sort=${encodeURIComponent(sort)}`),
  getTrader: (id: string) => request<TraderDetail>(`/api/traders/${encodeURIComponent(id)}`),
  followTrader: (body: {
    portfolio_id: string;
    priority?: 'S' | 'A';
    poll_interval_seconds?: number;
    transfer_interval_seconds?: number;
    history_interval_seconds?: number;
    equity_interval_seconds?: number;
    primary_proxy_id?: string;
    fallback_proxy_ids?: string[];
  }) => request<TraderSummary>('/api/traders', { method: 'POST', body: JSON.stringify(body) }),
  updateTrader: (
    id: string,
    body: Partial<{
      priority: 'S' | 'A';
      poll_interval_seconds: number;
      transfer_interval_seconds: number;
      history_interval_seconds: number;
      equity_interval_seconds: number;
      primary_proxy_id: string;
      fallback_proxy_ids: string[];
      paused: boolean;
      muted: boolean;
    }>
  ) => request<TraderSummary>(`/api/traders/${encodeURIComponent(id)}`, { method: 'PATCH', body: JSON.stringify(body) }),
  unfollowTrader: (id: string) => request<{ ok: boolean }>(`/api/traders/${encodeURIComponent(id)}`, { method: 'DELETE' }),
  refreshTrader: (id: string) => request<{ ok: boolean }>(`/api/traders/${encodeURIComponent(id)}/refresh`, { method: 'POST' }),
  getEquityCashflow: (id: string, range: PerformanceRange = '30D', tz?: string) => {
    const sp = new URLSearchParams({ range });
    if (tz) sp.set('tz', tz);
    return request<EquityCashflow>(`/api/traders/${encodeURIComponent(id)}/equity-cashflow?${sp.toString()}`);
  },
  getClosedPositions: (id: string, size: number, page: number, cycle?: string) =>
    request<{ items: ClosedPosition[]; total: number }>(`/api/traders/${encodeURIComponent(id)}/closed-positions?page_size=${size}&page=${page}${cycle ? `&cycle=${cycle}` : ''}`),
  getRounds: (id: string) => request<Round[]>(`/api/traders/${encodeURIComponent(id)}/rounds`),
  getOperationsFunds: (id: string, cycle?: number) => {
    const q = cycle !== undefined ? `?cycle=${encodeURIComponent(String(cycle))}` : '';
    return request<OperationsFundsData>(`/api/traders/${encodeURIComponent(id)}/operations-funds${q}`);
  },
  getLedger: (id: string, params: Record<string, string>) =>
    request<LedgerPage>(`/api/traders/${encodeURIComponent(id)}/ledger?${new URLSearchParams(params)}`),
  getSnapshots: (id: string, cycle: number, page: number) =>
    request<Snapshots>(`/api/traders/${encodeURIComponent(id)}/snapshots?cycle=${cycle}&page=${page}`),
  getOrders: (id: string, params: { symbol?: string; side?: string; page?: number; page_size?: number; unmatched?: boolean } = {}) => {
    const sp = new URLSearchParams();
    if (params.symbol) sp.set('symbol', params.symbol);
    if (params.side) sp.set('side', params.side);
    if (params.unmatched) sp.set('unmatched', 'true');
    if (params.page) sp.set('page', String(params.page));
    if (params.page_size) sp.set('page_size', String(params.page_size));
    return request<OrdersPage>(`/api/traders/${encodeURIComponent(id)}/orders?${sp.toString()}`);
  },
  getTransfers: (id: string, params: { direction?: string; page?: number; page_size?: number } = {}) => {
    const sp = new URLSearchParams();
    if (params.direction) sp.set('direction', params.direction);
    if (params.page) sp.set('page', String(params.page));
    if (params.page_size) sp.set('page_size', String(params.page_size));
    return request<TransfersPage>(`/api/traders/${encodeURIComponent(id)}/transfers?${sp.toString()}`);
  },
  getAnalytics: (id: string, range: PerformanceRange = '30D', tz?: string) => {
    const sp = new URLSearchParams({ range });
    if (tz) sp.set('tz', tz);
    return request<AnalyticsData>(`/api/traders/${encodeURIComponent(id)}/analytics?${sp}`);
  },
  getRiskHistory: (id: string) => request<RiskHistoryItem[]>(`/api/traders/${encodeURIComponent(id)}/risk-history`),
  getTraderSubscriptions: (id: string) =>
    request<TargetMatrixRow[]>(`/api/traders/${encodeURIComponent(id)}/subscriptions`),
  updateTraderSubscription: (id: string, target_id: string, topic: Topic, state: OverrideState) =>
    request<TargetMatrixRow[]>(`/api/traders/${encodeURIComponent(id)}/subscriptions`, {
      method: 'PUT',
      body: JSON.stringify({ target_id, topic, state }),
    }),
  getTraderRules: (id: string) => request<RiskRule[]>(`/api/traders/${encodeURIComponent(id)}/rules`),
  overrideTraderRule: (id: string, metric: string, body: { trigger_value?: string; recover_value?: string; enabled?: boolean }) =>
    request<RiskRule>(`/api/traders/${encodeURIComponent(id)}/rules/${encodeURIComponent(metric)}`, {
      method: 'PUT',
      body: JSON.stringify(body),
    }),
  resetTraderRule: (id: string, metric: string) =>
    request<{ ok: boolean }>(`/api/traders/${encodeURIComponent(id)}/rules/${encodeURIComponent(metric)}`, {
      method: 'DELETE',
    }),

  // Discover
  searchDiscover: (params: {
    q?: string;
    time_range?: string;
    sort?: string;
    portfolio_type?: string;
    hide_full?: boolean;
    page?: number;
    proxy_id?: string;
  }) => {
    const sp = new URLSearchParams();
    Object.entries(params).forEach(([k, v]) => {
      if (v !== undefined && v !== null && v !== '') sp.set(k, String(v));
    });
    return request<DiscoverSearch>(`/api/discover/search?${sp.toString()}`);
  },
  previewDiscover: (portfolioId: string, proxyId?: string) => {
    const q = proxyId ? `?proxy_id=${encodeURIComponent(proxyId)}` : '';
    return request<DiscoverPreview>(`/api/discover/preview/${encodeURIComponent(portfolioId)}${q}`);
  },

  // Feed & Events
  listFeed: (params: { trader_id?: string; topics?: Topic[]; page?: number; page_size?: number } = {}) => {
    const sp = new URLSearchParams();
    if (params.trader_id) sp.set('trader_id', params.trader_id);
    if (params.topics && params.topics.length > 0) sp.set('topics', params.topics.join(','));
    if (params.page) sp.set('page', String(params.page));
    if (params.page_size) sp.set('page_size', String(params.page_size));
    return request<FeedPage>(`/api/feed?${sp.toString()}`);
  },
  getEventLanding: (eventId: string) => request<EventLanding>(`/api/events/${encodeURIComponent(eventId)}`),

  // Settings
  getHealth: () => request<SystemHealth>('/api/settings/health'),
  retryDelivery: (taskId: string) =>
    request<{ ok: boolean }>(`/api/settings/deliveries/${encodeURIComponent(taskId)}/retry`, { method: 'POST' }),
  getVapidKey: () => request<{ public_key: string }>('/api/settings/vapid-public-key'),
  listTargets: () => request<NotificationTarget[]>('/api/settings/targets'),
  addTelegramTarget: (body: {
    label: string;
    chat_id: string;
    bot_token?: string;
    default_position?: boolean;
    default_funds?: boolean;
    default_risk?: boolean;
  }) => request<NotificationTarget>('/api/settings/targets/telegram', { method: 'POST', body: JSON.stringify(body) }),
  addWebPushTarget: (body: {
    label: string;
    endpoint: string;
    p256dh: string;
    auth: string;
    default_position?: boolean;
    default_funds?: boolean;
    default_risk?: boolean;
  }) => request<NotificationTarget>('/api/settings/targets/webpush', { method: 'POST', body: JSON.stringify(body) }),
  updateTarget: (
    id: string,
    body: Partial<{
      label: string;
      enabled: boolean;
      default_position: boolean;
      default_funds: boolean;
      default_risk: boolean;
      bot_token: string;
    }>
  ) => request<NotificationTarget>(`/api/settings/targets/${encodeURIComponent(id)}`, { method: 'PATCH', body: JSON.stringify(body) }),
  deleteTarget: (id: string) =>
    request<{ ok: boolean }>(`/api/settings/targets/${encodeURIComponent(id)}`, { method: 'DELETE' }),
  testTarget: (id: string) =>
    request<{ ok: boolean; receipt: string }>(`/api/settings/targets/${encodeURIComponent(id)}/test`, { method: 'POST' }),

  listRules: () => request<RiskRule[]>('/api/settings/rules'),
  updateRule: (id: string, body: { trigger_value?: string; recover_value?: string; enabled?: boolean }) =>
    request<RiskRule>(`/api/settings/rules/${encodeURIComponent(id)}`, { method: 'PATCH', body: JSON.stringify(body) }),
  getQuietHours: () => request<QuietHours>('/api/settings/quiet-hours'),
  updateQuietHours: (body: Partial<QuietHours>) =>
    request<QuietHours>('/api/settings/quiet-hours', { method: 'PUT', body: JSON.stringify(body) }),

  listProxies: () => request<ProxyNode[]>('/api/settings/proxies'),
  createProxy: (body: {
    name: string;
    protocol: string;
    host: string;
    port: number;
    username?: string;
    password?: string;
    region?: string;
  }) => request<ProxyNode>('/api/settings/proxies', { method: 'POST', body: JSON.stringify(body) }),
  batchProxies: (lines: string) =>
    request<ProxyNode[]>('/api/settings/proxies/batch', { method: 'POST', body: JSON.stringify({ lines }) }),
  deleteProxy: (id: string) =>
    request<{ ok: boolean }>(`/api/settings/proxies/${encodeURIComponent(id)}`, { method: 'DELETE' }),
  testProxy: (id: string) =>
    request<ProxyNode>(`/api/settings/proxies/${encodeURIComponent(id)}/test`, { method: 'POST' }),
};
