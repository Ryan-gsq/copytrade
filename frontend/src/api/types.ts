export type Topic = 'position' | 'funds' | 'risk';
export type SyncStatus = 'syncing' | 'healthy' | 'stale' | 'paused';
export type EquityStatus = 'verified' | 'provisional' | 'suspect' | 'unavailable';
export type OverrideState = 'inherit' | 'on' | 'off';

export interface AuthUser {
  username: string;
  expires_at: string;
  session_ttl_days: number;
  default_password_warning: boolean;
}

export interface LoginResponse extends AuthUser {
  access_token: string;
  token_type: string;
}

export interface Lifecycle {
  lifecycle_id: string;
  status: 'OPEN' | 'CLOSED' | 'CONFIRMED' | 'DISCREPANCY';
  round_start: string | null;
  first_qty: string | null;
  first_price: string | null;
  first_notional: string | null;
  extreme_source: string | null;
  max_open_interest: string;
  peak_notional: string;
  add_count: number;
  reduce_count: number;
  adverse_count: number;
  last_trade: string | null;
  fill_pnl: string | null;
  report_pnl: string | null;
  difference: string | null;
  lifetime_pnl: string | null;
  max_underwater_ms: number;
  max_leverage: string | null;
  closest_pct: string | null;
  closest_at: string | null;
  giveback: string | null;
  rebound: string | null;
}

export interface ActivePosition extends Lifecycle {
  symbol: string;
  position_side: 'LONG' | 'SHORT';
  lifecycle_id: string;
  quantity: string;
  entry_price: string;
  mark_price: string;
  leverage: string;
  isolated: boolean;
  unrealized_pnl: string;
  unrealized_pnl_pct: string;
  notional_value: string;
  entry_notional: string | null;
  entry_notional_pct: string | null;
  account_pnl_pct: string | null;
  liquidation_price: string | null;
  liquidation_price_low?: string | null;
  liquidation_price_high?: string | null;
  liquidation_distance_pct: string | null;
  liquidation_reason: string | null;
  is_estimated: boolean;
  behavior_tags: string[];
  opened_at: string;
  updated_at: string;
  mfe_pct: string;
  mfe_pnl: string;
  mfe_at: string;
  mae_pct: string;
  mae_pnl: string;
  mae_at: string;
}

export interface Portfolio {
  estimated_balance: string;
  wallet_balance: string;
  wallet_lower?: string | null;
  wallet_upper?: string | null;
  equity_status?: EquityStatus;
  equity_suspect?: boolean;
  equity_discrepancy?: string | null;
  equity_checked_at?: string | null;
  margin_balance_changed_at?: string | null;
  round_initial: string | null;
  round_deposits: string;
  round_withdrawals: string;
  round_principal: string | null;
  principal_estimated: boolean;
  round_realized_pnl: string | null;
  round_pnl: string | null;
  round_pnl_pct: string | null;
  floating_pnl: string;
  floating_pnl_pct: string | null;
  total_notional: string;
  net_exposure: string;
  one_pct_down_pnl: string;
  deposit_count: number;
  deposit_multiple: string | null;
  net_transfer: string;
  nominal_leverage: string | null;
}

export interface PositionSnapshot extends Portfolio {
  positions: ActivePosition[];
  margin_ratio_pct: string | null;
  liquidation_buffer: string | null;
  liquidation_down_pct: string | null;
  liquidation_down_pct_low?: string | null;
  liquidation_down_pct_high?: string | null;
  liquidation_up_pct: string | null;
  liquidation_up_pct_low?: string | null;
  liquidation_up_pct_high?: string | null;
  portfolio_liquidation_reason: string | null;
}

