import { useState, type FormEvent } from 'react';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import {
  Activity,
  Bell,
  Check,
  KeyRound,
  Plus,
  RefreshCw,
  Send,
  Server,
  Smartphone,
  Trash2,
} from 'lucide-react';
import { api } from '../api/client';
import type { RiskRule } from '../api/types';
import { useAuth } from '../hooks/useAuth';
import { usePush } from '../hooks/usePush';
import { fmtRelative, fmtUtc8, getTzLabel } from '../lib/format';

export function SettingsPage() {
  const qc = useQueryClient();
  const { user, refresh: refreshAuth } = useAuth();
  const push = usePush();
  const [notice, setNotice] = useState<string | null>(null);
  const [errMsg, setErrMsg] = useState<string | null>(null);

  const flash = (msg: string, isErr = false) => {
    if (isErr) {
      setErrMsg(msg);
      setNotice(null);
    } else {
      setNotice(msg);
      setErrMsg(null);
    }
  };

  // Forms
  const [deviceLabel, setDeviceLabel] = useState('我的 PWA 设备');
  const [tgLabel, setTgLabel] = useState('Telegram 私聊');
  const [tgChatId, setTgChatId] = useState('');
  const [tgToken, setTgToken] = useState('');

  const [proxyName, setProxyName] = useState('');
  const [proxyProto, setProxyProto] = useState<'SOCKS5' | 'HTTP' | 'HTTPS' | 'SOCKS5H'>('SOCKS5');
  const [proxyHost, setProxyHost] = useState('');
  const [proxyPort, setProxyPort] = useState('1080');
  const [proxyUser, setProxyUser] = useState('');
  const [proxyPass, setProxyPass] = useState('');
  const [proxyRegion, setProxyRegion] = useState('');
  const [batchLines, setBatchLines] = useState('');

  const [curPw, setCurPw] = useState('');
  const [newPw, setNewPw] = useState('');

  const { data: targets = [] } = useQuery({ queryKey: ['targets'], queryFn: api.listTargets });
  const { data: rules = [] } = useQuery({ queryKey: ['rules'], queryFn: api.listRules });
  const { data: quiet } = useQuery({ queryKey: ['quiet-hours'], queryFn: api.getQuietHours });
  const { data: proxies = [] } = useQuery({ queryKey: ['proxies'], queryFn: api.listProxies });
  const { data: health } = useQuery({ queryKey: ['health'], queryFn: api.getHealth, refetchInterval: 15_000 });

  const addTg = useMutation({
    mutationFn: () =>
      api.addTelegramTarget({
        label: tgLabel.trim() || 'Telegram 私聊',
        chat_id: tgChatId.trim(),
        bot_token: tgToken.trim() || undefined,
      }),
    onSuccess: () => {
      setTgChatId('');
      setTgToken('');
      void qc.invalidateQueries({ queryKey: ['targets'] });
      flash('已添加 Telegram 私聊目标');
    },
    onError: (e) => flash(e instanceof Error ? e.message : '添加失败', true),
  });

  const updateTarget = useMutation({
    mutationFn: ({ id, body }: { id: string; body: Parameters<typeof api.updateTarget>[1] }) =>
      api.updateTarget(id, body),
    onSuccess: () => qc.invalidateQueries({ queryKey: ['targets'] }),
    onError: (e) => flash(e instanceof Error ? e.message : '更新推送目标失败', true),
  });

  const deleteTarget = useMutation({
    mutationFn: api.deleteTarget,
    onSuccess: () => qc.invalidateQueries({ queryKey: ['targets'] }),
    onError: (e) => flash(e instanceof Error ? e.message : '删除推送目标失败', true),
  });

  const testTarget = useMutation({
    mutationFn: api.testTarget,
    onSuccess: (res) => {
      void qc.invalidateQueries({ queryKey: ['targets'] });
      flash(`测试推送已送达（${res.receipt}）`);
    },
    onError: (e) => flash(e instanceof Error ? e.message : '测试推送失败', true),
  });

  const updateRule = useMutation({
    mutationFn: ({ id, body }: { id: string; body: { trigger_value?: string; recover_value?: string; enabled?: boolean } }) =>
      api.updateRule(id, body),
    onSuccess: () => {
      void qc.invalidateQueries({ queryKey: ['rules'] });
      flash('风险规则已更新（版本号已递增）');
    },
    onError: (e) => flash(e instanceof Error ? e.message : '更新风险规则失败', true),
  });

  const updateQuiet = useMutation({
    mutationFn: api.updateQuietHours,
    onSuccess: () => qc.invalidateQueries({ queryKey: ['quiet-hours'] }),
    onError: (e) => flash(e instanceof Error ? e.message : '更新免打扰设置失败', true),
  });

  const createProxy = useMutation({
    mutationFn: () =>
      api.createProxy({
        name: proxyName.trim(),
        protocol: proxyProto,
        host: proxyHost.trim(),
        port: Number(proxyPort),
        username: proxyUser.trim() || undefined,
        password: proxyPass || undefined,
        region: proxyRegion.trim() || undefined,
      }),
    onSuccess: () => {
      setProxyName('');
      setProxyHost('');
      setProxyUser('');
      setProxyPass('');
      setProxyRegion('');
      void qc.invalidateQueries({ queryKey: ['proxies'] });
      flash('已添加代理节点（凭据已加密保存）');
    },
    onError: (e) => flash(e instanceof Error ? e.message : '添加代理失败', true),
  });

  const batchProxy = useMutation({
    mutationFn: () => api.batchProxies(batchLines),
    onSuccess: (rows) => {
      setBatchLines('');
      void qc.invalidateQueries({ queryKey: ['proxies'] });
      flash(`已批量导入 ${rows.length} 个代理节点`);
    },
    onError: (e) => flash(e instanceof Error ? e.message : '批量导入失败', true),
  });

  const testProxy = useMutation({
    mutationFn: api.testProxy,
    onSuccess: () => qc.invalidateQueries({ queryKey: ['proxies'] }),
    onError: (e) => flash(e instanceof Error ? e.message : '代理测速失败', true),
  });

  const deleteProxy = useMutation({
    mutationFn: api.deleteProxy,
    onSuccess: () => qc.invalidateQueries({ queryKey: ['proxies'] }),
    onError: (e) => flash(e instanceof Error ? e.message : '删除失败', true),
  });

  const retryDelivery = useMutation({
    mutationFn: api.retryDelivery,
    onSuccess: () => {
      void qc.invalidateQueries({ queryKey: ['health'] });
      flash('已重新入队待发任务');
    },
    onError: (e) => flash(e instanceof Error ? e.message : '重试失败', true),
  });

  const changePw = useMutation({
    mutationFn: () => api.changePassword(curPw, newPw),
    onSuccess: async () => {
      setCurPw('');
      setNewPw('');
      await refreshAuth();
      flash('管理员密码已更新');
    },
    onError: (e) => flash(e instanceof Error ? e.message : '修改密码失败', true),
  });

  const handleSubscribePwa = async () => {
    const res = await push.subscribe(deviceLabel);
    if (res) {
      void qc.invalidateQueries({ queryKey: ['targets'] });
      flash('已绑定本机 PWA 推送（默认开启：仓位、资金、风险）');
    }
  };

  return (
    <div className="space-y-6">
      <div>
        <h1 className="text-[28px] md:text-[30px] leading-tight">设置与订阅矩阵</h1>
        <p className="text-[13px] text-[#6C6A64] mt-0.5">
          管理 PWA 设备、Telegram 私聊、全局三开关订阅、滞回风险规则、免打扰时段与代理池。
        </p>
      </div>

      {notice ? (
        <div className="rounded-[10px] bg-[#E4F5EE] border border-[#B8E3D3] px-4 py-2.5 text-[13px] text-[#1D7455]">
          {notice}
        </div>
      ) : null}
      {errMsg ? (
        <div className="rounded-[10px] bg-[#FAEAEA] border border-[#EFC6C6] px-4 py-2.5 text-[13px] text-[#C64545]">
          {errMsg}
        </div>
      ) : null}

      {/* 1. Push Channels: PWA + Telegram Private Chat (NO TG trade group) */}
      <section className="grid grid-cols-1 lg:grid-cols-2 gap-4">
        <div className="surface-card p-5 space-y-3">
          <div className="flex items-center gap-2">
            <Smartphone className="h-4 w-4 text-[#CC785C]" strokeWidth={1.6} />
            <h2 className="text-[15px] font-medium text-[#141413]">PWA 推送（支持仓位 / 资金 / 风险）</h2>
          </div>
          <p className="text-[12.5px] text-[#6C6A64] leading-relaxed">
            新增设备默认同时开启<strong>仓位变动、资金划转、风险提醒</strong>。iPhone（iOS 16.4+）请先在 HTTPS 域名下通过 Safari「添加到主屏幕」，再从桌面图标打开后点击绑定。
          </p>
          {push.isIosStandaloneNeeded ? (
            <div className="rounded-[8px] bg-[#FBF1DF] border border-[#EAD0A2] px-3 py-2 text-[12px] text-[#9E5E0A]">
              检测到当前为 iOS Safari 浏览器标签页，请先点底部分享按钮选择「添加到主屏幕」后再启用通知。
            </div>
          ) : null}
          {!push.isSecure ? (
            <div className="rounded-[8px] bg-[#FBF1DF] border border-[#EAD0A2] px-3 py-2 text-[12px] text-[#9E5E0A]">
              当前不是 HTTPS 安全上下文（仅 localhost 例外），生产环境请在 Caddy 中配置域名自动签发 HTTPS。
            </div>
          ) : null}
          {push.error ? (
            <div className="rounded-[8px] bg-[#FAEAEA] border border-[#EFC6C6] px-3 py-2 text-[12px] text-[#C64545]">
              {push.error}
            </div>
          ) : null}
          <div className="flex gap-2">
            <input
              type="text"
              value={deviceLabel}
              onChange={(e) => setDeviceLabel(e.target.value)}
              placeholder="设备名称，如 iPhone 16 Pro"
              className="input-warm flex-1"
            />
            <button
              type="button"
              disabled={push.busy || !push.supported}
              onClick={() => void handleSubscribePwa()}
              className="btn-primary whitespace-nowrap"
            >
              <Bell className="h-3.5 w-3.5" strokeWidth={1.6} />
              {push.busy ? '授权中...' : '启用本机推送'}
            </button>
          </div>
        </div>

        <form
          onSubmit={(e: FormEvent) => {
            e.preventDefault();
            addTg.mutate();
          }}
          className="surface-card p-5 space-y-3"
        >
          <div className="flex items-center gap-2">
            <Send className="h-4 w-4 text-[#3B66B0]" strokeWidth={1.6} />
            <h2 className="text-[15px] font-medium text-[#141413]">Telegram 私聊目标</h2>
          </div>
          <p className="text-[12.5px] text-[#6C6A64]">
            仅支持个人私聊（不使用 Telegram 成交群）。
            {health?.telegram_env_configured
              ? '已检测到全局 TELEGRAM_BOT_TOKEN，下方 Token 可留空。'
              : '可在 .env 设置全局 TELEGRAM_BOT_TOKEN，或在此单独填写。'}
          </p>
          <div className="grid grid-cols-2 gap-2">
            <input
              type="text"
              value={tgLabel}
              onChange={(e) => setTgLabel(e.target.value)}
              placeholder="备注名（如 Telegram 私聊）"
              className="input-warm"
            />
            <input
              type="text"
              required
              value={tgChatId}
              onChange={(e) => setTgChatId(e.target.value)}
              placeholder="私聊 Chat ID（正数）"
              className="input-warm num"
            />
          </div>
          <div className="flex gap-2">
            <input
              type="password"
              value={tgToken}
              onChange={(e) => setTgToken(e.target.value)}
              placeholder="Bot Token（可选，将加密保存）"
              className="input-warm flex-1"
            />
            <button type="submit" disabled={addTg.isPending} className="btn-secondary whitespace-nowrap">
              <Plus className="h-3.5 w-3.5" strokeWidth={1.6} />
              添加私聊
            </button>
          </div>
        </form>
      </section>

      {/* 2. Global Default Subscription Matrix */}
      <section className="surface-card overflow-hidden">
        <div className="px-4 py-3 bg-[#F5F0E8] border-b border-[#E6DFD8] flex items-center justify-between">
          <div className="text-[14px] font-medium text-[#141413]">全局默认订阅矩阵</div>
          <div className="text-[12px] text-[#6C6A64]">单个组合可在详情页「单组合订阅」独立覆盖</div>
        </div>
        {targets.length === 0 ? (
          <div className="p-8 text-center text-[13px] text-[#8E8B82]">
            尚未添加任何推送目标，请使用上方卡片启用本机 PWA 推送或添加 Telegram 私聊。
          </div>
        ) : (
          <div className="overflow-x-auto">
            <table className="w-full text-left border-collapse min-w-[680px]">
              <thead>
                <tr className="border-b border-[#E6DFD8] bg-[#FAF9F5] text-[11.5px] font-medium text-[#6C6A64]">
                  <th className="py-2.5 px-4">接收目标</th>
                  <th className="py-2.5 px-3 text-center">仓位变动</th>
                  <th className="py-2.5 px-3 text-center">资金划转</th>
                  <th className="py-2.5 px-3 text-center">风险提醒</th>
                  <th className="py-2.5 px-3 text-center">状态</th>
                  <th className="py-2.5 px-4 text-right">操作</th>
                </tr>
              </thead>
              <tbody>
                {targets.map((t) => (
                  <tr key={t.id} className="border-b border-[#EBE6DF] last:border-b-0">
                    <td className="py-3 px-4">
                      <div className="flex items-center gap-2">
                        {t.channel === 'telegram' ? (
                          <Send className="h-4 w-4 text-[#3B66B0]" strokeWidth={1.5} />
                        ) : (
                          <Smartphone className="h-4 w-4 text-[#CC785C]" strokeWidth={1.5} />
                        )}
                        <div>
                          <div className="text-[13.5px] font-medium text-[#141413]">{t.label}</div>
                          <div className="num text-[11px] text-[#8E8B82]">
                            {t.destination_masked}
                            {t.last_sent_at ? ` · 最近送达 ${fmtRelative(t.last_sent_at)}` : ''}
                          </div>
                          {t.last_error ? <div className="text-[11px] text-[#C64545] mt-0.5">{t.last_error}</div> : null}
                        </div>
                      </div>
                    </td>
                    {(['default_position', 'default_funds', 'default_risk'] as const).map((field) => {
                      const on = t[field];
                      return (
                        <td key={field} className="py-3 px-3 text-center">
                          <button
                            type="button"
                            onClick={() => updateTarget.mutate({ id: t.id, body: { [field]: !on } })}
                            className={`inline-flex items-center justify-center gap-1 h-[30px] w-[78px] rounded-[8px] border text-[12px] font-medium cursor-pointer ${
                              on
                                ? 'bg-[#E4F5EE] border-[#7CC8AD] text-[#1D7455]'
                                : 'bg-[#EFE9DE] border-[#CFC7BC] text-[#6C6A64]'
                            }`}
                          >
                            {on ? <Check className="h-3.5 w-3.5" strokeWidth={2} /> : null}
                            {on ? '开启' : '关闭'}
                          </button>
                        </td>
                      );
                    })}
                    <td className="py-3 px-3 text-center">
                      <button
                        type="button"
                        onClick={() => updateTarget.mutate({ id: t.id, body: { enabled: !t.enabled } })}
                        className={`rounded-full px-2.5 py-0.5 text-[11px] border cursor-pointer ${
                          t.enabled
                            ? 'bg-[#E4F5EE] border-[#B8E3D3] text-[#1D7455]'
                            : 'bg-[#EFE9DE] border-[#DDD6CC] text-[#6C6A64]'
                        }`}
                      >
                        {t.enabled ? '启用' : '停用'}
                      </button>
                    </td>
                    <td className="py-3 px-4 text-right whitespace-nowrap space-x-1.5">
                      <button
                        type="button"
                        disabled={testTarget.isPending}
                        onClick={() => testTarget.mutate(t.id)}
                        className="btn-secondary h-[30px] text-[12px]"
                      >
                        测试
                      </button>
                      <button
                        type="button"
                        onClick={() => deleteTarget.mutate(t.id)}
                        className="btn-secondary h-[30px] px-2 text-[#C64545]"
                        title="移除目标"
                      >
                        <Trash2 className="h-3.5 w-3.5" strokeWidth={1.5} />
                      </button>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </section>

      {/* 3. Risk Rules (Hysteresis) & Quiet Hours */}
      <div className="grid grid-cols-1 xl:grid-cols-12 gap-4 items-start">
        <section className="xl:col-span-8 surface-card overflow-hidden">
          <div className="px-4 py-3 bg-[#F5F0E8] border-b border-[#E6DFD8] text-[14px] font-medium text-[#141413]">
            全局风险规则（触发线 / 恢复线滞回防刷屏）
          </div>
          <div className="divide-y divide-[#EBE6DF]">
            {rules.map((r) => (
              <RuleRow key={`${r.id}:${r.version}`} rule={r} onSave={(body) => updateRule.mutate({ id: r.id, body })} />
            ))}
          </div>
        </section>

        <section className="xl:col-span-4 surface-card p-5 space-y-4">
          <h2 className="text-[15px] font-medium text-[#141413]">静音与免打扰（{getTzLabel()}）</h2>
          {quiet ? (
            <div className="space-y-3 text-[13px]">
              <label className="flex items-center justify-between py-1 cursor-pointer">
                <span className="text-[#141413] font-medium">全部静音（最高优先级）</span>
                <input
                  type="checkbox"
                  checked={quiet.global_mute}
                  onChange={(e) => updateQuiet.mutate({ global_mute: e.target.checked })}
                  className="h-4 w-4 accent-[#CC785C]"
                />
              </label>
              <label className="flex items-center justify-between py-1 border-t border-[#EBE6DF] pt-3 cursor-pointer">
                <span>启用免打扰时段</span>
                <input
                  type="checkbox"
                  checked={quiet.dnd_enabled}
                  onChange={(e) => updateQuiet.mutate({ dnd_enabled: e.target.checked })}
                  className="h-4 w-4 accent-[#CC785C]"
                />
              </label>
              <div className="grid grid-cols-2 gap-2">
                <div>
                  <label className="block text-[11px] text-[#6C6A64] mb-1">开始</label>
                  <input
                    type="time"
                    value={quiet.dnd_start_hhmm}
                    onChange={(e) => updateQuiet.mutate({ dnd_start_hhmm: e.target.value })}
                    className="input-warm w-full num"
                  />
                </div>
                <div>
                  <label className="block text-[11px] text-[#6C6A64] mb-1">结束</label>
                  <input
                    type="time"
                    value={quiet.dnd_end_hhmm}
                    onChange={(e) => updateQuiet.mutate({ dnd_end_hhmm: e.target.value })}
                    className="input-warm w-full num"
                  />
                </div>
              </div>
              <label className="flex items-center justify-between py-1 cursor-pointer">
                <span className="text-[12.5px] text-[#3D3D3A]">允许风险提醒穿透免打扰</span>
                <input
                  type="checkbox"
                  checked={quiet.allow_risk_breakthrough}
                  onChange={(e) => updateQuiet.mutate({ allow_risk_breakthrough: e.target.checked })}
                  className="h-4 w-4 accent-[#CC785C]"
                />
              </label>
              <p className="text-[11.5px] text-[#8E8B82]">
                静音与免打扰期间的动态仍保留在 Web 时间线中，不会丢失。
              </p>
            </div>
          ) : null}
        </section>
      </div>

      {/* 4. Proxy Pool */}
      <section className="surface-card overflow-hidden">
        <div className="px-4 py-3 bg-[#F5F0E8] border-b border-[#E6DFD8] flex items-center gap-2">
          <Server className="h-4 w-4 text-[#CC785C]" strokeWidth={1.6} />
          <div className="text-[14px] font-medium text-[#141413]">代理池管理（凭据后端加密，不回传明文）</div>
        </div>
        <div className="overflow-x-auto">
          <table className="w-full text-left border-collapse min-w-[680px]">
            <thead>
              <tr className="border-b border-[#E6DFD8] bg-[#FAF9F5] text-[11.5px] font-medium text-[#6C6A64]">
                <th className="py-2.5 px-4">节点名称</th>
                <th className="py-2.5 px-3">协议 / 地址</th>
                <th className="py-2.5 px-3">状态 / 延迟</th>
                <th className="py-2.5 px-3 text-right">绑定组合</th>
                <th className="py-2.5 px-4 text-right">操作</th>
              </tr>
            </thead>
            <tbody>
              {proxies.map((p) => (
                <tr key={p.id} className="border-b border-[#EBE6DF] last:border-b-0">
                  <td className="py-2.5 px-4">
                    <div className="text-[13.5px] font-medium text-[#141413]">{p.name}</div>
                    {p.region ? <div className="text-[11px] text-[#8E8B82]">{p.region}</div> : null}
                  </td>
                  <td className="py-2.5 px-3 num text-[12px] text-[#3D3D3A]">
                    {p.is_builtin ? 'DIRECT（内置直连）' : `${p.protocol}://${p.host}:${p.port}${p.username ? ' (鉴权)' : ''}`}
                  </td>
                  <td className="py-2.5 px-3">
                    <div className="flex items-center gap-2">
                      <span
                        className={`rounded-full px-2 py-0.5 text-[11px] border ${
                          p.status === 'online'
                            ? 'bg-[#E4F5EE] border-[#B8E3D3] text-[#1D7455]'
                            : p.status === 'circuit_open'
                            ? 'bg-[#FAEAEA] border-[#EFC6C6] text-[#C64545]'
                            : 'bg-[#FBF1DF] border-[#EAD0A2] text-[#9E5E0A]'
                        }`}
                      >
                        {p.status === 'online' ? '在线' : p.status === 'circuit_open' ? '熔断冷却' : '降级'}
                      </span>
                      <span className="num text-[11.5px] text-[#6C6A64]">
                        {p.latency_ms !== null ? `${p.latency_ms}ms` : '—'}
                      </span>
                    </div>
                    {p.last_error ? <div className="text-[11px] text-[#C64545] mt-0.5">{p.last_error}</div> : null}
                  </td>
                  <td className="py-2.5 px-3 text-right num text-[12.5px] text-[#3D3D3A]">{p.bound_trader_count}</td>
                  <td className="py-2.5 px-4 text-right space-x-1.5 whitespace-nowrap">
                    <button
                      type="button"
                      disabled={testProxy.isPending}
                      onClick={() => testProxy.mutate(p.id)}
                      className="btn-secondary h-[28px] text-[12px]"
                    >
                      测速
                    </button>
                    {!p.is_builtin ? (
                      <button
                        type="button"
                        onClick={() => deleteProxy.mutate(p.id)}
                        className="btn-secondary h-[28px] px-2 text-[#C64545]"
                      >
                        <Trash2 className="h-3.5 w-3.5" strokeWidth={1.5} />
                      </button>
                    ) : null}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>

        <div className="p-4 bg-[#FAF9F5] border-t border-[#EBE6DF] grid grid-cols-1 lg:grid-cols-2 gap-4">
          <form
            onSubmit={(e) => {
              e.preventDefault();
              createProxy.mutate();
            }}
            className="space-y-2"
          >
            <div className="text-[12.5px] font-medium text-[#141413]">新增单个代理节点</div>
            <div className="grid grid-cols-3 gap-2">
              <input required value={proxyName} onChange={(e) => setProxyName(e.target.value)} placeholder="名称 JP-1" className="input-warm h-[32px] text-[12px]" />
              <select value={proxyProto} onChange={(e) => setProxyProto(e.target.value as typeof proxyProto)} className="input-warm h-[32px] text-[12px]">
                <option value="SOCKS5">SOCKS5</option>
                <option value="SOCKS5H">SOCKS5H</option>
                <option value="HTTP">HTTP</option>
                <option value="HTTPS">HTTPS</option>
              </select>
              <input value={proxyRegion} onChange={(e) => setProxyRegion(e.target.value)} placeholder="地区备注" className="input-warm h-[32px] text-[12px]" />
            </div>
            <div className="grid grid-cols-4 gap-2">
              <input required value={proxyHost} onChange={(e) => setProxyHost(e.target.value)} placeholder="Host / IP" className="input-warm h-[32px] text-[12px] col-span-2 num" />
              <input required value={proxyPort} onChange={(e) => setProxyPort(e.target.value)} placeholder="端口" className="input-warm h-[32px] text-[12px] num" />
              <input value={proxyUser} onChange={(e) => setProxyUser(e.target.value)} placeholder="账号(可选)" className="input-warm h-[32px] text-[12px]" />
            </div>
            <div className="flex gap-2">
              <input type="password" value={proxyPass} onChange={(e) => setProxyPass(e.target.value)} placeholder="密码(可选)" className="input-warm h-[32px] text-[12px] flex-1" />
              <button type="submit" disabled={createProxy.isPending} className="btn-secondary h-[32px] text-[12px]">
                添加节点
              </button>
            </div>
          </form>

          <div className="space-y-2">
            <div className="text-[12.5px] font-medium text-[#141413]">多行批量导入</div>
            <textarea
              rows={3}
              value={batchLines}
              onChange={(e) => setBatchLines(e.target.value)}
              placeholder={'socks5://user:pass@1.2.3.4:1080#JP-1\nhttp://5.6.7.8:8080#SG-1'}
              className="input-warm w-full h-auto py-2 text-[12px] num"
            />
            <button
              type="button"
              disabled={!batchLines.trim() || batchProxy.isPending}
              onClick={() => batchProxy.mutate()}
              className="btn-secondary h-[32px] text-[12px]"
            >
              解析并导入
            </button>
          </div>
        </div>
      </section>

      {/* 5. System Health & Admin Password */}
      <div className="grid grid-cols-1 lg:grid-cols-12 gap-4 items-start">
        <section className="lg:col-span-7 surface-card p-5 space-y-3">
          <div className="flex items-center gap-2">
            <Activity className="h-4 w-4 text-[#228B67]" strokeWidth={1.6} />
            <h2 className="text-[15px] font-medium text-[#141413]">监控健康状态</h2>
          </div>
          {health ? (
            <>
              <div className="grid grid-cols-2 sm:grid-cols-4 gap-2.5 text-[12px]">
                <div className="rounded-[8px] bg-[#FAF9F5] border border-[#EBE6DF] p-2.5">
                  <div className="text-[#8E8B82]">Worker 进程</div>
                  <div className={`font-medium mt-0.5 ${health.worker_status === 'running' ? 'text-[#228B67]' : 'text-[#C64545]'}`}>
                    {health.worker_status === 'running' ? '运行中' : health.worker_status}
                  </div>
                </div>
                <div className="rounded-[8px] bg-[#FAF9F5] border border-[#EBE6DF] p-2.5">
                  <div className="text-[#8E8B82]">行情 WS</div>
                  <div className={`font-medium mt-0.5 ${health.ws_connected ? 'text-[#228B67]' : 'text-[#B87414]'}`}>
                    {health.ws_connected ? '已连接' : '未连接'}
                  </div>
                </div>
                <div className="rounded-[8px] bg-[#FAF9F5] border border-[#EBE6DF] p-2.5">
                  <div className="text-[#8E8B82]">待发队列</div>
                  <div className="num font-medium text-[#141413] mt-0.5">{health.outbox_pending}</div>
                </div>
                <div className="rounded-[8px] bg-[#FAF9F5] border border-[#EBE6DF] p-2.5">
                  <div className="text-[#8E8B82]">失败任务</div>
                  <div className={`num font-medium mt-0.5 ${health.outbox_failed > 0 ? 'text-[#C64545]' : 'text-[#141413]'}`}>
                    {health.outbox_failed}
                  </div>
                </div>
              </div>
              {health.recent_failures.length > 0 ? (
                <div className="space-y-1.5 pt-1">
                  <div className="text-[12px] font-medium text-[#6C6A64]">最近失败投递</div>
                  {health.recent_failures.map((f) => (
                    <div key={f.id} className="rounded-[8px] bg-[#FAEAEA]/60 border border-[#EFC6C6] px-3 py-2 flex items-center justify-between gap-2 text-[12px]">
                      <div className="min-w-0">
                        <span className="font-medium text-[#141413]">{f.target_label}</span>
                        <span className="text-[#C64545] ml-2 truncate">{f.last_error}</span>
                      </div>
                      <button type="button" onClick={() => retryDelivery.mutate(f.id)} className="btn-secondary h-[26px] text-[11px] shrink-0">
                        <RefreshCw className="h-3 w-3" strokeWidth={1.5} />
                        重试
                      </button>
                    </div>
                  ))}
                </div>
              ) : null}
            </>
          ) : null}
        </section>

        <form
          onSubmit={(e) => {
            e.preventDefault();
            changePw.mutate();
          }}
          className="lg:col-span-5 surface-card p-5 space-y-3"
        >
          <div className="flex items-center gap-2">
            <KeyRound className="h-4 w-4 text-[#CC785C]" strokeWidth={1.6} />
            <h2 className="text-[15px] font-medium text-[#141413]">安全与管理员密码</h2>
          </div>
          <div className="text-[12px] text-[#6C6A64]">
            当前账号：<span className="text-[#141413] font-medium">{user?.username}</span> · 令牌有效期至{' '}
            <span className="num text-[#141413]">{fmtUtc8(user?.expires_at)}</span>
          </div>
          <input
            type="password"
            required
            value={curPw}
            onChange={(e) => setCurPw(e.target.value)}
            placeholder="当前密码"
            className="input-warm w-full"
          />
          <input
            type="password"
            required
            minLength={8}
            value={newPw}
            onChange={(e) => setNewPw(e.target.value)}
            placeholder="新密码（至少 8 位）"
            className="input-warm w-full"
          />
          <button type="submit" disabled={changePw.isPending} className="btn-primary w-full">
            更新管理员密码
          </button>
        </form>
      </div>
    </div>
  );
}

const NON_HYSTERESIS_HINT: Record<string, string> = {
  underwater_deposit_pct: '按单笔判定',
  underwater_hold_hours: '浮盈≥0.5%/30m/平仓复位',
};

function RuleRow({
  rule,
  onSave,
}: {
  rule: RiskRule;
  onSave: (body: { trigger_value?: string; recover_value?: string; enabled?: boolean }) => void;
}) {
  const [trig, setTrig] = useState(rule.trigger_value);
  const [rec, setRec] = useState(rule.recover_value);
  const noHysteresisHint = NON_HYSTERESIS_HINT[rule.metric];
  const dirty = trig !== rule.trigger_value || (!noHysteresisHint && rec !== rule.recover_value);

  return (
    <div className="px-4 py-3.5 flex flex-col sm:flex-row sm:items-center justify-between gap-3">
      <div className="min-w-0">
        <div className="flex items-center gap-2">
          <span className="text-[13.5px] font-medium text-[#141413]">{rule.name}</span>
          <span className="num text-[11px] rounded-[4px] bg-[#EFE9DE] px-1.5 py-0.5 text-[#6C6A64]">v{rule.version}</span>
        </div>
        <p className="text-[12px] text-[#6C6A64] mt-0.5">{rule.description}</p>
      </div>
      <div className="flex items-center gap-2 shrink-0">
        <label className="flex items-center gap-1 text-[11.5px] text-[#6C6A64]">
          触发
          <input value={trig} onChange={(e) => setTrig(e.target.value)} className="input-warm w-[62px] h-[30px] text-right num text-[12px]" />
          <span className="num">{rule.unit}</span>
        </label>
        {noHysteresisHint ? (
          <span className="text-[11px] text-[#8E8B82] bg-[#F5F0E8] border border-[#E6DFD8] rounded-[6px] px-2 py-1 whitespace-nowrap">
            {noHysteresisHint}
          </span>
        ) : (
          <label className="flex items-center gap-1 text-[11.5px] text-[#6C6A64]">
            恢复
            <input value={rec} onChange={(e) => setRec(e.target.value)} className="input-warm w-[62px] h-[30px] text-right num text-[12px]" />
            <span className="num">{rule.unit}</span>
          </label>
        )}
        {dirty ? (
          <button
            type="button"
            onClick={() => onSave(noHysteresisHint ? { trigger_value: trig } : { trigger_value: trig, recover_value: rec })}
            className="btn-primary h-[30px] text-[12px]"
          >
            保存
          </button>
        ) : null}
        <button
          type="button"
          onClick={() => onSave({ enabled: !rule.enabled })}
          className={`relative inline-flex h-[22px] w-[38px] items-center rounded-full transition-colors cursor-pointer ${
            rule.enabled ? 'bg-[#CC785C]' : 'bg-[#D5CCC2]'
          }`}
          title={rule.enabled ? '点击关闭' : '点击启用'}
        >
          <span
            className={`inline-block h-[16px] w-[16px] transform rounded-full bg-white transition-transform ${
              rule.enabled ? 'translate-x-[19px]' : 'translate-x-[3px]'
            }`}
          />
        </button>
      </div>
    </div>
  );
}
