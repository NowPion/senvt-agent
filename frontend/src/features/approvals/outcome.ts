import type { ClusterExecutionState } from './api';

export const clusterOutcome = {
  ready: { label: '已确认就绪', tone: 'success' },
  submitted: { label: '已提交，尚未确认就绪', tone: 'warning' },
  unconfirmed: { label: '结果未确认', tone: 'warning' },
  failed: { label: '执行失败', tone: 'danger' },
} as const satisfies Record<ClusterExecutionState, { label: string; tone: 'success' | 'warning' | 'danger' }>;