export interface TraderSummary extends Portfolio {
  id: string;
  exchange: string;
  portfolio_id: string;
  nickname: string;
  avatar_url: string | null;
  portfolio_type: string;
  position_show: boolean;
  sign_tradfi: boolean;
  close_lead_count: number;
  profit_sharing_rate: string;
  start_time: string | null;
  margin_balance: string;
  copy_aum: string;
  copier_pnl: string;
  current_copy_count: number;
  max_copy_count: number;
  total_copy_count: number;
  pnl_30d: string;
  active_position_count: number;
  in_position_deposit_ratio_pct: string;
  sync_status: SyncStatus;
  paused: boolean;
  muted: boolean;
  priority: 'S' | 'A';
  poll_interval_seconds: number;
  transfer_interval_seconds?: number;
  history_interval_seconds?: number;
  equity_interval_seconds?: number;
  primary_proxy_id: string;
  fallback_proxy_ids: string[];
  active_proxy_name: string;
  active_proxy_latency_ms: number | null;
  initial_sync_done: boolean;
  backfill_progress: string | null;
  last_trusted_at: string | null;
  last_event_at: string | null;
  last_error: string | null;
  recent_event_title: string | null;
  recent_event_topics: Topic[];
  recent_event_at: string | null;
  has_active_risk: boolean;
  created_at: string;
}

export interface TraderDetail extends TraderSummary, PositionSnapshot {
  description: string | null;
  sampling_note: string;
}

export interface ClosedPosition extends Lifecycle {
  lifecycle_id: string;
  symbol: string;
  position_side: 'LONG' | 'SHORT';
  leverage: string;
  isolated: boolean;
  avg_cost: string;
  avg_close_price: string;
  max_open_interest: string;
  closed_volume: string;
  realized_pnl: string;
  roi_pct: string;
  opened_at: string;
  closed_at: string;
  mfe_pct: string | null;
  mfe_pnl: string | null;
  mae_pct: string | null;
  mae_pnl: string | null;
  mfe_capture_ratio: string | null;
  source?: string;
  behavior_tags: string[];
}

export interface OrderRecord {
  matched: boolean;
  id: string;
  source_id: string;
  symbol: string;
  base_asset: string | null;
  quote_asset: string | null;
  side: 'BUY' | 'SELL' | string;
  position_side: string;
  order_type: string;
  executed_qty: string;
  avg_price: string;
  quote_value: string;
  realized_pnl: string;
  order_time: string;
  order_update_time: string;
}

export interface Operation {
  operation_id: string;
  lifecycle_id: string;
  symbol: string;
  action: 'OPEN' | 'ADD' | 'REDUCE' | 'CLOSE';
  side: string;
  label: string;
  behavior_tag: string | null;
  started_at: string;
  ended_at: string;
  qty_before: string;
  qty_after: string;
  executed_qty: string;
  quantity_pct: string | null;
  before_entry_notional_pct: string | null;
  entry_notional_pct: string | null;
  change_notional_pct: string | null;
  entry_before: string | null;
  entry_after: string | null;
  avg_price: string;
  quote_value: string;
  realized_pnl: string | null;
  merge_count: number;
  source: 'orders' | 'snapshot';
  event_id: string | null;
}

export type LedgerEntry = (
  | { kind: 'trade'; trade: Operation; fills: (OrderRecord & { allocated_qty: string; allocated_pnl: string | null })[] }
  | { kind: 'cash'; cash: TransferRecord }
) & { metrics: Partial<PositionSnapshot> & { before_leverage?: string; before_down_pct?: string; before_up_pct?: string } | null };

export interface LedgerPage {
  items: LedgerEntry[];
  total: number;
  symbols: string[];
  window_seconds: number;
  unmatched: number;
  quantities: [number, string][];
}

export interface Round {
  start_ms: number;
  start: string;
  end: string | null;
  positions: number;
  round_initial: string | null;
  round_principal: string | null;
  round_deposits: string;
  round_withdrawals: string;
  deposit_count: number;
  principal_estimated: boolean;
  pnl: string | null;
  pnl_pct: string | null;
}

export interface AccountSeriesPoint {
  time_ms: number;
  time: string;
  equity: string | null;
  wallet: string | null;
  floating: string | null;
  reason: string;
  change: string | null;
}

export interface PositionSeriesPoint {
  time_ms: number;
  time: string;
  total_pnl: string;
  realized: string;
  floating: string;
  qty: string;
  mark: string;
}

