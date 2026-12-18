import { Check, Send, Slash, Smartphone } from 'lucide-react';
import type { MatrixCell, OverrideState, TargetMatrixRow, Topic } from '../api/types';

const NEXT_STATE: Record<OverrideState, OverrideState> = {
  inherit: 'on',
  on: 'off',
  off: 'inherit',
};

const TOPIC_LABELS: Record<Topic, string> = {
  position: '仓位变动',
  funds: '资金划转',
  risk: '风险提醒',
};

export function SubscriptionMatrix({
  rows,
  onChange,
  disabled = false,
}: {
  rows: TargetMatrixRow[];
  onChange: (targetId: string, topic: Topic, nextState: OverrideState) => void;
  disabled?: boolean;
}) {
  if (rows.length === 0) {
    return (
      <div className="surface-soft-card p-6 text-center text-[13px] text-[#6C6A64]">
        尚未配置任何推送目标。请先在「设置」页启用本机 PWA 推送或添加 Telegram 私聊。
      </div>
    );
  }

  return (
    <div className="surface-card overflow-hidden">
      <div className="overflow-x-auto">
        <table className="w-full text-left border-collapse min-w-[560px]">
          <thead>
            <tr className="bg-[#F5F0E8] border-b border-[#E6DFD8] text-[12px] font-medium text-[#6C6A64]">
              <th className="py-3 px-4">接收目标</th>
              <th className="py-3 px-3 text-center">仓位变动</th>
              <th className="py-3 px-3 text-center">资金划转</th>
              <th className="py-3 px-3 text-center">风险提醒</th>
              <th className="py-3 px-4">生效说明</th>
            </tr>
          </thead>
          <tbody>
            {rows.map((row) => {
              const activeTopics = row.cells.filter((c) => c.effective).map((c) => TOPIC_LABELS[c.topic]);
              return (
                <tr key={row.target_id} className="border-b border-[#EBE6DF] last:border-b-0">
                  <td className="py-3 px-4">
                    <div className="flex items-center gap-2">
                      {row.channel === 'telegram' ? (
                        <Send className="h-4 w-4 text-[#3B66B0]" strokeWidth={1.5} />
                      ) : (
                        <Smartphone className="h-4 w-4 text-[#CC785C]" strokeWidth={1.5} />
                      )}
                      <div>
                        <div className="text-[13.5px] font-medium text-[#141413]">{row.label}</div>
                        <div className="text-[11px] text-[#8E8B82]">
                          {row.channel === 'telegram' ? 'Telegram 私聊' : 'PWA 设备'}
                          {!row.enabled ? ' · 已停用' : ''}
                        </div>
                      </div>
                    </div>
                  </td>
                  {row.cells.map((cell) => (
                    <td key={cell.topic} className="py-3 px-2.5 text-center">
                      <CellButton
                        cell={cell}
                        disabled={disabled}
                        onClick={() => onChange(row.target_id, cell.topic, NEXT_STATE[cell.state])}
                      />
                    </td>
                  ))}
                  <td className="py-3 px-4 text-[12px] text-[#6C6A64]">
                    {!row.enabled
                      ? '目标已停用'
                      : activeTopics.length === 0
                      ? '全部关闭（仅保留时间线）'
                      : `接收：${activeTopics.join('、')}`}
                  </td>
                </tr>
              );
            })}
          </tbody>
        </table>
      </div>
      <div className="px-4 py-2.5 bg-[#FAF9F5] border-t border-[#EBE6DF] text-[11.5px] text-[#6C6A64] flex flex-wrap gap-4">
        <span>点击单元格循环切换：继承 → 自定义开 → 自定义关</span>
        <span>虚线格表示沿用全局默认，实线格表示当前组合独立覆盖</span>
      </div>
    </div>
  );
}

function CellButton({ cell, onClick, disabled }: { cell: MatrixCell; onClick: () => void; disabled: boolean }) {
  if (cell.state === 'on') {
    return (
      <button
        type="button"
        disabled={disabled}
        onClick={onClick}
        className="w-full min-w-[116px] rounded-[8px] border border-[#7CC8AD] bg-[#E4F5EE] px-2.5 py-2 text-left cursor-pointer hover:brightness-98 disabled:opacity-50"
      >
        <div className="flex items-center gap-1 text-[12px] font-medium text-[#1D7455]">
          <Check className="h-3.5 w-3.5" strokeWidth={2} />
          自定义 · 开
        </div>
        <div className="text-[10.5px] text-[#228B67]/80 mt-0.5">覆盖</div>
      </button>
    );
  }
  if (cell.state === 'off') {
    return (
      <button
        type="button"
        disabled={disabled}
        onClick={onClick}
        className="w-full min-w-[116px] rounded-[8px] border border-[#C5BEB4] bg-[#EFE9DE] px-2.5 py-2 text-left cursor-pointer hover:bg-[#E8E0D2] disabled:opacity-50"
      >
        <div className="flex items-center gap-1 text-[12px] font-medium text-[#252523]">
          <Slash className="h-3.5 w-3.5" strokeWidth={1.8} />
          自定义 · 关
        </div>
        <div className="text-[10.5px] text-[#6C6A64] mt-0.5">覆盖</div>
      </button>
    );
  }
  return (
    <button
      type="button"
      disabled={disabled}
      onClick={onClick}
      className="w-full min-w-[116px] rounded-[8px] border border-dashed border-[#CFC7BC] bg-[#FAF9F5] px-2.5 py-2 text-left cursor-pointer hover:bg-[#F5F0E8] disabled:opacity-50"
    >
      <div className="flex items-center gap-1.5 text-[12px] font-medium text-[#3D3D3A]">
        <span className={`h-1.5 w-1.5 rounded-full ${cell.effective ? 'bg-[#228B67]' : 'bg-[#8E8B82]'}`} />
        继承 → {cell.effective ? '开' : '关'}
      </div>
      <div className="text-[10.5px] text-[#8E8B82] mt-0.5">来自全局</div>
    </button>
  );
}
