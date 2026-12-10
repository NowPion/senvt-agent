<script setup lang="ts">
import { computed, nextTick, onMounted, onUnmounted, ref, watch } from 'vue';
import { ElMessage } from 'element-plus';
import { api } from '../api/client';
import { useIncidentStore } from '../stores/incidentStore';
import type {
  ApplicationRead,
  CopilotMessageRead,
  CopilotSessionDetailRead,
  CopilotSessionRead,
  HostRead,
  K8sClusterRead,
  TraceRead,
} from '../types/domain';

const store = useIncidentStore();
const apps = ref<ApplicationRead[]>([]);
const hosts = ref<HostRead[]>([]);
const clusters = ref<K8sClusterRead[]>([]);

// Top-level workbench mode: Fast Interactive Copilot vs Multi-Agent Alert/Incident Workbench
const workbenchMode = ref<'copilot' | 'incidents'>(store.activeIncident ? 'incidents' : 'copilot');

// ==================== Copilot (Fast Multi-Turn Ops Assistant) ====================
const copilotSessions = ref<CopilotSessionRead[]>([]);
const activeSession = ref<CopilotSessionDetailRead | null>(null);
const copilotHostId = ref<string | null>(null);
const copilotAppId = ref<string | null>(null);
const copilotInput = ref('');
const copilotSending = ref(false);
const copilotTicketBusy = ref('');
const expandedToolRuns = ref<Record<string, boolean>>({});
const chatScrollRef = ref<HTMLElement | null>(null);

const copilotQuickPrompts = [
  '全面巡检这台服务器的 Docker 容器、负载、内存和磁盘状态',
  '探测本机 80 端口 HTTP 是否正常响应，并检查反代容器日志',
  '查看当前宿主机监听端口与高占用进程',
  '分析现有容器运行情况，告诉我有没有潜在风险或建议优化项',
];

async function loadCopilotSessions() {
  try {
    copilotSessions.value = await api.listCopilotSessions();
  } catch {
    // Non-fatal in isolated tests
  }
}

async function selectCopilotSession(sessionId: string) {
  try {
    activeSession.value = await api.getCopilotSession(sessionId);
    copilotHostId.value = activeSession.value.host_id ?? copilotHostId.value;
    copilotAppId.value = activeSession.value.app_id ?? null;
    await scrollChatBottom();
  } catch (err) {
    ElMessage.error(err instanceof Error ? err.message : '加载对话失败');
  }
}

async function startNewCopilotSession(initialHostId?: string | null) {
  const targetHost = initialHostId ?? copilotHostId.value ?? pickDefaultHostId();
  try {
    const created = await api.createCopilotSession({
      title: '新运维对话',
      host_id: targetHost,
      app_id: copilotAppId.value,
    });
    copilotSessions.value.unshift(created);
    activeSession.value = { ...created, messages: [] };
    copilotHostId.value = created.host_id;
  } catch (err) {
    ElMessage.error(err instanceof Error ? err.message : '创建对话失败');
  }
}

async function removeCopilotSession(sessionId: string) {
  try {
    await api.deleteCopilotSession(sessionId);
    copilotSessions.value = copilotSessions.value.filter((s) => s.id !== sessionId);
    if (activeSession.value?.id === sessionId) {
      activeSession.value = null;
      if (copilotSessions.value.length > 0) {
        await selectCopilotSession(copilotSessions.value[0].id);
      }
    }
  } catch (err) {
    ElMessage.error(err instanceof Error ? err.message : '删除对话失败');
  }
}

async function scrollChatBottom() {
  await nextTick();
  if (chatScrollRef.value) {
    chatScrollRef.value.scrollTop = chatScrollRef.value.scrollHeight;
  }
}

async function handleSendCopilot(presetPrompt?: string) {
  const text = (presetPrompt ?? copilotInput.value).trim();
  if (!text || copilotSending.value) return;

  if (!activeSession.value) {
    await startNewCopilotSession(copilotHostId.value);
  }
  if (!activeSession.value) return;

  if (!presetPrompt) copilotInput.value = '';
  copilotSending.value = true;

  // Optimistic user bubble
  const tempUserMsg: CopilotMessageRead = {
    id: `temp-${Date.now()}`,
    session_id: activeSession.value.id,
    role: 'user',
    content: text,
    tool_runs: [],
    proposed_ticket: null,
    duration_ms: 0,
    created_at: new Date().toISOString(),
  };
  activeSession.value.messages.push(tempUserMsg);
  await scrollChatBottom();

  try {
    await api.sendCopilotMessage(activeSession.value.id, {
      content: text,
      host_id: copilotHostId.value,
      app_id: copilotAppId.value,
    });
    activeSession.value = await api.getCopilotSession(activeSession.value.id);
    await loadCopilotSessions();
    await scrollChatBottom();
  } catch (err) {
    ElMessage.error(err instanceof Error ? err.message : '发送消息失败');
  } finally {
    copilotSending.value = false;
  }
}

async function handleCopilotApprove(ticketId: string) {
  if (!activeSession.value) return;
  copilotTicketBusy.value = ticketId;
  try {
    await api.approveCopilotTicket(activeSession.value.id, ticketId, 'operator');
    ElMessage.success('已批准并执行完成，已记入审计日志');
    activeSession.value = await api.getCopilotSession(activeSession.value.id);
    await scrollChatBottom();
  } catch (err) {
    ElMessage.error(err instanceof Error ? err.message : '审批执行失败');
  } finally {
    copilotTicketBusy.value = '';
  }
}

async function handleCopilotReject(ticketId: string) {
  if (!activeSession.value) return;
  copilotTicketBusy.value = ticketId;
  try {
    await api.rejectCopilotTicket(activeSession.value.id, ticketId, 'operator', '操作员已取消执行');
    ElMessage.info('已取消该变更建议');
    activeSession.value = await api.getCopilotSession(activeSession.value.id);
  } catch (err) {
    ElMessage.error(err instanceof Error ? err.message : '取消失败');
  } finally {
    copilotTicketBusy.value = '';
  }
}