export interface OperationWithContext {
  trade: Operation & {
    ended_at_ms: number;
    qty_change_pct: string | null;
    realized_pnl_pct: string | null;
    cumulative_realized_pnl: string;
    position_pnl_at_op: string;
  };
  metrics: LedgerEntry['metrics'];
  fills: (OrderRecord & { allocated_qty: string; allocated_pnl: string | null })[];
}

export interface PositionLifecycleGroup {
  lifecycle_id: string;
  symbol: string;
  position_side: 'LONG' | 'SHORT';
  status: 'OPEN' | 'CLOSED' | 'CONFIRMED' | 'DISCREPANCY';
  is_open: boolean;
  opened_at_ms: number;
  opened_at: string;
  closed_at_ms: number | null;
  closed_at: string | null;
  operation_count: number;
  avg_cost: string;
  avg_close_price: string | null;
  quantity: string;
  realized_pnl: string;
  floating_pnl: string;
  total_pnl: string;
  difference: string | null;
  sparkline: number[];
  series: PositionSeriesPoint[];
  operations: OperationWithContext[];
}

export interface OperationsFundsData {
  round: (Omit<Round, 'positions'> & {
    end_ms: number | null;
    estimated_balance: string | null;
    wallet_balance: string | null;
    equity_status: EquityStatus;
    equity_discrepancy: string | null;
    positions_count: number;
  }) | null;
  account_series: AccountSeriesPoint[];
  transfers: Array<{
    source_id: string;
    occurred_at_ms: number;
    occurred_at: string;
    direction: 'DEPOSIT' | 'WITHDRAW';
    amount: string;
    coin: string;
    feed_event_id: string | null;
    principal_before: string | null;
    principal_ratio_pct: string | null;
    in_position_flag: boolean;
    floating_pnl_at_time: string | null;
    context_tags: string[];
  }>;
  positions: PositionLifecycleGroup[];
}

export interface Snapshots {
  total: number;
  items: {
    time: string;
    collected_at: string;
    balance_at: string | null;
    reason: string;
    estimated: boolean;
    data: Partial<Omit<PositionSnapshot, 'positions'>> & {
      label?: string;
      symbol?: string;
      qty_before?: string;
      qty_after?: string;
      positions?: { lifecycle_id: string; symbol: string; side: string; quantity: string; entry: string; mark: string; floating: string }[];
    };
  }[];
  impact: Record<'first' | 'latest' | 'increase' | 'decrease' | 'cash' | 'market_and_other', string> | null;
}

export interface OrdersPage {
  items: OrderRecord[];
  total: number;
  page: number;
  page_size: number;
  symbols: string[];
}

export interface TransferRecord {
  id: string;
  source_id: string;
  occurred_at: string;
  direction: 'DEPOSIT' | 'WITHDRAW';
  trans_type: string;
  coin: string;
  amount: string;
  from_account: string | null;
  to_account: string | null;
  principal_before: string | null;
  principal_ratio_pct: string | null;
  floating_pnl_at_time: string | null;
  in_position_flag: boolean;
  context_tags: string[];
  rule_version: number | null;
  feed_event_id: string | null;
}

export interface TransfersPage {
  items: TransferRecord[];
  total: number;
  page: number;
  page_size: number;
}

export interface EquityCashflowPoint {
  date_utc: string;
  cumulative_pnl: string;
  daily_pnl_change?: string;
  eod_real_balance: string;
  daily_deposit: string;
  daily_withdrawal: string;
  drawdown_from_peak_pct: string;
  annotation: string | null;
}

export interface DrawdownZone {
  start_date: string;
  end_date: string;
  trough_date?: string | null;
  recovered_date?: string | null;
  max_drawdown_pct: string;
  label: string;
}

export const performanceRanges = ['7D', '30D', '90D', '180D'] as const;
export type PerformanceRange = typeof performanceRanges[number];

