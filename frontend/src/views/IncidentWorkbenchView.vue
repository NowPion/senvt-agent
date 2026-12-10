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
  if (role.includes('Triage')) return 'bg-[#007aff]/12 text-[#0062cc]';
  if (role.includes('Prometheus')) return 'bg-[#ff9500]/14 text-[#b26200]';
  if (role.includes('Kubernetes')) return 'bg-[#5856d6]/12 text-[#4341b5]';
  if (role.includes('Host')) return 'bg-[#34c759]/14 text-[#1f8b3c]';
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
  <div class="space-y-6">
    <!-- iOS Large Title Header -->
    <header class="flex flex-wrap items-end justify-between gap-4">
      <div>
        <h1 class="text-[28px] font-bold tracking-[-0.025em] text-[#1c1c1e] leading-tight">
          多 Agent 智能排障工作台
        </h1>
        <p class="text-[14px] text-[#6e6e73] mt-1">
          接收告警自动定位根因，或直接发起交互式诊断与人工审批
        </p>
      </div>
      <el-button plain @click="store.loadIncidents()">刷新事件</el-button>
    </header>

    <!-- iOS Inset Grouped Quick Investigate Sheet -->
    <section class="ios-card p-5 space-y-3.5">
      <div class="text-[13px] font-semibold text-[#6e6e73]">发起交互式排障</div>
      <div class="grid grid-cols-1 md:grid-cols-3 gap-3">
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

    <!-- iPadOS Split View -->
    <div class="grid grid-cols-1 lg:grid-cols-12 gap-5 items-start">
      <!-- Left: Grouped Incident List -->
      <div class="lg:col-span-4 ios-card overflow-hidden">
        <div class="px-5 py-3.5 border-b border-black/[0.06] flex items-center justify-between">
          <span class="text-[14px] font-semibold text-[#1c1c1e]">故障事件</span>
          <span class="text-[12px] font-medium px-2 py-0.5 rounded-full bg-black/[0.05] text-[#6e6e73]">
            {{ store.incidents.length }}
          </span>
        </div>

        <div v-if="store.incidents.length === 0" class="px-6 py-12 text-center space-y-1.5">
          <div class="text-[14px] font-medium text-[#3a3a3c]">当前无活跃故障</div>
          <div class="text-[12px] text-[#6e6e73]">等待 Alertmanager 触发告警，或在上方输入现象主动排查</div>
        </div>

        <div v-else class="divide-y divide-black/[0.06] max-h-[640px] overflow-y-auto">
          <button
            v-for="inc in store.incidents"
            :key="inc.id"
            type="button"
            class="w-full text-left px-5 py-3.5 transition-colors flex items-start justify-between gap-3"
            :class="active?.id === inc.id ? 'bg-[#007aff]/[0.08]' : 'hover:bg-black/[0.02]'"
            @click="store.selectIncident(inc.id)"
          >
            <div class="min-w-0 flex-1 space-y-1.5">
              <div class="flex items-center gap-2">
                <span class="h-2 w-2 rounded-full shrink-0" :class="stateDotColor(inc.state)" />
                <span class="text-[14px] font-medium text-[#1c1c1e] truncate">{{ inc.title }}</span>
              </div>
              <div class="flex items-center gap-2 text-[12px] text-[#6e6e73]">
                <span class="font-medium uppercase">{{ inc.env }}</span>
                <span>聚合 {{ inc.alert_count }} 条告警</span>
              </div>
            </div>
            <div class="flex items-center gap-1.5 shrink-0">
              <span class="px-2 py-0.5 rounded-full text-[11px] font-semibold" :class="statePillClass(inc.state)">
                {{ inc.state }}
              </span>
              <span class="text-[#aeaeb2] text-sm">›</span>
            </div>
          </button>
        </div>
      </div>

      <!-- Right: Incident Detail, RCA, Approval Sheet & Traces -->
      <div class="lg:col-span-8 space-y-5">
        <div v-if="!active" class="ios-card p-14 text-center space-y-2">
          <div class="text-[15px] font-medium text-[#3a3a3c]">选择一条故障事件查看详情</div>
          <div class="text-[13px] text-[#6e6e73]">这里将实时展示多 Agent 协作轨迹、根因分析结论与高危审批卡片</div>
        </div>

        <template v-else>
          <!-- Incident Overview + RCA -->
          <div class="ios-card p-6 space-y-4">
            <div class="flex flex-wrap items-center justify-between gap-3">
              <div class="flex items-center gap-2.5">
                <span
                  class="px-2.5 py-0.5 rounded-full text-[11px] font-bold uppercase"
                  :class="active.env === 'prod' ? 'bg-[#ff3b30]/14 text-[#c81e15]' : 'bg-black/[0.06] text-[#3a3a3c]'"
                >
                  {{ active.env.toUpperCase() }}
                </span>
                <h2 class="text-[18px] font-semibold tracking-tight text-[#1c1c1e]">{{ active.title }}</h2>
              </div>
              <span class="px-3 py-1 rounded-full text-[12px] font-semibold" :class="statePillClass(active.state)">
                {{ active.state }}
              </span>
            </div>

            <div v-if="active.rca" class="ios-grouped-item p-4 space-y-2.5">
              <div class="flex flex-wrap items-center justify-between gap-2 text-[12px]">
                <span class="font-semibold text-[#1f8b3c]">根因分析结论 (RCA)</span>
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
              <div class="text-[15px] font-semibold text-[#1c1c1e]">{{ active.rca.summary }}</div>
              <div class="text-[13px] text-[#6e6e73] leading-relaxed">{{ active.rca.root_cause }}</div>
              <ul v-if="active.rca.key_evidence.length" class="list-disc pl-5 text-[13px] text-[#3a3a3c] space-y-1 pt-1">
                <li v-for="(ev, idx) in active.rca.key_evidence" :key="idx">{{ ev }}</li>
              </ul>
            </div>
          </div>

          <!-- iOS High-Risk L2 Approval Alert Sheet -->
          <div
            v-if="active.pending_ticket"
            class="rounded-[20px] border border-[#ff9500]/45 bg-gradient-to-b from-[#fffaf0] to-white p-6 space-y-4 shadow-sm"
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

            <div class="ios-code-panel px-4 py-3 text-[13px] leading-relaxed">
              {{ active.pending_ticket.display_command }}
            </div>

            <div class="grid grid-cols-1 md:grid-cols-2 gap-2.5 text-[12px] text-[#6e6e73]">
              <div>动作类型：<span class="font-mono text-[#1c1c1e]">{{ active.pending_ticket.action_type }}</span></div>
              <div>基线指纹：<span class="font-mono text-[#1c1c1e]">{{ active.pending_ticket.baseline_fingerprint }}</span></div>
              <div class="md:col-span-2">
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

          <!-- Role-Grouped Multi-Agent Trace Stack -->
          <div class="ios-card p-6 space-y-4">
            <div class="flex items-center justify-between">
              <span class="text-[15px] font-semibold text-[#1c1c1e]">多 Agent 协同诊断轨迹</span>
              <span class="text-[12px] text-[#6e6e73]">
                {{ groupedTraces.length }} 个专家角色，共 {{ active.traces.length }} 步
              </span>
            </div>

            <div
              v-for="group in groupedTraces"
              :key="group.role"
              data-testid="role-trace-group"
              class="ios-grouped-item p-4 space-y-3"
            >
              <div class="flex items-center justify-between">
                <span class="px-2.5 py-1 rounded-full text-[12px] font-semibold" :class="roleBadgeClass(group.role)">
                  {{ group.role }}
                </span>
                <span class="text-[12px] text-[#6e6e73]">{{ group.items.length }} 次调用</span>
              </div>

              <div class="space-y-2">
                <div
                  v-for="trace in group.items"
                  :key="trace.id"
                  class="rounded-[12px] bg-white border border-black/[0.06] p-3.5 space-y-1.5"
                >
                  <div class="flex items-center justify-between text-[12px]">
                    <span class="font-mono text-[#6e6e73]">{{ trace.tool_name }}</span>
                    <span class="text-[#aeaeb2]">{{ trace.duration_ms }}ms</span>
                  </div>
                  <div class="text-[13px] text-[#1c1c1e]">{{ trace.summary }}</div>
                  <pre
                    v-if="trace.output_preview"
                    class="ios-code-panel text-[11px] p-3 overflow-x-auto whitespace-pre-wrap"
                  >{{ trace.output_preview }}</pre>
                </div>
              </div>
            </div>
          </div>
        </template>
      </div>
    </div>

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