function toggleToolRuns(msgId: string) {
  expandedToolRuns.value[msgId] = !expandedToolRuns.value[msgId];
}

function pickDefaultHostId(): string | null {
  if (!hosts.value.length) return null;
  return (hosts.value.find((h) => h.host_key_fingerprint) ?? hosts.value[0]).id;
}

// ==================== Multi-Agent Incident Workbench ====================
const queryInput = ref('');
const selectedAppId = ref<string | null>(null);
const selectedHostId = ref<string | null>(null);
const selectedClusterId = ref<string | null>(null);
const submittingQuery = ref(false);

const rejectDialogVisible = ref(false);
const rejectGuidance = ref('');
const actionBusy = ref(false);

const traceViewMode = ref<'inspector' | 'all'>('inspector');
const selectedTraceId = ref<string | null>(null);

const nowMs = ref(Date.now());
let countdownTimer: ReturnType<typeof setInterval> | null = null;

const active = computed(() => store.activeIncident);
const orderedTraces = computed(() => active.value?.traces ?? []);

const traceIndexMap = computed(() => {
  const map = new Map<string, number>();
  orderedTraces.value.forEach((t, idx) => map.set(t.id, idx + 1));
  return map;
});

const groupedTraces = computed(() => {
  const groups = new Map<string, TraceRead[]>();
  for (const t of orderedTraces.value) {
    const bucket = groups.get(t.agent_role);
    if (bucket) {
      bucket.push(t);
    } else {
      groups.set(t.agent_role, [t]);
    }
  }
  return Array.from(groups.entries()).map(([role, items]) => ({ role, items }));
});

const selectedTrace = computed<TraceRead | null>(() => {
  const list = orderedTraces.value;
  if (!list.length) return null;
  const found = list.find((t) => t.id === selectedTraceId.value);
  return found ?? list[0];
});

const selectedTraceStepNumber = computed(() => {
  if (!selectedTrace.value) return 0;
  return traceIndexMap.value.get(selectedTrace.value.id) ?? 1;
});

watch(
  () => [active.value?.id, orderedTraces.value.length] as const,
  ([incId, len], prev) => {
    const prevIncId = prev?.[0];
    if (!len) {
      selectedTraceId.value = null;
      return;
    }
    if (incId !== prevIncId || !orderedTraces.value.some((t) => t.id === selectedTraceId.value)) {
      selectedTraceId.value = orderedTraces.value[0].id;
    }
  },
  { immediate: true },
);

function selectRelativeTrace(delta: number) {
  const list = orderedTraces.value;
  if (!list.length || !selectedTrace.value) return;
  const idx = list.findIndex((t) => t.id === selectedTrace.value?.id);
  const nextIdx = Math.min(list.length - 1, Math.max(0, idx + delta));
  selectedTraceId.value = list[nextIdx].id;
}

function splitOutputLines(preview: string): string[] {
  return preview
    .split('\n')
    .map((line) => line.trim())
    .filter(Boolean);
}

const ticketCountdown = computed(() => {
  const exp = active.value?.pending_ticket?.expires_at;
  if (!exp) return '';
  const diffSec = Math.floor((new Date(exp).getTime() - nowMs.value) / 1000);
  if (diffSec <= 0) return '已过期';
  const mins = Math.floor(diffSec / 60);
  const secs = diffSec % 60;
  return `剩余 ${mins}分 ${String(secs).padStart(2, '0')}秒`;
});

function formatLocalTime(iso: string) {
  const d = new Date(iso);
  return Number.isNaN(d.getTime()) ? iso : d.toLocaleString('zh-CN', { hour12: false });
}

function formatDuration(ms: number) {
  if (!ms || ms <= 0) return '—';
  if (ms < 1000) return `${ms}ms`;
  return `${(ms / 1000).toFixed(1)}s`;
}

function stateLabel(state: string) {
  const map: Record<string, string> = {
    Triaging: '分诊研判中',
    Investigating: '专家排查中',
    Planning: '规划预案中',
    AwaitingApproval: '待人工审批',
    Executing: '受控执行中',
    Verifying: '恢复复检中',
    Resolved: '已完成',
    Escalated: '已转人工',
  };
  return map[state] ?? state;
}

function roleLabel(role: string) {
  const map: Record<string, string> = {
    'Triage & Orchestrator': '分诊编排专家',
    'Prometheus Specialist': 'Prometheus 指标专家',
    'Kubernetes Specialist': 'K8s 诊断专家',
    'Host & Docker Specialist': '主机与 Docker 专家',
    'Remediation & Verifier': '根因汇总与修复专家',
    'Controlled Executor': '受控执行网关',
  };
  return map[role] ?? role;
}

function toolLabel(toolName: string) {
  const dict: Record<string, string> = {
    triage_decision: '分诊调度决策',
    get_recent_deployments_and_diff: '检索近期发布变更 Diff',
    generate_remediation_plan: '汇总根因与修复预案',
    verify_recovery: '恢复后健康复检',
    execute_approved_action: '执行已审批变更',
    circuit_breaker: '最大轮次熔断',
    diagnosis_error_guard: '异常保护拦截',
    docker_ps_inspect: 'Docker 容器列表',
    docker_logs_stats: 'Docker 容器日志',
    docker_inspect_container: 'Docker 容器详情',
    docker_stats_snapshot: 'Docker 资源占用',
    host_http_probe: '本机 HTTP 健康探测',
    host_read_config_file: '读取服务配置文件',
    host_overview_stats: '宿主机负载与内存',
    host_disk_inode: '磁盘与 Inode 巡检',
    host_top_processes: '高占用进程排查',
    host_dmesg_journal_logs: '内核日志与 OOM',
    host_network_ports: '网络监听端口检查',
    ssh_readonly_exec: '只读命令执行',
    propose_remediation_action: '生成高危审批卡片',
    prom_get_active_alerts: 'Prometheus 活跃告警',
    prom_query_instant: 'Prometheus 即时指标',
    k8s_get_resource: 'K8s 资源状态查询',
    k8s_get_pod_logs: 'K8s Pod 日志检查',
    host_custom_command: '受控自定义命令',
    docker_restart_container: '重启 Docker 容器',
    SpecialistEvidence: '只读巡检汇总',
    readonly_inspect: '只读巡检',
  };
  const tokens = toolName
    .split(',')
    .map((s) => s.trim())
    .filter(Boolean);
  if (!tokens.length) return toolName;
  const translated = tokens.map((tok) => {
    const base = tok.split('(')[0].trim();
    const suffix = tok.includes('(') ? ` (${tok.slice(tok.indexOf('(') + 1)}` : '';
    return dict[base] ? `${dict[base]}${suffix}` : tok;
  });
  return translated.join('、');
}