export interface EquityCashflow {
  trader_id: string;
  range: PerformanceRange;
  timezone?: string;
  points: EquityCashflowPoint[];
  drawdown_zones: DrawdownZone[];
  summary_note: string;
}

export interface AnalyticsData {
  trader_id: string;
  range: PerformanceRange;
  kpis: {
    cumulative_pnl: string | null;
    mdd: string | null;
    displayed_roi: string | null;
    implied_denominator: string | null;
    peak_equity: string | null;
    in_position_deposit_ratio_pct: string;
    underwater_deposit_ratio_pct?: string;
    in_position_deposit_count?: number;
    underwater_deposit_count?: number;
    averaging_rounds: number;
    total_copiers_pnl: string | null;
  };
  locked_denominator: {
    displayed_roi_pct: string | null;
    implied_denominator: string | null;
    peak_equity: string | null;
    roi_on_peak_pct: string | null;
    roi_on_deposits_pct: string | null;
  };
  cashflow_stats: {
    total_deposit: string;
    total_withdrawal: string;
    net_cashflow: string;
    underwater_deposit: string;
    in_position_deposit: string;
    in_position_deposit_ratio_pct: string;
    underwater_deposit_ratio_pct?: string;
    in_position_deposit_count?: number;
    underwater_deposit_count?: number;
    averaging_rounds: number;
  };
  symbol_pnl: Array<{
    symbol: string;
    long_pnl: string;
    short_pnl: string;
    net_pnl: string;
    long_count: number;
    short_count: number;
  }>;
  copyist_cohorts: {
    total_copiers: number;
    active_copiers: number;
    tracked_active_copiers: number;
    exited_copiers: number;
    total_copiers_pnl: string;
    active_copiers_pnl: string;
    exited_copiers_pnl: string;
    observation_start_at: string | null;
    coverage_note: string;
    cohorts: Array<{
      label: string;
      count: number;
      total_pnl: string;
      median_roi_pct: string;
      win_count: number;
      loss_count: number;
    }>;
  };
  mfe_mae: {
    sample_count: number;
    median_mfe_pct: string | null;
    median_mae_pct: string | null;
    extreme_mae_pct: string | null;
    median_capture_ratio_pct: string | null;
    profit_giveback_pct: string | null;
    sampling_note: string;
    groups: Array<{
      label: string;
      count: number;
      avg_mfe_pct: string;
      avg_mae_pct: string;
    }>;
    diagnostics: string[];
  };
  entry_hours: {
    timezone: string;
    hours: Array<{ hour: number; label: string; count: number }>;
    total_entries: number;
    weekday_count: number;
    weekend_count: number;
    weekday_pct: string;
    weekend_pct: string;
  };
}

export interface DeliveryReceipt {
  id: string;
  event_id: string;
  target_id: string;
  channel: 'telegram' | 'webpush' | string;
  target_label: string;
  status: 'pending' | 'leased' | 'sent' | 'failed' | 'cancelled' | string;
  attempts: number;
  max_attempts: number;
  receipt: string | null;
  last_error: string | null;
  next_attempt_at: string | null;
  sent_at: string | null;
  created_at: string;
}

export interface FeedEvent {
  seq: number;
  id: string;
  trader_id: string;
  trader_name: string;
  primary_topic: Topic;
  matched_topics: Topic[];
  action: string;
  symbol: string | null;
  position_side: string | null;
  title: string;
  summary: string;
  merge_count: number;
  merge_window_seconds: number | null;
  has_risk: boolean;
  risk_reason: string | null;
  rule_version: number | null;
  payload: Record<string, unknown>;
  evidence: Record<string, unknown>;
  occurred_at: string;
  created_at: string;
  deliveries: DeliveryReceipt[];
}

export interface FeedPage {
  items: FeedEvent[];
  total: number;
  page: number;
  page_size: number;
}

export interface EventLanding {
  event: FeedEvent;
  trader: TraderSummary | null;
  current_positions: ActivePosition[];
  cashflow_profile: {
    total_deposit?: string;
    total_withdrawal?: string;
    net_cashflow?: string;
    in_position_deposit_ratio_pct?: string;
    averaging_rounds?: number;
  };
}

