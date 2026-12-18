import type { TicketStatus } from '../approvals/types';
import type { IncidentState } from './types';

export const stateNames: Record<IncidentState, string> = {
  Deduplicating: '告警聚合中', Triaging: '分诊中', Investigating: '排查中', Planning: '制定预案中',
  AwaitingApproval: '待人工审批', Executing: '执行中', Verifying: '恢复复检中', Resolved: '已完成', Escalated: '需人工处理',
};

export const ticketNames: Record<TicketStatus, string> = {
  PENDING: '待人工审批', APPROVED: '已批准', REJECTED: '已驳回', ESCALATED: '已转人工', EXPIRED: '已过期',
};

export const roleNames: Record<string, string> = {
  'Triage & Orchestrator': '分诊编排专家', 'Prometheus Specialist': 'Prometheus 指标专家',
  'Kubernetes Specialist': 'K8s 诊断专家', 'Host & Docker Specialist': '主机与 Docker 专家',
  'Remediation & Verifier': '根因汇总与修复专家', 'Controlled Executor': '受控执行网关',
};

const toolNames: Record<string, string> = {
  signal_detected: '记录异常信号', signal_superseded: '原探针已变更',
  manual_resolution: '人工确认恢复', approval_expired: '审批超时', approval_resume_error: '审批续跑异常',
  triage_decision: '分诊调度', get_recent_deployments_and_diff: '比对近期发布变更',
  generate_remediation_plan: '汇总根因与修复预案', verify_recovery: '恢复复检',
  execute_approved_action: '执行已审批变更', circuit_breaker: '达到诊断轮次上限', diagnosis_error_guard: '诊断异常中断',
  docker_ps_inspect: 'Docker 容器列表', docker_logs_stats: 'Docker 容器日志', docker_inspect_container: 'Docker 容器详情',
  docker_stats_snapshot: 'Docker 资源占用', host_http_probe: '本机 HTTP 健康探测', host_read_config_file: '读取服务配置文件',
  host_overview_stats: '宿主机负载与内存', host_disk_inode: '磁盘与 Inode 巡检', host_top_processes: '高占用进程排查',
  host_dmesg_journal_logs: '内核日志与 OOM', host_network_ports: '网络监听端口检查', ssh_readonly_exec: '执行只读命令',
  propose_remediation_action: '提出变更申请', prom_get_active_alerts: 'Prometheus 活跃告警', prom_query_instant: 'Prometheus 即时指标',
  k8s_get_resource: 'K8s 资源状态', k8s_get_pod_logs: 'K8s Pod 日志', SpecialistEvidence: '只读巡检汇总', readonly_inspect: '只读巡检',
  k8s_overview: 'K8s 命名空间总览', k8s_describe_pod: 'K8s Pod 详情与事件', k8s_read_pod_logs: 'K8s Pod 日志',
  k8s_list_configmaps: 'K8s ConfigMap 列表', k8s_read_configmap: '读取 K8s ConfigMap',
  k8s_read_pod_config: '读取容器内配置文件', k8s_deployment_history: 'K8s 历史版本列表',
  k8s_propose_deployment_change: '发起 K8s 变更审批', prometheus_restarts: 'Prometheus 容器重启增量',
  app_rollback_release: '应用版本回滚', docker_restart_container: '重启 Docker 容器', host_systemctl_restart: '重启系统服务',
  host_clean_log_dir: '清理过期日志目录', host_custom_command: '执行受控运维命令', k8s_rollout_restart: '重启 K8s 工作负载',
  k8s_scale_deployment: '调整 K8s 副本数', k8s_rollback_replicaset: '回滚 K8s 历史版本',
};

export function toolLabel(name: string) {
  return name.split(',').map((part) => part.trim().replace(/^\w+/, (key) => toolNames[key] ?? key)).join('、');
}

export function formatDuration(ms: number) {
  if (!ms) return '—';
  return ms < 1000 ? `${ms} ms` : `${(ms / 1000).toFixed(1)} s`;
}

const dateFormat = new Intl.DateTimeFormat('zh-CN', { dateStyle: 'short', timeStyle: 'medium', hour12: false });
export function localTime(iso: string) {
  const time = Date.parse(iso);
  return Number.isNaN(time) ? iso : dateFormat.format(time);
}