function actionTypeLabel(actionType: string) {
  const map: Record<string, string> = {
    app_rollback_release: '应用版本回滚',
    docker_restart_container: '重启 Docker 容器',
    host_systemctl_restart: '重启系统服务',
    host_clean_log_dir: '清理过期日志目录',
    host_custom_command: '受控运维命令执行',
    k8s_rollout_restart: '重启 K8s 工作负载',
    k8s_scale_deployment: '调整 K8s 副本数',
  };
  return map[actionType] ?? actionType;
}

function statePillClass(state: string) {
  if (state === 'Resolved') return 'bg-[#34c759]/14 text-[#1f8b3c]';
  if (state === 'AwaitingApproval') return 'bg-[#ff9500]/16 text-[#b26200]';
  if (state === 'Escalated') return 'bg-[#ff3b30]/14 text-[#c81e15]';
  return 'bg-[#007aff]/12 text-[#0062cc]';
}

function stateDotColor(state: string) {
  if (state === 'Resolved') return 'bg-[#34c759]';
  if (state === 'AwaitingApproval') return 'bg-[#ff9500]';
  if (state === 'Escalated') return 'bg-[#ff3b30]';
  return 'bg-[#007aff]';
}

function roleBadgeClass(role: string) {
  if (role.includes('Triage') || role.includes('分诊')) return 'bg-[#007aff]/12 text-[#0062cc]';
  if (role.includes('Prometheus')) return 'bg-[#ff9500]/14 text-[#b26200]';
  if (role.includes('Kubernetes') || role.includes('K8s')) return 'bg-[#5856d6]/12 text-[#4341b5]';
  if (role.includes('Host') || role.includes('主机')) return 'bg-[#34c759]/14 text-[#1f8b3c]';
  return 'bg-[#af52de]/12 text-[#8938b5]';
}

async function handleManualInvestigate() {
  if (!queryInput.value.trim()) return;
  submittingQuery.value = true;
  try {
    await store.triggerManualInvestigation({
      query: queryInput.value.trim(),
      app_id: selectedAppId.value,
      host_id: selectedHostId.value,
      cluster_id: selectedClusterId.value,
    });
    queryInput.value = '';
  } catch (err) {
    ElMessage.error(err instanceof Error ? err.message : '发起排障失败');
  } finally {
    submittingQuery.value = false;
  }
}

async function handleApprove(ticketId: string) {
  actionBusy.value = true;
  try {
    await store.approveTicket(ticketId);
    ElMessage.success('已批准并触发受控执行与恢复复检');
  } catch (err) {
    ElMessage.error(err instanceof Error ? err.message : '审批执行失败');
  } finally {
    actionBusy.value = false;
  }
}

async function handleRejectSubmit() {
  if (!active.value?.pending_ticket || !rejectGuidance.value.trim()) return;
  actionBusy.value = true;
  try {
    await store.rejectTicket(active.value.pending_ticket.id, rejectGuidance.value.trim());
    rejectDialogVisible.value = false;
    rejectGuidance.value = '';
    ElMessage.info('已驳回并通知修复规划 Agent 按意见重新生成预案');
  } catch (err) {
    ElMessage.error(err instanceof Error ? err.message : '驳回操作失败');
  } finally {
    actionBusy.value = false;
  }
}

async function handleEscalate(ticketId: string) {
  actionBusy.value = true;
  try {
    await store.escalateTicket(ticketId);
    ElMessage.warning('已转人工接管处理');
  } catch (err) {
    ElMessage.error(err instanceof Error ? err.message : '操作失败');
  } finally {
    actionBusy.value = false;
  }
}

onMounted(async () => {
  countdownTimer = setInterval(() => {
    nowMs.value = Date.now();
  }, 1000);

  await store.loadIncidents();
  try {
    const [a, h, c] = await Promise.all([api.listApps(), api.listHosts(), api.listK8sClusters()]);
    apps.value = a;
    hosts.value = h;
    clusters.value = c;
    const defaultHost = pickDefaultHostId();
    if (!copilotHostId.value) copilotHostId.value = defaultHost;
    if (!selectedHostId.value) selectedHostId.value = defaultHost;
  } catch {
    // Non-fatal in isolated test environments without backend
  }

  await loadCopilotSessions();

  // Handle deep-link from HostDashboardView (?hostId=...&prompt=...)
  if (typeof window !== 'undefined' && window.location.search) {
    const params = new URLSearchParams(window.location.search);
    const qHost = params.get('hostId');
    const qPrompt = params.get('prompt');
    if (qHost) copilotHostId.value = qHost;
    if (qPrompt) {
      workbenchMode.value = 'copilot';
      await startNewCopilotSession(qHost ?? copilotHostId.value);
      await handleSendCopilot(qPrompt);
      return;
    }
  }

  if (copilotSessions.value.length > 0 && !activeSession.value) {
    await selectCopilotSession(copilotSessions.value[0].id);
  }
});

onUnmounted(() => {
  if (countdownTimer) {
    clearInterval(countdownTimer);
    countdownTimer = null;
  }
  store.stopStream();
});
</script>

