import type { ReactNode } from 'react';
import { Link, NavLink, useLocation } from 'react-router-dom';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import {
  Activity,
  BellOff,
  Compass,
  Eye,
  LogOut,
  Radio,
  Server,
  Settings,
  Volume2,
} from 'lucide-react';
import { api } from '../api/client';
import { useAuth } from '../hooks/useAuth';
import { useSSE } from '../hooks/useSSE';

const NAV_ITEMS = [
  { to: '/', label: '关注', icon: Eye, end: true },
  { to: '/feed', label: '动态', icon: Activity, end: false },
  { to: '/discover', label: '发现', icon: Compass, end: false },
  { to: '/settings', label: '设置', icon: Settings, end: false },
];

export function Layout({ children }: { children: ReactNode }) {
  const { user, logout } = useAuth();
  const { pathname } = useLocation();
  const qc = useQueryClient();
  const { connected: sseConnected } = useSSE(Boolean(user));

  const { data: health } = useQuery({
    queryKey: ['health'],
    queryFn: api.getHealth,
    refetchInterval: 20_000,
  });

  const { data: quiet } = useQuery({
    queryKey: ['quiet-hours'],
    queryFn: api.getQuietHours,
  });

  const toggleMute = useMutation({
    mutationFn: (global_mute: boolean) => api.updateQuietHours({ global_mute }),
    onSuccess: () => qc.invalidateQueries({ queryKey: ['quiet-hours'] }),
  });

  const pageTitle = (() => {
    if (pathname === '/') return '关注总览';
    if (pathname.startsWith('/feed')) return '统一动态';
    if (pathname.startsWith('/discover')) return '发现与关注';
    if (pathname.startsWith('/settings')) return '设置';
    if (pathname.startsWith('/traders/')) return '交易员详情';
    if (pathname.startsWith('/events/')) return '事件详情';
    return 'Copytrade';
  })();

  return (
    <div className="min-h-screen flex bg-[#FAF9F5] text-[#3D3D3A]">
      {/* Desktop Fixed Warm Obsidian Sidebar (220px) */}
      <aside className="hidden md:flex md:flex-col md:w-[220px] md:fixed md:inset-y-0 bg-[#181715] text-[#FAF9F5] border-r border-[#2A2724] z-30">
        <div className="h-[56px] px-4 flex items-center gap-2.5 border-b border-[#252320]">
          <Link to="/" className="flex items-center gap-2.5">
            <img src="/pwa-192.png" alt="Copytrade" className="h-7 w-7 rounded-[7px] border border-[#35322D]" />
            <div className="leading-none">
              <div className="font-serif text-[17px] font-medium tracking-tight text-[#FAF9F5]">Copytrade</div>
              <div className="text-[10px] tracking-widest uppercase text-[#A09D96] mt-0.5">Editorial Console</div>
            </div>
          </Link>
        </div>

        <nav className="flex-1 px-2.5 py-4 space-y-1">
          {NAV_ITEMS.map(({ to, label, icon: Icon, end }) => (
            <NavLink
              key={to}
              to={to}
              end={end}
              className={({ isActive }) =>
                `relative flex items-center gap-2.5 h-[38px] px-3 rounded-[8px] text-[13.5px] font-medium transition-colors ${
                  isActive
                    ? 'bg-[#252320] text-[#FAF9F5]'
                    : 'text-[#A09D96] hover:text-[#FAF9F5] hover:bg-[#201E1B]'
                }`
              }
            >
              {({ isActive }) => (
                <>
                  {isActive ? (
                    <span className="absolute left-0 top-2 bottom-2 w-[3px] rounded-r bg-[#CC785C]" />
                  ) : null}
                  <Icon className={`h-4 w-4 ${isActive ? 'text-[#CC785C]' : 'text-[#8E8B82]'}`} strokeWidth={1.5} />
                  <span>{label}</span>
                </>
              )}
            </NavLink>
          ))}
        </nav>

        {/* System Heartbeat & Global Mute */}
        <div className="px-3 py-3 border-t border-[#252320] space-y-2.5 text-[11.5px]">
          <div className="flex items-center justify-between px-1">
            <span className="inline-flex items-center gap-1.5 text-[#A09D96]">
              <Radio className="h-3.5 w-3.5" strokeWidth={1.5} />
              SSE 实时流
            </span>
            <span className="inline-flex items-center gap-1.5 num">
              <span
                className={`h-1.5 w-1.5 rounded-full ${
                  sseConnected ? 'bg-[#3BA88A]' : 'bg-[#D48A1E] animate-pulse-dot'
                }`}
              />
              <span className={sseConnected ? 'text-[#7BE0B8]' : 'text-[#F3C270]'}>
                {sseConnected ? '已连接' : '重连中'}
              </span>
            </span>
          </div>

          <div className="flex items-center justify-between px-1">
            <span className="inline-flex items-center gap-1.5 text-[#A09D96]">
              <Server className="h-3.5 w-3.5" strokeWidth={1.5} />
              代理线路
            </span>
            <span className="num text-[#FAF9F5]">
              {health ? `${health.proxies_online}/${health.proxies_total}` : '—'}
            </span>
          </div>

          <button
            type="button"
            onClick={() => toggleMute.mutate(!quiet?.global_mute)}
            disabled={toggleMute.isPending}
            className={`w-full h-[32px] px-2.5 rounded-[8px] border flex items-center justify-between text-[12px] transition-colors cursor-pointer ${
              quiet?.global_mute
                ? 'bg-[#3A2B14] border-[#6E4D1B] text-[#F3C270]'
                : 'bg-[#252320] border-[#35322D] text-[#D6D2CA] hover:bg-[#2E2B27]'
            }`}
          >
            <span className="inline-flex items-center gap-1.5">
              {quiet?.global_mute ? (
                <BellOff className="h-3.5 w-3.5" strokeWidth={1.5} />
              ) : (
                <Volume2 className="h-3.5 w-3.5" strokeWidth={1.5} />
              )}
              {quiet?.global_mute ? '已全部静音' : '推送正常'}
            </span>
            <span className="text-[10.5px] opacity-80">{quiet?.global_mute ? '点击恢复' : '静音'}</span>
          </button>

          <div className="pt-2 border-t border-[#252320] flex items-center justify-between px-1">
            <div className="truncate">
              <div className="text-[12px] text-[#FAF9F5] font-medium truncate">{user?.username ?? 'admin'}</div>
              <div className="text-[10px] text-[#8E8B82] num">会话 {user?.session_ttl_days ?? 30} 天</div>
            </div>
            <button
              type="button"
              onClick={() => void logout()}
              title="退出登录"
              className="p-1.5 rounded-[6px] text-[#A09D96] hover:text-[#FAF9F5] hover:bg-[#252320] cursor-pointer"
            >
              <LogOut className="h-4 w-4" strokeWidth={1.5} />
            </button>
          </div>
        </div>
      </aside>

      {/* Main Content Area */}
      <div className="flex-1 md:pl-[220px] pt-[calc(48px+env(safe-area-inset-top))] md:pt-0 flex flex-col min-w-0">
        {/* Mobile Fixed Opaque Top Header (48px + iOS safe-area-inset-top; alpha=1 clears iOS 26/27 top edge blur) */}
        <header className="md:hidden fixed top-0 inset-x-0 z-30 bg-[#FAF9F5] border-b border-[#E6DFD8] pt-safe">
          <div className="h-[48px] px-4 flex items-center justify-between">
            <div className="flex items-center gap-2 min-w-0">
              <span className={`h-2 w-2 rounded-full ${sseConnected ? 'bg-[#228B67]' : 'bg-[#D48A1E] animate-pulse-dot'}`} />
              <span className="font-serif text-[18px] font-medium text-[#141413] truncate">{pageTitle}</span>
            </div>
            <div className="flex items-center gap-2">
              {quiet?.global_mute ? (
                <button
                  type="button"
                  onClick={() => toggleMute.mutate(false)}
                  className="inline-flex items-center gap-1 rounded-full bg-[#FBF1DF] border border-[#EAD0A2] px-2 py-0.5 text-[11px] text-[#9E5E0A]"
                >
                  <BellOff className="h-3 w-3" strokeWidth={1.5} />
                  静音中
                </button>
              ) : null}
              <Link to="/discover" className="text-[12px] font-medium text-[#CC785C]">
                发现
              </Link>
            </div>
          </div>
        </header>

        {/* Default Password Warning Banner */}
        {user?.default_password_warning ? (
          <div className="bg-[#FBF1DF] border-b border-[#EAD0A2] px-4 md:px-6 py-2 text-[12px] text-[#9E5E0A] flex items-center justify-between gap-3">
            <span>当前仍在使用默认管理员密码，请在「设置 → 安全与密码」或 .env 中尽快修改。</span>
            <Link to="/settings" className="underline font-medium whitespace-nowrap">
              前往修改
            </Link>
          </div>
        ) : null}

        <main className="flex-1 w-full max-w-[1440px] mx-auto px-4 md:px-6 py-5 pb-24 md:pb-8 min-w-0">
          {children}
        </main>
      </div>

      {/* Mobile Sticky Bottom 4-Tab Bar */}
      <nav className="md:hidden fixed bottom-0 inset-x-0 z-30 bg-[#FAF9F5] border-t border-[#E6DFD8] pb-safe">
        <div className="grid grid-cols-4 h-[56px]">
          {NAV_ITEMS.map(({ to, label, icon: Icon, end }) => (
            <NavLink
              key={to}
              to={to}
              end={end}
              className={({ isActive }) =>
                `flex flex-col items-center justify-center gap-0.5 text-[11px] font-medium ${
                  isActive ? 'text-[#CC785C]' : 'text-[#6C6A64]'
                }`
              }
            >
              <Icon className="h-5 w-5" strokeWidth={1.5} />
              <span>{label}</span>
            </NavLink>
          ))}
        </div>
      </nav>
    </div>
  );
}
