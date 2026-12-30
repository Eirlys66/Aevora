import { useEffect, useRef, useState } from 'react';
import { decideToolApproval, getToolApprovalStatus, type ToolApproval } from '../api/toolApprovals';
import type { ChatStreamState } from '../api/chat';
import { getDailyTurnStatus } from '../api/chat';
import './ToolApprovalPanel.css';

export default function ToolApprovalPanel({conversationId, active = false, onResume}: {
  active?: boolean;
  conversationId: string; onResume: (stream: ChatStreamState) => void;
}) {
  const [items, setItems] = useState<ToolApproval[]>([]);
  const [error, setError] = useState('');
  const [pending, setPending] = useState<string | null>(null);
  const [clock, setClock] = useState(Date.now());
  const [expanded, setExpanded] = useState(false);
  const [visible, setVisible] = useState(!document.hidden);
  const offset = useRef(0);
  const scopeRef = useRef<{generation: number; deciding: boolean} | null>(null);
  const refreshRef = useRef<(force?: boolean, receipt?: 'confirmed' | 'unknown') => Promise<void>>(async () => {});
  const itemsRef = useRef(items);
  const activeRef = useRef(active);
  const observing = useRef<string | null>(null);
  const resumeCallback = useRef(onResume);
  itemsRef.current = items;
  resumeCallback.current = onResume;

  useEffect(() => {
    const scope = {generation: 0, deciding: false};
    scopeRef.current = scope;
    let controller: AbortController | null = null;
    let loading = false;
    let timer: number | undefined;
    let idleReads = 0;
    observing.current = null;
    setItems([]); setError(''); setPending(null); setExpanded(false);
    async function refresh(force = false, receipt?: 'confirmed' | 'unknown') {
      if (!conversationId || document.hidden || scopeRef.current !== scope || (loading && !force)) return;
      window.clearTimeout(timer);
      if (force) {
        controller?.abort();
        idleReads = 0;
      }
      const request = new AbortController();
      controller = request;
      const generation = ++scope.generation;
      const valid = () => scopeRef.current === scope && generation === scope.generation && !request.signal.aborted;
      loading = true;
      try {
        const state = await getToolApprovalStatus(conversationId, request.signal);
        if (!valid()) return;
        const watching = activeRef.current || scope.deciding || observing.current || state.pending_count ||
          state.approvals.some(item => item.actionable || item.can_resume || item.resume_status === 'running');
        idleReads = watching ? 0 : Math.min(4, idleReads + 1);
        offset.current = Date.parse(state.server_time) - Date.now();
        if (state.approvals.some(item => item.expires_at && (item.actionable || item.can_resume))) setClock(Date.now() + offset.current);
        setItems(old => !old.length && !state.approvals.length ? old : state.approvals);
        setError('');
        const resumed = state.approvals.find(item => item.id === observing.current && item.resumed_attempt_id);
        if (resumed) {
          const stream = await getDailyTurnStatus(conversationId, resumed.turn_id);
          if (valid() && observing.current === resumed.id
              && stream.attempt_id === resumed.resumed_attempt_id) {
            observing.current = null;
            resumeCallback.current(stream);
          }
        }
      } catch (e) {
        if (valid()) idleReads = 0;
        if (valid()) setError(receipt === 'confirmed' ? '操作已确认，状态更新失败；稍后会重新读取，不要重复确认。'
          : receipt === 'unknown' ? '确认结果尚未核实，状态读取失败；请等待状态恢复，不会自动重复提交。'
          : e instanceof Error ? e.message : '无法读取命令确认状态');
      } finally {
        if (valid()) {
          loading = false;
          // 仅连续空闲时退避。活跃回合、确认及续跑保持快速发现。
          const delay = idleReads < 3 ? 2000 : idleReads === 3 ? 4000 : 8000;
          timer = window.setTimeout(() => void refresh(), delay);
        }
      }
    }
    refreshRef.current = refresh;
    const visibility = () => {
      window.clearTimeout(timer);
      setVisible(!document.hidden);
      if (document.hidden || !conversationId) { ++scope.generation; controller?.abort(); loading = false; return; }
      if (itemsRef.current.some(item => item.expires_at && (item.actionable || item.can_resume))) setClock(Date.now() + offset.current);
      void refresh(true);
    };
    visibility();
    document.addEventListener('visibilitychange', visibility);
    return () => { if (scopeRef.current === scope) scopeRef.current = null; controller?.abort(); window.clearTimeout(timer); document.removeEventListener('visibilitychange', visibility); };
  }, [conversationId]);

  useEffect(() => {
    if (activeRef.current === active) return;
    activeRef.current = active;
    void refreshRef.current(true);
  }, [active]);

  const expired = (item: ToolApproval) => item.expires_at !== null && Date.parse(item.expires_at) <= clock;
  const hasCountdown = items.some(item => (item.actionable || item.can_resume) && item.expires_at && !expired(item));
  useEffect(() => {
    if (!visible || !hasCountdown) return;
    const timer = window.setInterval(() => setClock(Date.now() + offset.current), 1000);
    return () => window.clearInterval(timer);
  }, [visible, hasCountdown]);
  const count = items.filter(i => i.actionable && !expired(i)).length;
  const resumableCount = items.filter(i => i.can_resume && !expired(i)).length;
  useEffect(() => {
    if (count + resumableCount > 0) setExpanded(true);
  }, [count, resumableCount]);

  async function decide(item: ToolApproval, approved: boolean) {
    const scope = scopeRef.current;
    if (!scope || scope.deciding) return;
    scope.deciding = true;
    const valid = () => scopeRef.current === scope;
    if (approved && item.display?.tool_name === 'run_shell') observing.current = item.id;
    setPending(item.id); setError('');
    try {
      const result = await decideToolApproval(item.id, approved);
      if (!valid()) return;
      setItems(old => old.map(i => i.id === item.id ? result : i));
      if (result.stream) { observing.current = null; onResume(result.stream); }
      await refreshRef.current(true, 'confirmed');
    } catch (e) {
      if (!valid()) return;
      setError(`确认结果尚未核实：${e instanceof Error ? e.message : '请刷新状态核对'}；不会自动重复提交。`);
      await refreshRef.current(true, 'unknown');
    } finally { if (valid()) { scope.deciding = false; setPending(null); } }
  }

  if (!conversationId || (!items.length && !error)) return null;
  return <details className="tool-approval-panel" open={expanded || Boolean(error)} onToggle={event => setExpanded(event.currentTarget.open)}>
    <summary>{count ? `有 ${count} 条操作等你确认` : resumableCount ? '有已批准的操作待启动' : '操作确认记录'}</summary>
    {error && <p role="alert">{error}</p>}
    {items.map(item => {
      const isExpired = expired(item) || item.status === 'expired';
      const args = item.display?.arguments;
      const command = typeof args?.command === 'string' ? args.command : args ? JSON.stringify(args, null, 2) : null;
      const status = item.resumed_attempt_id
        ? item.resume_status === 'running' ? '已批准，正在执行／续答' : item.resume_status === 'failed' ? '续答已中断，请查看执行记录；不会自动重复执行' : '已启动续答，结果见本轮对话'
        : isExpired ? '已过期'
        : item.ineligible_reason ? '已失效，仅保留记录'
        : item.status === 'approved'
          ? (item.display?.tool_name === 'run_shell' ? '已批准，尚未启动执行' : '已批准（登记授权），不会自动执行')
        : item.status === 'rejected' ? '已拒绝，本次不执行' : '等待确认，本次尚未执行';
      return <section key={item.id} className="tool-approval-card" aria-label="操作确认">
        <strong>{item.display?.tool_name ?? item.tool_id ?? '工具操作'} · {status}</strong>
        {command !== null ? <pre aria-label="完整操作参数">{command}</pre> : <p>旧记录未保存可核实的操作原文，不提供批准入口。</p>}
        {item.display?.tool_name === 'run_shell' && <small>工作目录：{String(args?.cwd ?? '人格工作区')} · 超时：{String(args?.timeout ?? 300)} 秒</small>}
        {item.ineligible_reason && <small role="note">失效原因：{item.ineligible_reason}</small>}
        <small>发起：{new Date(item.requested_at).toLocaleString()} · 所属回合：{item.turn_id}</small>
        <small>{item.expires_at ? isExpired || (!item.actionable && !item.can_resume) ? `有效期至 ${new Date(item.expires_at).toLocaleString()}` : `剩余 ${Math.max(0, Math.ceil((Date.parse(item.expires_at) - clock) / 1000))} 秒` : '未设置到期时间'}</small>
        {!isExpired && item.can_approve && item.can_reject && <div className="daily-profile-actions">
          <button className="daily-primary" disabled={pending !== null} onClick={() => void decide(item, true)}>同意{item.display?.tool_name === 'run_shell' ? '并执行' : ''}</button>
          <button className="daily-secondary" disabled={pending !== null} onClick={() => void decide(item, false)}>拒绝</button>
        </div>}
        {!isExpired && item.can_approve && item.display?.tool_name !== 'run_shell' &&
          <small>批准仅登记本次授权，不会自动执行该操作。</small>}
        {!isExpired && item.can_resume && <button className="daily-secondary" disabled={pending !== null} onClick={() => void decide(item, true)}>重试启动已批准的命令</button>}
      </section>;
    })}
  </details>;
}
