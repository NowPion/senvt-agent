<script setup lang="ts">
import { computed, onMounted, onUnmounted, ref } from 'vue';
import { ElMessage } from 'element-plus';
import { api } from '../api/client';
import { useIncidentStore } from '../stores/incidentStore';
import type { ApplicationRead, HostRead, K8sClusterRead, TraceRead } from '../types/domain';

const store = useIncidentStore();
const apps = ref<ApplicationRead[]>([]);
const hosts = ref<HostRead[]>([]);
const clusters = ref<K8sClusterRead[]>([]);

const queryInput = ref('');
const selectedAppId = ref<string | null>(null);
const selectedHostId = ref<string | null>(null);
const selectedClusterId = ref<string | null>(null);
const submittingQuery = ref(false);

const rejectDialogVisible = ref(false);
const rejectGuidance = ref('');
const actionBusy = ref(false);

const nowMs = ref(Date.now());
let countdownTimer: ReturnType<typeof setInterval> | null = null;

const active = computed(() => store.activeIncident);

const groupedTraces = computed(() => {
  const traces = active.value?.traces ?? [];
  const groups = new Map<string, TraceRead[]>();
  for (const t of traces) {
    const bucket = groups.get(t.agent_role);
    if (bucket) {
      bucket.push(t);
    } else {
      groups.set(t.agent_role, [t]);
    }
  }
  return Array.from(groups.entries()).map(([role, items]) => ({ role, items }));
});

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
  return Number.isNaN(d.getTime()) ? iso : d.toLocaleString();
}

function stateTagType(state: string) {
  if (state === 'Resolved') return 'success';
  if (state === 'AwaitingApproval') return 'warning';
  if (state === 'Escalated') return 'danger';
  return 'info';
}

