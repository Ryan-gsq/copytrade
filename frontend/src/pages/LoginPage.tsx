import { useState, type FormEvent } from 'react';
import { Navigate, useLocation, useNavigate } from 'react-router-dom';
import { ArrowRight, Lock, ShieldCheck } from 'lucide-react';
import { useAuth } from '../hooks/useAuth';

export function LoginPage() {
  const { user, loading, login } = useAuth();
  const navigate = useNavigate();
  const location = useLocation();
  const [username, setUsername] = useState('admin');
  const [password, setPassword] = useState('');
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState<string | null>(null);

  if (!loading && user) {
    const dest = (location.state as { from?: string } | null)?.from || '/';
    return <Navigate to={dest} replace />;
  }

  const handleSubmit = async (e: FormEvent) => {
    e.preventDefault();
    setError(null);
    setSubmitting(true);
    try {
      await login(username.trim(), password);
      const dest = (location.state as { from?: string } | null)?.from || '/';
      navigate(dest, { replace: true });
    } catch (err) {
      setError(err instanceof Error ? err.message : '登录失败，请检查账号或密码');
    } finally {
      setSubmitting(false);
    }
  };

  return (
    <div className="min-h-screen grid lg:grid-cols-12 bg-[#FAF9F5] pt-safe lg:pt-0">
      {/* Left Warm Obsidian Editorial Column */}
      <div className="hidden lg:flex lg:col-span-5 bg-[#181715] text-[#FAF9F5] p-12 flex-col justify-between border-r border-[#2A2724]">
        <div className="flex items-center gap-3">
          <img src="/pwa-192.png" alt="Copytrade" className="h-9 w-9 rounded-[9px] border border-[#35322D]" />
          <div>
            <div className="font-serif text-[21px] font-medium tracking-tight">Copytrade 监控台</div>
            <div className="text-[11px] uppercase tracking-widest text-[#A09D96]">Warm Editorial Edition</div>
          </div>
        </div>

        <div className="space-y-6 max-w-md">
          <h1 className="font-serif text-[38px] leading-[1.18] font-normal text-[#FAF9F5] tracking-tight">
            以取证视角，静观每一笔带单变动与资金流向。
          </h1>
          <p className="text-[14px] leading-relaxed text-[#A09D96]">
            聚合币安合约带单实时持仓、全量出入金台账、MFE / MAE 极值轨迹与跟单者分层画像。
            仓位、资金、风险三类提醒通过 PWA 与 Telegram 私聊精准送达，同一事件严格去重。
          </p>
          <div className="grid grid-cols-3 gap-3 pt-2">
            {[
              { k: '3', v: '精简订阅开关' },
              { k: '15s', v: '加减仓合并窗' },
              { k: '30d', v: '会话持久周期' },
            ].map((item) => (
              <div key={item.v} className="rounded-[10px] bg-[#252320] border border-[#302D29] p-3">
                <div className="num text-[22px] text-[#CC785C] font-medium">{item.k}</div>
                <div className="text-[11px] text-[#A09D96] mt-0.5">{item.v}</div>
              </div>
            ))}
          </div>
        </div>

        <div className="text-[11.5px] text-[#6C6A64] flex items-center gap-2">
          <ShieldCheck className="h-4 w-4 text-[#CC785C]" strokeWidth={1.5} />
          <span>单机自托管 · 代理凭据加密存储 · HttpOnly 30 天安全会话</span>
        </div>
      </div>

      {/* Right Warm Cream Login Form */}
      <div className="lg:col-span-7 flex items-center justify-center p-6 sm:p-10">
        <div className="w-full max-w-[400px]">
          <div className="lg:hidden flex items-center gap-2.5 mb-8">
            <img src="/pwa-192.png" alt="Copytrade" className="h-8 w-8 rounded-[8px]" />
            <span className="font-serif text-[22px] font-medium text-[#141413]">Copytrade 监控台</span>
          </div>

          <div className="surface-card p-7 sm:p-8">
            <div className="inline-flex items-center gap-1.5 rounded-full bg-[#F5F0E8] border border-[#E6DFD8] px-2.5 py-0.5 text-[11px] font-medium text-[#6C6A64]">
              <Lock className="h-3 w-3 text-[#CC785C]" strokeWidth={1.5} />
              管理员认证
            </div>
            <h2 className="font-serif text-[28px] font-medium text-[#141413] mt-3 leading-tight">
              登录监控台
            </h2>
            <p className="text-[13px] text-[#6C6A64] mt-1">
              验证通过后将签发 HttpOnly 令牌，当前设备保持登录 <span className="num text-[#141413]">30</span> 天。
            </p>

            <form onSubmit={handleSubmit} className="mt-6 space-y-4">
              <div>
                <label className="block text-[12px] font-medium text-[#252523] mb-1.5" htmlFor="login-user">
                  管理员账号
                </label>
                <input
                  id="login-user"
                  type="text"
                  autoComplete="username"
                  required
                  value={username}
                  onChange={(e) => setUsername(e.target.value)}
                  className="input-warm w-full h-[40px]"
                  placeholder="admin"
                />
              </div>

              <div>
                <label className="block text-[12px] font-medium text-[#252523] mb-1.5" htmlFor="login-pass">
                  密码
                </label>
                <input
                  id="login-pass"
                  type="password"
                  autoComplete="current-password"
                  required
                  value={password}
                  onChange={(e) => setPassword(e.target.value)}
                  className="input-warm w-full h-[40px]"
                  placeholder="请输入管理员密码"
                />
              </div>

              {error ? (
                <div className="rounded-[8px] bg-[#FAEAEA] border border-[#EFC6C6] px-3 py-2 text-[12.5px] text-[#C64545]">
                  {error}
                </div>
              ) : null}

              <button
                type="submit"
                disabled={submitting}
                className="btn-primary w-full h-[42px] text-[14px] mt-1"
              >
                {submitting ? '正在验证...' : '进入监控台'}
                {!submitting ? <ArrowRight className="h-4 w-4" strokeWidth={1.6} /> : null}
              </button>
            </form>

            <div className="mt-5 pt-4 border-t border-[#EBE6DF] text-[11.5px] text-[#8E8B82] leading-relaxed">
              账号密码由部署环境 <span className="num text-[#6C6A64]">.env</span> 中{' '}
              <span className="num text-[#6C6A64]">ADMIN_USERNAME</span> /{' '}
              <span className="num text-[#6C6A64]">ADMIN_PASSWORD</span> 配置；登录后可在设置页修改密码。
            </div>
          </div>
        </div>
      </div>
    </div>
  );
}