<template>
  <div class="space-y-5">
    <!-- Top Header with Mode Switch -->
    <header class="flex flex-wrap items-center justify-between gap-4">
      <div>
        <h1 class="text-[26px] font-bold tracking-[-0.025em] text-[#1c1c1e] leading-tight">
          AI 运维工作台
        </h1>
        <p class="text-[13px] text-[#6e6e73] mt-0.5">
          日常巡检与操作用「AI 运维对话」秒级响应，支持连续追问与审批执行；告警自动聚合走「多 Agent 深度事件」
        </p>
      </div>
      <div class="ios-segmented">
        <button
          type="button"
          data-testid="tab-copilot-mode"
          class="ios-segmented-btn"
          :class="{ 'is-active': workbenchMode === 'copilot' }"
          @click="workbenchMode = 'copilot'"
        >
          AI 运维助手（极速对话）
        </button>
        <button
          type="button"
          data-testid="tab-incidents-mode"
          class="ios-segmented-btn"
          :class="{ 'is-active': workbenchMode === 'incidents' }"
          @click="workbenchMode = 'incidents'"
        >
          告警与多 Agent 事件 ({{ store.incidents.length }})
        </button>
      </div>
    </header>

    <!-- ==================== MODE 1: FAST MULTI-TURN AI COPILOT ==================== -->
    <div v-if="workbenchMode === 'copilot'" class="grid grid-cols-1 lg:grid-cols-12 gap-5 items-start">
      <!-- Left: Copilot Sessions -->
      <div class="lg:col-span-3 ios-card overflow-hidden">
        <div class="px-4 py-3 border-b border-black/[0.06] flex items-center justify-between">
          <span class="text-[14px] font-semibold text-[#1c1c1e]">历史对话</span>
          <el-button data-testid="btn-new-copilot" size="small" type="primary" plain @click="startNewCopilotSession()">
            + 新对话
          </el-button>
        </div>

        <div v-if="copilotSessions.length === 0" class="px-4 py-8 text-center text-[12px] text-[#6e6e73]">
          在右侧直接发消息即可开启新对话
        </div>

        <div v-else class="divide-y divide-black/[0.06]">
          <div
            v-for="sess in copilotSessions"
            :key="sess.id"
            class="px-3.5 py-2.5 flex items-center justify-between gap-2 cursor-pointer transition-colors"
            :class="activeSession?.id === sess.id ? 'bg-[#007aff]/[0.08]' : 'hover:bg-black/[0.02]'"
            @click="selectCopilotSession(sess.id)"
          >
            <div class="min-w-0 flex-1">
              <div class="text-[13px] font-medium text-[#1c1c1e] truncate">{{ sess.title }}</div>
              <div class="text-[11px] text-[#aeaeb2]">{{ formatLocalTime(sess.updated_at) }}</div>
            </div>
            <el-button
              size="small"
              text
              type="danger"
              @click.stop="removeCopilotSession(sess.id)"
            >
              删
            </el-button>
          </div>
        </div>
      </div>

      <!-- Right: Chat Pane -->
      <div class="lg:col-span-9 ios-card flex flex-col overflow-hidden" style="min-height: 620px">
        <!-- Context Binding Bar -->
        <div class="px-5 py-3 border-b border-black/[0.06] bg-[#f9f9fb] flex flex-wrap items-center justify-between gap-3">
          <div class="flex flex-wrap items-center gap-2.5">
            <span class="text-[12px] font-semibold text-[#6e6e73]">目标服务器</span>
            <el-select v-model="copilotHostId" clearable placeholder="选择目标主机" size="small" style="width: 210px">
              <el-option v-for="h in hosts" :key="h.id" :label="`${h.name} (${h.ip})`" :value="h.id" />
            </el-select>
            <el-select v-model="copilotAppId" clearable placeholder="关联应用（可选）" size="small" style="width: 170px">
              <el-option v-for="app in apps" :key="app.id" :label="app.name" :value="app.id" />
            </el-select>
          </div>
          <span class="text-[11px] text-[#6e6e73]">单专家直连工具 · 支持连续追问与审批执行自定义命令</span>
        </div>

        <!-- Messages Stream -->
        <div ref="chatScrollRef" class="flex-1 p-5 space-y-4 overflow-y-auto" style="max-height: 540px">
          <!-- Empty Welcome + Quick Prompts -->
          <div v-if="!activeSession || activeSession.messages.length === 0" class="py-8 space-y-5 text-center">
            <div class="space-y-1">
              <div class="text-[17px] font-semibold text-[#1c1c1e]">直接告诉我你想查什么或做什么</div>
              <div class="text-[13px] text-[#6e6e73]">
                我会直接调只读工具采集真实输出给你看；如需重启容器、重载配置或执行命令，会在对话里弹出审批卡片一键确认
              </div>
            </div>
            <div class="grid grid-cols-1 md:grid-cols-2 gap-2.5 max-w-2xl mx-auto text-left">
              <button
                v-for="prompt in copilotQuickPrompts"
                :key="prompt"
                type="button"
                class="ios-grouped-item px-4 py-3 text-[13px] text-[#1c1c1e] hover:border-[#007aff]/50 hover:bg-[#007aff]/[0.04] transition-colors"
                @click="handleSendCopilot(prompt)"
              >
                {{ prompt }}
              </button>
            </div>
          </div>

          <!-- Chat Bubbles -->
          <div
            v-for="msg in activeSession?.messages ?? []"
            :key="msg.id"
            data-testid="copilot-message"
            class="flex flex-col gap-2"
            :class="msg.role === 'user' ? 'items-end' : 'items-start'"
          >
            <!-- User bubble -->
            <div
              v-if="msg.role === 'user'"
              class="max-w-[82%] rounded-[18px] rounded-tr-[6px] bg-[#007aff] text-white px-4 py-2.5 text-[14px] leading-relaxed whitespace-pre-wrap break-words shadow-xs"
            >
              {{ msg.content }}
            </div>

            <!-- Assistant bubble + raw tool outputs + inline approval card -->
            <div v-else class="w-full max-w-[95%] space-y-2.5">
              <!-- Tool Runs Expandable Pill -->
              <div v-if="msg.tool_runs.length" class="space-y-2">
                <button
                  type="button"
                  data-testid="btn-toggle-tool-runs"
                  class="inline-flex items-center gap-2 px-3 py-1 rounded-full text-[12px] font-medium bg-black/[0.05] text-[#3a3a3c] hover:bg-black/[0.08] transition-colors"
                  @click="toggleToolRuns(msg.id)"
                >
                  <span class="h-2 w-2 rounded-full bg-[#34c759]" />
                  <span>
                    已直连执行 {{ msg.tool_runs.length }} 个工具 ({{ msg.tool_runs.map((r) => toolLabel(r.tool_name)).join('、') }})
                    · 耗时 {{ formatDuration(msg.duration_ms) }}
                  </span>
                  <span class="text-[#007aff]">{{ expandedToolRuns[msg.id] ? '收起原文' : '查看原始输出' }}</span>
                </button>

                <div v-if="expandedToolRuns[msg.id]" class="space-y-2">
                  <div
                    v-for="(run, rIdx) in msg.tool_runs"
                    :key="rIdx"
                    class="ios-code-panel p-3.5 space-y-1.5"
                  >
                    <div class="flex items-center justify-between text-[11px]">
                      <span class="text-[#30d158] font-semibold">
                        {{ toolLabel(run.tool_name) }} ({{ run.tool_name }})
                      </span>
                      <span class="text-[#98989d]">{{ formatDuration(run.duration_ms) }}</span>
                    </div>
                    <pre class="text-[11px] leading-relaxed whitespace-pre-wrap break-words text-[#f2f2f7] m-0">{{ run.output || '(无输出)' }}</pre>
                  </div>
                </div>
              </div>

              <!-- Assistant Main Reply -->
              <div class="rounded-[18px] rounded-tl-[6px] bg-[#f5f5f7] border border-black/[0.06] px-4 py-3 text-[14px] text-[#1c1c1e] leading-relaxed whitespace-pre-wrap break-words">
                {{ msg.content }}
              </div>

              <!-- Inline L2 Approval Card inside Chat! -->
              <div
                v-if="msg.proposed_ticket"
                data-testid="copilot-inline-ticket"
                class="rounded-[16px] border border-[#ff9500]/45 bg-gradient-to-b from-[#fffaf0] to-white p-4 space-y-3 shadow-xs"
              >
                <div class="flex flex-wrap items-center justify-between gap-2">
                  <div class="flex items-center gap-2">
                    <span class="px-2 py-0.5 rounded-full bg-[#ff9500] text-white text-[11px] font-bold">L2 人工审批</span>
                    <span class="text-[13px] font-semibold text-[#1c1c1e]">
                      {{ actionTypeLabel(msg.proposed_ticket.action_type) }}
                    </span>
                  </div>
                  <span
                    class="px-2.5 py-0.5 rounded-full text-[11px] font-semibold"
                    :class="
                      msg.proposed_ticket.status === 'APPROVED'
                        ? 'bg-[#34c759]/14 text-[#1f8b3c]'
                        : msg.proposed_ticket.status === 'REJECTED'
                          ? 'bg-black/[0.06] text-[#6e6e73]'
                          : 'bg-[#ff9500]/16 text-[#b26200]'
                    "
                  >
                    {{
                      msg.proposed_ticket.status === 'PENDING'
                        ? '待你确认执行'
                        : msg.proposed_ticket.status === 'APPROVED'
                          ? '已批准执行'
                          : '已取消'
                    }}
                  </span>
                </div>

                <div class="ios-code-panel px-3.5 py-2.5 text-[12px] break-all">
                  $ {{ msg.proposed_ticket.display_command }}
                </div>

                <div v-if="msg.proposed_ticket.rollback_hint" class="text-[12px] text-[#6e6e73]">
                  回退建议：{{ msg.proposed_ticket.rollback_hint }}
                </div>

                <div v-if="msg.proposed_ticket.status === 'PENDING'" class="flex items-center gap-2">
                  <el-button
                    data-testid="btn-copilot-approve"
                    size="small"
                    type="success"
                    :loading="copilotTicketBusy === msg.proposed_ticket.id"
                    @click="handleCopilotApprove(msg.proposed_ticket.id)"
                  >
                    批准并立即执行
                  </el-button>
                  <el-button
                    size="small"
                    plain
                    :disabled="copilotTicketBusy === msg.proposed_ticket.id"
                    @click="handleCopilotReject(msg.proposed_ticket.id)"
                  >
                    取消
                  </el-button>
                </div>

                <div v-else-if="msg.proposed_ticket.execution_output" class="ios-code-panel p-3 text-[11px]">
                  <pre class="whitespace-pre-wrap break-words m-0">{{ msg.proposed_ticket.execution_output }}</pre>
                </div>
              </div>
            </div>
          </div>

          <div v-if="copilotSending" class="flex items-center gap-2 text-[13px] text-[#6e6e73] py-2">
            <span class="h-2 w-2 rounded-full bg-[#007aff] animate-pulse" />
            <span>正在直连服务器采集实时数据并生成回复...</span>
          </div>
        </div>

        <!-- Bottom Input -->
        <div class="p-4 border-t border-black/[0.06] bg-white flex gap-2.5">
          <el-input
            v-model="copilotInput"
            data-testid="copilot-input"
            placeholder="继续提问或下达运维指令，例如：帮我看看 Caddyfile 配置 / 帮我重启一下 demo-proxy"
            :disabled="copilotSending"
            @keyup.enter="handleSendCopilot()"
          />
          <el-button
            data-testid="btn-copilot-send"
            type="primary"
            :loading="copilotSending"
            @click="handleSendCopilot()"
          >
            发送
          </el-button>
        </div>
      </div>
    </div>

    <!-- ==================== MODE 2: MULTI-AGENT INCIDENTS WORKBENCH ==================== -->
    <template v-else>
      <section class="ios-card p-4 space-y-3">
        <div class="flex items-center justify-between">
          <span class="text-[13px] font-semibold text-[#6e6e73]">发起多 Agent 深度根因诊断（适合复杂故障会诊）</span>
          <el-button size="small" plain @click="store.loadIncidents()">刷新事件</el-button>
        </div>
        <div class="grid grid-cols-1 md:grid-cols-3 gap-2.5">
          <el-select v-model="selectedAppId" clearable placeholder="关联应用（可选）">
            <el-option v-for="app in apps" :key="app.id" :label="`${app.name} (${app.env})`" :value="app.id" />
          </el-select>
          <el-select v-model="selectedHostId" clearable placeholder="目标主机（可选）">
            <el-option v-for="h in hosts" :key="h.id" :label="`${h.name} (${h.ip})`" :value="h.id" />
          </el-select>
          <el-select v-model="selectedClusterId" clearable placeholder="目标 K8s（可选）">
            <el-option v-for="c in clusters" :key="c.id" :label="c.name" :value="c.id" />
          </el-select>
        </div>
        <div class="flex gap-2.5">
          <el-input
            v-model="queryInput"
            placeholder="描述复杂故障现象，例如：刚发完 v2 订单接口大量 502，帮我多维度排查根因"
            class="flex-1"
            @keyup.enter="handleManualInvestigate"
          />
          <el-button type="primary" :loading="submittingQuery" @click="handleManualInvestigate">
            发起多 Agent 诊断
          </el-button>
        </div>
      </section>

      <el-alert v-if="store.errorMessage" :title="store.errorMessage" type="error" show-icon :closable="false" />

      <div class="grid grid-cols-1 lg:grid-cols-12 gap-5 items-start">
        <div class="lg:col-span-3 ios-card overflow-hidden">
          <div class="px-4 py-3 border-b border-black/[0.06] flex items-center justify-between">
            <span class="text-[14px] font-semibold text-[#1c1c1e]">故障事件</span>
            <span class="text-[12px] font-medium px-2 py-0.5 rounded-full bg-black/[0.05] text-[#6e6e73]">
              {{ store.incidents.length }}
            </span>
          </div>

          <div v-if="store.incidents.length === 0" class="px-5 py-10 text-center space-y-1.5">
            <div class="text-[14px] font-medium text-[#3a3a3c]">当前无活跃故障</div>
            <div class="text-[12px] text-[#6e6e73]">告警触发或手动发起诊断后会出现在这里</div>
          </div>

          <div v-else class="divide-y divide-black/[0.06]">
            <button
              v-for="inc in store.incidents"
              :key="inc.id"
              type="button"
              class="w-full text-left px-4 py-3 transition-colors flex items-start justify-between gap-2"
              :class="active?.id === inc.id ? 'bg-[#007aff]/[0.08]' : 'hover:bg-black/[0.02]'"
              @click="store.selectIncident(inc.id)"
            >
              <div class="min-w-0 flex-1 space-y-1">
                <div class="flex items-center gap-2">
                  <span class="h-2 w-2 rounded-full shrink-0" :class="stateDotColor(inc.state)" />
                  <span class="text-[13px] font-medium text-[#1c1c1e] truncate">{{ inc.title }}</span>
                </div>
                <div class="flex items-center gap-2 text-[11px] text-[#6e6e73]">
                  <span class="font-medium uppercase">{{ inc.env }}</span>
                  <span>{{ inc.alert_count }} 告警</span>
                </div>
              </div>
              <span class="px-2 py-0.5 rounded-full text-[11px] font-semibold shrink-0" :class="statePillClass(inc.state)">
                {{ stateLabel(inc.state) }}
              </span>
            </button>
          </div>
        </div>

        <div class="lg:col-span-9 space-y-5">
          <div v-if="!active" class="ios-card p-14 text-center space-y-2">
            <div class="text-[15px] font-medium text-[#3a3a3c]">选择一条故障事件查看详情</div>
            <div class="text-[13px] text-[#6e6e73]">这里将展示多 Agent 协作轨迹、根因分析结论与高危审批卡片</div>
          </div>

          <template v-else>
            <div class="ios-card p-5 space-y-4">
              <div class="flex flex-wrap items-center justify-between gap-3">
                <div class="flex items-center gap-2.5 min-w-0">
                  <span
                    class="px-2.5 py-0.5 rounded-full text-[11px] font-bold uppercase shrink-0"
                    :class="active.env === 'prod' ? 'bg-[#ff3b30]/14 text-[#c81e15]' : 'bg-black/[0.06] text-[#3a3a3c]'"
                  >
                    {{ active.env.toUpperCase() }}
                  </span>
                  <h2 class="text-[18px] font-semibold tracking-tight text-[#1c1c1e] truncate">{{ active.title }}</h2>
                </div>
                <span class="px-3 py-1 rounded-full text-[12px] font-semibold shrink-0" :class="statePillClass(active.state)">
                  {{ stateLabel(active.state) }}
                </span>
              </div>

              <div v-if="active.rca" class="ios-grouped-item p-4 space-y-2.5">
                <div class="flex flex-wrap items-center justify-between gap-2 text-[12px]">
                  <span class="font-semibold text-[#1f8b3c]">根因分析结论（RCA）</span>
                  <div class="flex items-center gap-2">
                    <span class="px-2 py-0.5 rounded-full bg-[#34c759]/14 text-[#1f8b3c] font-semibold">
                      置信度 {{ Math.round(active.rca.confidence * 100) }}%
                    </span>
                    <span
                      v-if="active.rca.caused_by_recent_deploy"
                      class="px-2 py-0.5 rounded-full bg-[#ff9500]/16 text-[#b26200] font-medium"
                    >
                      关联近期发布变更
                    </span>
                  </div>
                </div>
                <div class="text-[15px] font-semibold text-[#1c1c1e] leading-snug">{{ active.rca.summary }}</div>
                <div class="text-[13px] text-[#3a3a3c] leading-relaxed">{{ active.rca.root_cause }}</div>
                <ul v-if="active.rca.key_evidence.length" class="list-disc pl-5 text-[13px] text-[#3a3a3c] space-y-1 pt-1">
                  <li v-for="(ev, idx) in active.rca.key_evidence" :key="idx" class="leading-relaxed break-words">{{ ev }}</li>
                </ul>
              </div>
            </div>

            <div
              v-if="active.pending_ticket"
              class="rounded-[20px] border border-[#ff9500]/45 bg-gradient-to-b from-[#fffaf0] to-white p-5 space-y-4 shadow-sm"
            >
              <div class="flex flex-wrap items-center justify-between gap-2">
                <div class="flex items-center gap-2">
                  <span class="px-2.5 py-0.5 rounded-full bg-[#ff3b30] text-white text-[11px] font-bold uppercase">
                    {{ active.pending_ticket.env.toUpperCase() }}
                  </span>
                  <span class="text-[15px] font-semibold text-[#1c1c1e]">L2 高风险操作待人工审批</span>
                </div>
                <div class="flex items-center gap-2 text-[12px]">
                  <span
                    class="px-2.5 py-0.5 rounded-full font-mono font-semibold"
                    :class="ticketCountdown === '已过期' ? 'bg-[#ff3b30]/15 text-[#c81e15]' : 'bg-[#ff9500]/18 text-[#9a5400]'"
                  >
                    {{ ticketCountdown }}
                  </span>
                  <span class="text-[#6e6e73]">({{ formatLocalTime(active.pending_ticket.expires_at) }})</span>
                </div>
              </div>

              <div class="ios-code-panel px-4 py-3 text-[13px] leading-relaxed break-all">
                {{ active.pending_ticket.display_command }}
              </div>

              <div class="grid grid-cols-1 md:grid-cols-2 gap-2.5 text-[12px] text-[#6e6e73]">
                <div>动作类型：<span class="font-medium text-[#1c1c1e]">{{ actionTypeLabel(active.pending_ticket.action_type) }}</span></div>
                <div>基线指纹：<span class="font-mono text-[#1c1c1e]">{{ active.pending_ticket.baseline_fingerprint }}</span></div>
                <div class="md:col-span-2 break-all">
                  锁定摘要 SHA-256：<span class="font-mono text-[#b26200]">{{ active.pending_ticket.payload_sha256 }}</span>
                </div>
                <div v-if="active.pending_ticket.rollback_hint" class="md:col-span-2">
                  回退指引：<span class="text-[#3a3a3c]">{{ active.pending_ticket.rollback_hint }}</span>
                </div>
              </div>

              <div class="flex flex-wrap gap-2.5 pt-1">
                <el-button
                  data-testid="btn-approve-ticket"
                  type="success"
                  :loading="actionBusy"
                  :disabled="ticketCountdown === '已过期'"
                  @click="handleApprove(active.pending_ticket.id)"
                >
                  批准并受控执行
                </el-button>
                <el-button
                  data-testid="btn-reject-guidance"
                  type="warning"
                  :disabled="actionBusy || ticketCountdown === '已过期'"
                  @click="rejectDialogVisible = true"
                >
                  驳回并给出修改意见
                </el-button>
                <el-button
                  data-testid="btn-escalate"
                  type="danger"
                  plain
                  :loading="actionBusy"
                  @click="handleEscalate(active.pending_ticket.id)"
                >
                  转人工线下接管
                </el-button>
              </div>
            </div>

            <!-- Multi-Agent Trace Inspector (Zero-Scroll Master-Detail) -->
            <div class="ios-card p-5 space-y-4">
              <div class="flex flex-wrap items-center justify-between gap-3">
                <div>
                  <div class="text-[15px] font-semibold text-[#1c1c1e]">多 Agent 协同诊断轨迹</div>
                  <div class="text-[12px] text-[#6e6e73] mt-0.5">
                    {{ groupedTraces.length }} 个专家角色，共 {{ orderedTraces.length }} 步 · 点击左侧任意步骤直接查看完整详情
                  </div>
                </div>
                <div class="ios-segmented">
                  <button
                    type="button"
                    class="ios-segmented-btn"
                    :class="{ 'is-active': traceViewMode === 'inspector' }"
                    @click="traceViewMode = 'inspector'"
                  >
                    分步详情
                  </button>
                  <button
                    type="button"
                    class="ios-segmented-btn"
                    :class="{ 'is-active': traceViewMode === 'all' }"
                    @click="traceViewMode = 'all'"
                  >
                    平铺全部
                  </button>
                </div>
              </div>

              <div v-if="orderedTraces.length === 0" class="ios-grouped-item p-8 text-center text-[13px] text-[#6e6e73]">
                正在等待多 Agent 写入诊断步骤...
              </div>

              <div v-else-if="traceViewMode === 'inspector'" class="grid grid-cols-1 xl:grid-cols-12 gap-4 items-start">
                <div class="xl:col-span-5 space-y-3">
                  <div
                    v-for="group in groupedTraces"
                    :key="group.role"
                    data-testid="role-trace-group"
                    class="ios-grouped-item p-3 space-y-2"
                  >
                    <div class="flex items-center justify-between px-1">
                      <span class="px-2.5 py-0.5 rounded-full text-[11px] font-semibold" :class="roleBadgeClass(group.role)">
                        {{ roleLabel(group.role) }}
                      </span>
                      <span class="text-[11px] text-[#6e6e73]">{{ group.items.length }} 步</span>
                    </div>

                    <div class="space-y-1.5">
                      <button
                        v-for="trace in group.items"
                        :key="trace.id"
                        type="button"
                        data-testid="trace-step-item"
                        class="w-full text-left rounded-[12px] px-3 py-2.5 border transition-all"
                        :class="
                          selectedTrace?.id === trace.id
                            ? 'bg-[#007aff]/[0.08] border-[#007aff]/40 shadow-xs'
                            : 'bg-white border-black/[0.06] hover:border-black/[0.14]'
                        "
                        @click="selectedTraceId = trace.id"
                      >
                        <div class="flex items-center justify-between gap-2 text-[12px]">
                          <span class="font-semibold text-[#1c1c1e] truncate">
                            步骤 {{ traceIndexMap.get(trace.id) }} · {{ toolLabel(trace.tool_name) }}
                          </span>
                          <span class="text-[11px] text-[#6e6e73] shrink-0">{{ formatDuration(trace.duration_ms) }}</span>
                        </div>
                        <div class="text-[12px] text-[#6e6e73] truncate mt-1">
                          {{ trace.summary }}
                        </div>
                      </button>
                    </div>
                  </div>
                </div>

                <div
                  v-if="selectedTrace"
                  data-testid="trace-detail-pane"
                  class="xl:col-span-7 ios-grouped-item p-5 space-y-4"
                >
                  <div class="flex flex-wrap items-center justify-between gap-2 border-b border-black/[0.06] pb-3">
                    <div class="flex items-center gap-2 flex-wrap">
                      <span class="px-2.5 py-0.5 rounded-full bg-[#1c1c1e] text-white text-[11px] font-semibold">
                        步骤 {{ selectedTraceStepNumber }} / {{ orderedTraces.length }}
                      </span>
                      <span class="px-2.5 py-0.5 rounded-full text-[12px] font-semibold" :class="roleBadgeClass(selectedTrace.agent_role)">
                        {{ roleLabel(selectedTrace.agent_role) }}
                      </span>
                    </div>
                    <div class="flex items-center gap-1.5">
                      <el-button
                        size="small"
                        plain
                        :disabled="selectedTraceStepNumber <= 1"
                        @click="selectRelativeTrace(-1)"
                      >
                        上一步
                      </el-button>
                      <el-button
                        size="small"
                        plain
                        data-testid="btn-next-trace"
                        :disabled="selectedTraceStepNumber >= orderedTraces.length"
                        @click="selectRelativeTrace(1)"
                      >
                        下一步
                      </el-button>
                    </div>
                  </div>

                  <div class="grid grid-cols-1 sm:grid-cols-3 gap-2.5 text-[12px]">
                    <div class="rounded-[12px] bg-white border border-black/[0.06] px-3 py-2">
                      <div class="text-[#6e6e73]">执行动作</div>
                      <div class="font-medium text-[#1c1c1e] mt-0.5 break-words">{{ toolLabel(selectedTrace.tool_name) }}</div>
                    </div>
                    <div class="rounded-[12px] bg-white border border-black/[0.06] px-3 py-2">
                      <div class="text-[#6e6e73]">步骤耗时</div>
                      <div class="font-medium text-[#1c1c1e] mt-0.5">{{ formatDuration(selectedTrace.duration_ms) }}</div>
                    </div>
                    <div class="rounded-[12px] bg-white border border-black/[0.06] px-3 py-2">
                      <div class="text-[#6e6e73]">记录时间</div>
                      <div class="font-medium text-[#1c1c1e] mt-0.5">{{ formatLocalTime(selectedTrace.created_at) }}</div>
                    </div>
                  </div>

                  <div class="space-y-1.5">
                    <div class="text-[12px] font-semibold text-[#6e6e73]">分析结论</div>
                    <div class="rounded-[14px] bg-white border border-black/[0.06] p-4 text-[14px] text-[#1c1c1e] leading-relaxed break-words whitespace-pre-wrap">
                      {{ selectedTrace.summary }}
                    </div>
                  </div>

                  <div v-if="selectedTrace.output_preview" class="space-y-2">
                    <div class="text-[12px] font-semibold text-[#6e6e73]">采集证据与详细发现</div>
                    <div class="space-y-2">
                      <div
                        v-for="(line, idx) in splitOutputLines(selectedTrace.output_preview)"
                        :key="idx"
                        class="rounded-[12px] bg-white border border-black/[0.06] px-3.5 py-2.5 text-[13px] text-[#3a3a3c] leading-relaxed break-words whitespace-pre-wrap flex items-start gap-2.5"
                      >
                        <span class="h-5 w-5 rounded-full bg-[#007aff]/10 text-[#007aff] text-[11px] font-semibold flex items-center justify-center shrink-0 mt-0.5">
                          {{ idx + 1 }}
                        </span>
                        <span class="min-w-0 flex-1">{{ line }}</span>
                      </div>
                    </div>
                  </div>
                </div>
              </div>

              <div v-else class="space-y-3">
                <div
                  v-for="group in groupedTraces"
                  :key="group.role"
                  data-testid="role-trace-group"
                  class="ios-grouped-item p-4 space-y-3"
                >
                  <div class="flex items-center justify-between">
                    <span class="px-2.5 py-1 rounded-full text-[12px] font-semibold" :class="roleBadgeClass(group.role)">
                      {{ roleLabel(group.role) }}
                    </span>
                    <span class="text-[12px] text-[#6e6e73]">{{ group.items.length }} 次调用</span>
                  </div>

                  <div class="space-y-2.5">
                    <div
                      v-for="trace in group.items"
                      :key="trace.id"
                      class="rounded-[12px] bg-white border border-black/[0.06] p-4 space-y-2"
                    >
                      <div class="flex items-center justify-between text-[12px]">
                        <span class="font-medium text-[#3a3a3c]">
                          步骤 {{ traceIndexMap.get(trace.id) }} · {{ toolLabel(trace.tool_name) }}
                        </span>
                        <span class="text-[#6e6e73]">{{ formatDuration(trace.duration_ms) }}</span>
                      </div>
                      <div class="text-[13px] text-[#1c1c1e] leading-relaxed break-words whitespace-pre-wrap">
                        {{ trace.summary }}
                      </div>
                      <ul
                        v-if="trace.output_preview"
                        class="list-disc pl-5 text-[12px] text-[#3a3a3c] space-y-1 pt-1 border-t border-black/[0.05]"
                      >
                        <li v-for="(line, idx) in splitOutputLines(trace.output_preview)" :key="idx" class="break-words whitespace-pre-wrap">
                          {{ line }}
                        </li>
                      </ul>
                    </div>
                  </div>
                </div>
              </div>
            </div>
          </template>
        </div>
      </div>
    </template>

    <el-dialog v-model="rejectDialogVisible" title="驳回预案并指导重新规划" width="460px">
      <el-input
        v-model="rejectGuidance"
        type="textarea"
        :rows="3"
        placeholder="例如：不要回滚版本，请改为将 Deployment 扩容到 4 个副本扛住流量"
      />
      <template #footer>
        <el-button @click="rejectDialogVisible = false">取消</el-button>
        <el-button type="warning" :loading="actionBusy" @click="handleRejectSubmit">提交意见并重规划</el-button>
      </template>
    </el-dialog>
  </div>
</template>
