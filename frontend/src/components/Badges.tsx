import { fmtRelative } from '../lib/format';
import type { SyncStatus, Topic } from '../api/types';

export function StatusPill({ status, lastTrustedAt, progress }: { status: SyncStatus; lastTrustedAt?: string | null; progress?: string | null }) {
  if (status === 'healthy') {
    return (
      <span className="inline-flex items-center gap-1.5 rounded-full bg-[#E4F5EE] border border-[#B8E3D3] px-2.5 py-0.5 text-[11px] font-medium text-[#1D7455] whitespace-nowrap">
        <span className="h-1.5 w-1.5 rounded-full bg-[#228B67]" />
        正常{lastTrustedAt ? <span className="num text-[#228B67]/85">· {fmtRelative(lastTrustedAt)}</span> : null}
      </span>
    );
  }
  if (status === 'syncing') {
    return (
      <span className="inline-flex items-center gap-1.5 rounded-full bg-[#EAF0FA] border border-[#C5D5F0] px-2.5 py-0.5 text-[11px] font-medium text-[#2B5091] whitespace-nowrap">
        <span className="h-1.5 w-1.5 rounded-full bg-[#3B66B0] animate-pulse-dot" />
        {progress ? progress : '同步中'}
      </span>
    );
  }
  if (status === 'stale') {
    return (
      <span className="inline-flex items-center gap-1.5 rounded-full bg-[#FBF1DF] border border-[#EAD0A2] px-2.5 py-0.5 text-[11px] font-medium text-[#9E5E0A] whitespace-nowrap">
        <span className="h-1.5 w-1.5 rounded-full bg-[#D48A1E]" />
        数据过期{lastTrustedAt ? <span className="num">· {fmtRelative(lastTrustedAt)}</span> : null}
      </span>
    );
  }
  return (
    <span className="inline-flex items-center gap-1.5 rounded-full bg-[#EFE9DE] border border-[#DDD6CC] px-2.5 py-0.5 text-[11px] font-medium text-[#6C6A64] whitespace-nowrap">
      <span className="h-1.5 w-1.5 rounded-full bg-[#8E8B82]" />
      已暂停
    </span>
  );
}

export function TopicBadge({ topic, dark = false, recovered }: { topic: Topic | string; dark?: boolean; recovered?: boolean }) {
  if (topic === 'risk' && recovered) {
    return <span className="rounded-full bg-[#E4F5EE] border border-[#B8E3D3] px-2 py-0.5 text-[11px] font-medium text-[#1D7455]">风险恢复</span>;
  }
  if (topic === 'risk') {
    return (
      <span
        className={
          dark
            ? 'inline-flex items-center rounded-full bg-[#3A2B14] border border-[#6E4D1B] px-2 py-0.5 text-[11px] font-medium text-[#F3C270] whitespace-nowrap'
            : 'inline-flex items-center rounded-full bg-[#FBF1DF] border border-[#EAD0A2] px-2 py-0.5 text-[11px] font-medium text-[#9E5E0A] whitespace-nowrap'
        }
      >
        风险提醒
      </span>
    );
  }
  if (topic === 'funds') {
    return (
      <span
        className={
          dark
            ? 'inline-flex items-center rounded-full bg-[#1C2A42] border border-[#304970] px-2 py-0.5 text-[11px] font-medium text-[#9AC0F5] whitespace-nowrap'
            : 'inline-flex items-center rounded-full bg-[#EAF0FA] border border-[#C5D5F0] px-2 py-0.5 text-[11px] font-medium text-[#2B5091] whitespace-nowrap'
        }
      >
        资金划转
      </span>
    );
  }
  return (
    <span
      className={
        dark
          ? 'inline-flex items-center rounded-full bg-[#2A2825] border border-[#3D3A35] px-2 py-0.5 text-[11px] font-medium text-[#D6D2CA] whitespace-nowrap'
          : 'inline-flex items-center rounded-full bg-[#EFE9DE] border border-[#DDD6CC] px-2 py-0.5 text-[11px] font-medium text-[#3D3D3A] whitespace-nowrap'
      }
    >
      仓位变动
    </span>
  );
}

