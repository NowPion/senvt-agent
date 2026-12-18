import type { ToolFailureKind, ToolRunItem } from './types';

const failureLabels: Record<ToolFailureKind, string> = {
  policy_blocked: '策略拦截', invalid_arguments: '参数无效', duplicate: '重复跳过', target_unavailable: '目标不可用，已跳过',
  connection_lost: '连接断开', connect_failed: '连接失败', authentication: '认证失败',
  host_key: '主机指纹校验失败', timeout: '执行超时', remote_error: '远程检查失败', failed: '执行失败',
};

export function outcome(run: ToolRunItem) {
  if (run.succeeded) return 'success';
  if (run.failure_kind === 'policy_blocked' || run.failure_kind === 'invalid_arguments') return 'blocked';
  if (run.failure_kind === 'duplicate' || run.failure_kind === 'target_unavailable') return 'skipped';
  return 'failed';
}

export function runState(run: ToolRunItem) {
  if (run.succeeded) return run.retried ? '重连后成功' : '成功';
  const label = run.failure_kind ? failureLabels[run.failure_kind] : '失败';
  return run.retried ? `重试后失败（${label}）` : label;
}

export function toolCounts(runs: ToolRunItem[]) {
  const counts = { success: 0, failed: 0, blocked: 0, skipped: 0 };
  for (const run of runs) counts[outcome(run)]++;
  return { calls: counts.success + counts.failed, failures: counts.failed, blocked: counts.blocked, skipped: counts.skipped };
}
