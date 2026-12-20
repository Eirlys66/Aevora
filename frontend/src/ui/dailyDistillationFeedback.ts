import type { runDailyDistillation } from '../api';

export function distillationFeedback(result: Awaited<ReturnType<typeof runDailyDistillation>>) {
  if (result.status === 'blocked') return {
    label: '整理已暂停',
    notice: `尚有 ${result.remainder_messages ?? 0} 条未整理：${result.stop_reason ?? '单个完整回合无法装入本批'}`,
  };
  if (result.status === 'not_needed') return {label: '暂无需整理', notice: '暂无未整理消息'};
  if (result.status === 'succeeded') return {
    label: '记忆已整理',
    notice: (result.remainder_messages
      ? `本次整理 ${result.message_count ?? 0} 条，尚余 ${result.remainder_messages} 条未整理（原文仍完整保留）`
      : `本次整理 ${result.message_count ?? 0} 条，已全部整理`)
      + (result.partial && result.stop_reason ? `；本轮暂停：${result.stop_reason}` : ''),
  };
  return {label: '整理结果已返回', notice: '整理结果已返回，请查看当前整理状态'};
}