export function MergeChip({ count, windowSeconds }: { count: number; windowSeconds?: number | null }) {
  if (count <= 1) return null;
  return (
    <span className="num inline-flex items-center rounded-[6px] bg-[#F5F0E8] border border-[#E6DFD8] px-1.5 py-0.5 text-[11px] text-[#6C6A64] whitespace-nowrap">
      合并 {count} 笔 {windowSeconds ? (windowSeconds >= 60 ? `· ${Math.round(windowSeconds / 60)} 分钟` : `· ${windowSeconds} 秒`) : ''}
    </span>
  );
}

export function DirectionBadge({ side }: { side: string }) {
  if (side === 'SHORT') {
    return (
      <span className="inline-flex items-center rounded-[6px] bg-[#FAEAEA] border border-[#EFC6C6] px-1.5 py-0.5 text-[11px] font-medium text-[#C64545] whitespace-nowrap">
        空
      </span>
    );
  }
  return (
    <span className="inline-flex items-center rounded-[6px] bg-[#E4F5EE] border border-[#B8E3D3] px-1.5 py-0.5 text-[11px] font-medium text-[#228B67] whitespace-nowrap">
      多
    </span>
  );
}

export function ContextTag({ label }: { label: string }) {
  const isWarn =
    label.includes('补仓') ||
    label.includes('浮亏') ||
    label.includes('抽血') ||
    label.includes('估算') ||
    label.includes('规则') ||
    label.includes('扛单') ||
    label.includes('摊平') ||
    label.includes('上次可信');
  const isUnknown = !isWarn && (label.includes('补金') || label.includes('无K线') || label.includes('待确认'));
  const isGood = !isWarn && !isUnknown && (label.includes('盈利') || label.includes('顺势') || label.includes('止盈'));
  if (isWarn) {
    return (
      <span className="inline-flex items-center rounded-[6px] bg-[#FBF1DF] border border-[#EAD0A2] px-1.5 py-0.5 text-[11px] font-medium text-[#9E5E0A] whitespace-nowrap">
        {label}
      </span>
    );
  }
  if (isUnknown) {
    return (
      <span className="inline-flex items-center rounded-[6px] bg-[#EAF0FA] border border-[#C5D5F0] px-1.5 py-0.5 text-[11px] font-medium text-[#2B5091] whitespace-nowrap">
        {label}
      </span>
    );
  }
  if (isGood) {
    return (
      <span className="inline-flex items-center rounded-[6px] bg-[#E4F5EE] border border-[#B8E3D3] px-1.5 py-0.5 text-[11px] font-medium text-[#1D7455] whitespace-nowrap">
        {label}
      </span>
    );
  }
  return (
    <span className="inline-flex items-center rounded-[6px] bg-[#EFE9DE] border border-[#DDD6CC] px-1.5 py-0.5 text-[11px] font-medium text-[#6C6A64] whitespace-nowrap">
      {label}
    </span>
  );
}

export function DeliveryStatusPill({ status }: { status: string }) {
  if (status === 'sent') {
    return <span className="inline-flex items-center rounded-full bg-[#1C3B2F] border border-[#2C614D] px-2 py-0.5 text-[11px] text-[#7BE0B8]">已送达</span>;
  }
  if (status === 'failed') {
    return <span className="inline-flex items-center rounded-full bg-[#3E1F1F] border border-[#6E3434] px-2 py-0.5 text-[11px] text-[#F29C9C]">失败</span>;
  }
  if (status === 'cancelled') {
    return <span className="inline-flex items-center rounded-full bg-[#2A2825] border border-[#3E3B36] px-2 py-0.5 text-[11px] text-[#A09D96]">已取消</span>;
  }
  return <span className="inline-flex items-center rounded-full bg-[#3A2B14] border border-[#6E4D1B] px-2 py-0.5 text-[11px] text-[#F3C270]">待重试</span>;
}