function roleBadgeClass(role: string) {
  if (role.includes('Triage')) return 'bg-sky-500/20 text-sky-300 border-sky-500/30';
  if (role.includes('Prometheus')) return 'bg-amber-500/20 text-amber-300 border-amber-500/30';
  if (role.includes('Kubernetes')) return 'bg-indigo-500/20 text-indigo-300 border-indigo-500/30';
  if (role.includes('Host')) return 'bg-emerald-500/20 text-emerald-300 border-emerald-500/30';
  return 'bg-purple-500/20 text-purple-300 border-purple-500/30';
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
  } catch {
    // Non-fatal in isolated test environments without backend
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
    <header class="flex flex-wrap items-center justify-between gap-4">
      <div>
        <h1 class="text-xl font-semibold text-white">多 Agent 智能排障工作台</h1>
        <p class="text-sm text-slate-400">告警自动触发 &amp; 交互式对话排障 · 实时思维链追踪 · L2 高危审批闭环</p>
      </div>
      <el-button size="small" @click="store.loadIncidents()">刷新事件</el-button>
    </header>

    <!-- Manual Chat Trigger -->
    <section class="rounded-xl border border-slate-800 bg-slate-900/70 p-4 space-y-3">
      <div class="text-xs font-medium uppercase tracking-wider text-slate-400">主动发起交互式排障</div>
      <div class="grid grid-cols-1 md:grid-cols-3 gap-3">
        <el-select v-model="selectedAppId" clearable placeholder="关联应用 (可选)">
          <el-option v-for="app in apps" :key="app.id" :label="`${app.name} (${app.env})`" :value="app.id" />
        </el-select>
        <el-select v-model="selectedHostId" clearable placeholder="目标主机 (可选)">
          <el-option v-for="h in hosts" :key="h.id" :label="`${h.name} (${h.ip})`" :value="h.id" />
        </el-select>
        <el-select v-model="selectedClusterId" clearable placeholder="目标 K8s (可选)">
          <el-option v-for="c in clusters" :key="c.id" :label="c.name" :value="c.id" />
        </el-select>
      </div>
      <div class="flex gap-3">
        <el-input
          v-model="queryInput"
          placeholder="描述故障现象，例如：刚发完 v2 订单接口大量 502，帮我排查根因"
          class="flex-1"
          @keyup.enter="handleManualInvestigate"
        />
        <el-button type="primary" :loading="submittingQuery" @click="handleManualInvestigate">
          开始排障
        </el-button>
      </div>
    </section>

    <el-alert v-if="store.errorMessage" :title="store.errorMessage" type="error" show-icon :closable="false" />

    <!-- Split Workbench -->
    <div class="grid grid-cols-1 lg:grid-cols-12 gap-5">
      <!-- Left: Incident List -->
      <div class="lg:col-span-4 rounded-xl border border-slate-800 bg-slate-900/60 p-4 space-y-3">
        <div class="text-sm font-medium text-slate-300">故障事件列表 ({{ store.incidents.length }})</div>
        <div v-if="store.incidents.length === 0" class="text-sm text-slate-500 py-8 text-center">
          暂无故障事件，等待 Alertmanager 告警或上方主动发起排障
        </div>
        <div class="space-y-2 max-h-[640px] overflow-y-auto">
          <button
            v-for="inc in store.incidents"
            :key="inc.id"
            type="button"
            class="w-full text-left rounded-lg border p-3 transition-colors"
            :class="
              active?.id === inc.id
                ? 'border-emerald-500/50 bg-emerald-500/10'
                : 'border-slate-800 bg-slate-950/60 hover:border-slate-700'
            "
            @click="store.selectIncident(inc.id)"
          >
            <div class="flex items-center justify-between gap-2">
              <span class="text-sm font-medium text-slate-100 truncate">{{ inc.title }}</span>
              <el-tag :type="stateTagType(inc.state)" size="small">{{ inc.state }}</el-tag>
            </div>
            <div class="mt-2 flex items-center justify-between text-xs text-slate-400">
              <span>{{ inc.env.toUpperCase() }} · 聚合告警 {{ inc.alert_count }} 条</span>
              <span>{{ inc.source }}</span>
            </div>
          </button>
        </div>
      </div>

      <!-- Right: Active Incident Live Trace & Inline HITL Approval -->
      <div class="lg:col-span-8 space-y-4">
        <div v-if="!active" class="rounded-xl border border-slate-800 bg-slate-900/50 p-12 text-center text-slate-500">
          请在左侧选择一个故障事件查看多 Agent 协同诊断轨迹与审批预案
        </div>

        <template v-else>
          <!-- Incident Header + RCA -->
          <div class="rounded-xl border border-slate-800 bg-slate-900/70 p-5 space-y-3">
            <div class="flex flex-wrap items-center justify-between gap-2">
              <div class="flex items-center gap-2">
                <span
                  class="px-2 py-0.5 rounded text-xs font-bold uppercase"
                  :class="active.env === 'prod' ? 'bg-red-500/20 text-red-300 border border-red-500/40' : 'bg-slate-700 text-slate-200'"
                >
                  {{ active.env.toUpperCase() }}
                </span>
                <h2 class="text-lg font-semibold text-white">{{ active.title }}</h2>
              </div>
              <el-tag :type="stateTagType(active.state)">{{ active.state }}</el-tag>
            </div>

            <div v-if="active.rca" class="rounded-lg border border-slate-700/80 bg-slate-950/80 p-4 space-y-2">
              <div class="flex items-center justify-between text-xs">
                <span class="font-semibold text-emerald-300">根因分析结论 (RCA)</span>
                <span class="text-slate-400">
                  置信度 {{ Math.round(active.rca.confidence * 100) }}%
                  <span v-if="active.rca.caused_by_recent_deploy" class="ml-2 text-amber-300">· 关联近期发布变更</span>
                </span>
              </div>
              <div class="text-sm text-slate-100 font-medium">{{ active.rca.summary }}</div>
              <div class="text-xs text-slate-400">{{ active.rca.root_cause }}</div>
              <ul v-if="active.rca.key_evidence.length" class="list-disc pl-5 text-xs text-slate-300 space-y-1">
                <li v-for="(ev, idx) in active.rca.key_evidence" :key="idx">{{ ev }}</li>
              </ul>
            </div>
          </div>

          <!-- Inline HITL L2 Approval Card -->
          <div
            v-if="active.pending_ticket"
            class="rounded-xl border-2 border-amber-500/60 bg-amber-950/20 p-5 space-y-4"
          >
            <div class="flex flex-wrap items-center justify-between gap-2">
              <div class="flex items-center gap-2">
                <span class="px-2 py-0.5 rounded bg-red-600 text-white text-xs font-bold uppercase">
                  {{ active.pending_ticket.env.toUpperCase() }}
                </span>
                <span class="font-semibold text-amber-200">L2 高风险操作待人工审批</span>
              </div>
              <div class="flex items-center gap-2 text-xs">
                <span
                  class="px-2 py-0.5 rounded font-mono font-semibold"
                  :class="ticketCountdown === '已过期' ? 'bg-red-500/30 text-red-200' : 'bg-amber-500/25 text-amber-200'"
                >
                  {{ ticketCountdown }}
                </span>
                <span class="text-slate-400">({{ formatLocalTime(active.pending_ticket.expires_at) }})</span>
              </div>
            </div>

            <div class="rounded-lg bg-slate-950 p-3 font-mono text-sm text-emerald-300 border border-slate-800">
              {{ active.pending_ticket.display_command }}
            </div>

            <div class="grid grid-cols-1 md:grid-cols-2 gap-2 text-xs text-slate-300">
              <div>动作类型：<span class="font-mono text-slate-100">{{ active.pending_ticket.action_type }}</span></div>
              <div>基线指纹：<span class="font-mono text-slate-100">{{ active.pending_ticket.baseline_fingerprint }}</span></div>
              <div class="md:col-span-2">
                锁定摘要 SHA-256：<span class="font-mono text-amber-300">{{ active.pending_ticket.payload_sha256 }}</span>
              </div>
              <div v-if="active.pending_ticket.rollback_hint" class="md:col-span-2 text-slate-400">
                回退指引：{{ active.pending_ticket.rollback_hint }}
              </div>
            </div>

            <div class="flex flex-wrap gap-3">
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

          <!-- Role-Grouped Multi-Agent Live Trace -->
          <div class="rounded-xl border border-slate-800 bg-slate-900/70 p-5 space-y-4">
            <div class="text-sm font-medium text-slate-200">
              多 Agent 协同诊断轨迹（{{ groupedTraces.length }} 个角色 · 共 {{ active.traces.length }} 步）
            </div>
            <div
              v-for="group in groupedTraces"
              :key="group.role"
              data-testid="role-trace-group"
              class="rounded-xl border border-slate-800 bg-slate-950/60 p-4 space-y-2.5"
            >
              <div class="flex items-center justify-between">
                <span class="px-2.5 py-0.5 rounded border text-xs font-semibold" :class="roleBadgeClass(group.role)">
                  {{ group.role }}
                </span>
                <span class="text-xs text-slate-500">{{ group.items.length }} 次操作</span>
              </div>
              <div
                v-for="trace in group.items"
                :key="trace.id"
                class="rounded-lg border border-slate-800/80 bg-slate-900/70 p-3 space-y-1.5"
              >
                <div class="flex items-center justify-between text-xs">
                  <span class="font-mono text-slate-400">{{ trace.tool_name }}</span>
                  <span class="text-slate-500">{{ trace.duration_ms }}ms</span>
                </div>
                <div class="text-sm text-slate-200">{{ trace.summary }}</div>
                <pre
                  v-if="trace.output_preview"
                  class="text-xs text-slate-400 bg-slate-950 p-2 rounded overflow-x-auto whitespace-pre-wrap"
                >{{ trace.output_preview }}</pre>
              </div>
            </div>
          </div>
        </template>
      </div>
    </div>

    <el-dialog v-model="rejectDialogVisible" title="驳回预案并指导 Agent 重新规划" width="480px">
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