export interface NotificationTarget {
  id: string;
  channel: 'telegram' | 'webpush';
  label: string;
  destination_masked: string;
  enabled: boolean;
  default_position: boolean;
  default_funds: boolean;
  default_risk: boolean;
  has_custom_token: boolean;
  user_agent: string | null;
  last_sent_at: string | null;
  last_error: string | null;
  created_at: string;
}

export interface MatrixCell {
  topic: Topic;
  state: OverrideState;
  effective: boolean;
  source: 'global' | 'override';
}

export interface TargetMatrixRow {
  target_id: string;
  channel: string;
  label: string;
  enabled: boolean;
  cells: MatrixCell[];
}

export interface RiskRule {
  id: string;
  trader_id: string | null;
  metric: string;
  name: string;
  description: string;
  unit: string;
  comparator: string;
  trigger_value: string;
  recover_value: string;
  enabled: boolean;
  version: number;
  updated_at: string;
}

export interface RiskHistoryItem {
  id: string;
  trader_id: string;
  rule_id: string;
  rule_name: string;
  metric: string;
  scope_key: string;
  transition: 'TRIGGERED' | 'RECOVERED';
  observed_value: string;
  threshold_value: string;
  unit: string;
  rule_version: number;
  feed_event_id: string | null;
  occurred_at: string;
}

export interface QuietHours {
  global_mute: boolean;
  dnd_enabled: boolean;
  dnd_start_hhmm: string;
  dnd_end_hhmm: string;
  allow_risk_breakthrough: boolean;
}

export interface ProxyNode {
  id: string;
  name: string;
  protocol: string;
  host: string | null;
  port: number | null;
  username: string | null;
  has_password: boolean;
  region: string | null;
  enabled: boolean;
  is_builtin: boolean;
  status: 'online' | 'degraded' | 'circuit_open' | string;
  latency_ms: number | null;
  consecutive_failures: number;
  last_error: string | null;
  last_checked_at: string | null;
  bound_trader_count: number;
}

export interface DiscoverCandidate {
  portfolio_id: string;
  nickname: string;
  avatar_url: string | null;
  portfolio_type: string;
  sign_tradfi: boolean;
  api_key_tag: boolean;
  roi: string;
  pnl: string;
  mdd: string;
  win_rate: string;
  copy_aum: string;
  copier_pnl: string;
  margin_balance: string | null;
  current_copy_count: number;
  max_copy_count: number;
  start_time: string | null;
  chart_items: Array<{ t?: number; v: string }>;
  already_followed: boolean;
}

export interface DiscoverSearch {
  items: DiscoverCandidate[];
  total: number;
  page: number;
  page_size: number;
  mode: 'list' | 'direct';
}

export interface DiscoverPreview {
  candidate: DiscoverCandidate;
  position_show: boolean;
  close_lead_count: number;
  profit_sharing_rate: string;
  description: string | null;
  aum_multiplier: string | null;
  in_position_deposit_ratio_pct: string;
  total_deposit: string;
  total_withdrawal: string;
  averaging_rounds: number;
  recent_transfers: Array<{
    occurred_at: string;
    direction: string;
    trans_type: string;
    coin: string;
    amount: string;
  }>;
  sample_positions: Array<{
    symbol: string;
    position_side: string;
    quantity: string;
    entry_price: string;
    mark_price: string;
    unrealized_pnl: string;
    leverage: string;
  }>;
}

export interface SystemHealth {
  status: string;
  db_ok: boolean;
  worker_status: string;
  worker_last_seen: string | null;
  ws_connected: boolean;
  watched_traders: number;
  healthy_traders: number;
  stale_traders: number;
  paused_traders: number;
  proxies_online: number;
  proxies_total: number;
  outbox_pending: number;
  outbox_failed: number;
  oldest_pending_age_seconds: number | null;
  recent_failures: DeliveryReceipt[];
  telegram_env_configured: boolean;
  vapid_configured: boolean;
}
