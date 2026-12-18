<script setup lang="ts">
import { computed, onUnmounted, ref, watch } from 'vue';
import { ElMessage } from 'element-plus';
import { api } from '../app/api';
import AuditTrail from '../features/approvals/AuditTrail.vue';
import type { AuditLogRead, TicketStatus, TicketSummaryRead } from '../features/approvals/types';
import { localTime } from '../shared/time';

const labels: Record<TicketStatus | 'ALL', string> = {
  PENDING: '待审批', ALL: '全部', APPROVED: '已批准', REJECTED: '已驳回', ESCALATED: '已转人工', EXPIRED: '已过期',
};
const status = ref<TicketStatus | 'ALL'>('PENDING');
const tickets = ref<TicketSummaryRead[]>([]);
const logs = ref<AuditLogRead[]>([]);
const loading = ref(false);
const issue = ref('');
const withdrawn = ref('');
const busy = ref('');
const now = ref(Date.now());
const timer = window.setInterval(() => { now.value = Date.now(); }, 1000);
const auditLoading = ref(false);
const auditIssue = ref('');
const pending = ref<{ ticket: TicketSummaryRead; action: 'approve' | 'reject' | 'escalate' }>();
const guidance = ref('');
const decisionLabels = { approve: '批准并执行', reject: '驳回并说明原因', escalate: '转人工接管' };
const expired = computed(() => !!pending.value && Date.parse(pending.value.ticket.expires_at) <= now.value);
function checkPending() {
  if (!document.hidden && !loading.value && !auditLoading.value && !busy.value && (pending.value || status.value === 'PENDING' || status.value === 'ALL')) {
    void refresh(true);
  }
}
const queueTimer = window.setInterval(checkPending, 15000);
document.addEventListener('visibilitychange', checkPending);
onUnmounted(() => {
  window.clearInterval(timer);
  window.clearInterval(queueTimer);
  document.removeEventListener('visibilitychange', checkPending);
  pending.value = undefined;
  ++currentRequest;
});
const term = ref('');
const filtered = computed(() => {
  const query = term.value.trim().toLowerCase();
  if (!query) return tickets.value;
  return tickets.value.filter(item => [item.display_command, item.action_type, item.approver, item.env, item.id, item.target, item.incident_title]
    .some(value => value?.toLowerCase().includes(query)));
});
let currentRequest = 0;
async function refresh(queueOnly = false) {
  const seq = ++currentRequest;
  loading.value = true;
  if (!queueOnly) withdrawn.value = '';
  const loadTickets = api.listApprovals(status.value === 'ALL' ? undefined : status.value)
    .then(items => {
      if (seq !== currentRequest) return;
      issue.value = '';
      tickets.value = items;
      const ticket = pending.value?.ticket;
      const actionable = (source?: TicketSummaryRead['source']) => source === 'incident' || source === 'cluster';
      if (ticket && !items.some(item => item.id === ticket.id && item.status === 'PENDING' && item.source === ticket.source && actionable(item.source))) {
        withdrawn.value = ticket.source === 'cluster'
          ? `「${ticket.display_command || ticket.target}」已不再待审批，请核对集群状态。`
          : `「${ticket.incident_title || ticket.target}」已不再待审批，请核对故障状态。`;
        pending.value = undefined;
        guidance.value = '';
      }
    })
    .catch(error => { if (seq === currentRequest) issue.value = error instanceof Error ? error.message : '无法获取审批数据'; })
    .finally(() => { if (seq === currentRequest) loading.value = false; });
  if (queueOnly) return loadTickets;
  auditLoading.value = true;
  auditIssue.value = '';
  const loadLogs = api.listAuditLogs()
    .then(entries => { if (seq === currentRequest) logs.value = entries; })
    .catch(error => { if (seq === currentRequest) auditIssue.value = error instanceof Error ? error.message : '无法获取审计数据'; })
    .finally(() => { if (seq === currentRequest) auditLoading.value = false; });
  await Promise.all([loadTickets, loadLogs]);
}
watch(status, () => { tickets.value = []; void refresh(); }, { immediate: true });

async function submit() {
  if (busy.value || !pending.value || loading.value || issue.value) return;
  const { ticket, action } = pending.value;
  now.value = Date.now();
  if (expired.value || (action === 'reject' && !guidance.value.trim())) return;
  busy.value = ticket.id;
  try {
    if (ticket.source === 'cluster') {
      if (action === 'approve') {
        const reply = await api.approveClusterTicket(ticket.id);
        if (reply.execution_state === 'ready') ElMessage.success(reply.output || '变更已提交并确认就绪');
        else if (reply.execution_state === 'submitted') ElMessage.info(reply.output || '变更已提交，尚未确认就绪');
        else ElMessage.warning(reply.output || '提交结果未确认，请核对集群状态，切勿重复提交');
      } else if (action === 'reject') {
        await api.rejectClusterTicket(ticket.id, guidance.value.trim());
        ElMessage.info('已驳回集群变更申请');
      } else {
        await api.escalateClusterTicket(ticket.id);
        ElMessage.info('已转人工接管');
      }
    } else if (action === 'approve') {
      const reply = await api.approveTicket(ticket.id);
      if (reply.incident_state === 'Escalated') ElMessage.warning('已批准，处置未确认恢复，已转人工');
      else if (reply.incident_state === 'Resolved') ElMessage.success('故障已恢复，请在详情核对执行记录和恢复依据');
      else ElMessage.info('已批准，请在故障详情查看执行和复检结果');
    } else if (action === 'reject') {
      const reply = await api.rejectTicket(ticket.id, guidance.value.trim());
      ElMessage.info(reply.incident_state === 'Escalated' ? '已驳回，需人工处理' : '已驳回，请在故障详情核对最新状态');
    } else {
      await api.escalateTicket(ticket.id);
      ElMessage.info('已转人工接管');
    }
  } catch (error) {
    ElMessage.error(error instanceof Error ? error.message : '提交失败，请核对最新状态');
  } finally {
    busy.value = guidance.value = '';
    if (pending.value) {
      pending.value = undefined;
      void refresh();
    }
  }
}
</script>

<template>
  <header class="page-head">
    <div><h1>审批与审计</h1><p>核对环境、操作内容和版本基线。对话建议请回到原会话处理。</p></div>
    <el-button :loading="loading" @click="refresh()">刷新</el-button>
  </header>
  <el-alert v-if="issue" :title="issue" type="error" :closable="false" />
  <p v-if="withdrawn" role="status" class="mb-3 text-[var(--warning)]">{{ withdrawn }}</p>
  <section class="panel mb-5">
    <div class="panel-head">
      <h2>变更审批</h2>
      <el-input v-model="term" type="search" placeholder="查找动作、环境或审批人" aria-label="查询工单" clearable class="search" />
    </div>
    <div class="filters">
      <el-radio-group v-model="status" data-testid="approval-status-filter" aria-label="审批状态">
        <el-radio-button v-for="(label, key) in labels" :key="key" :value="key">{{ label }}</el-radio-button>
      </el-radio-group>
    </div>
    <div v-if="!filtered.length" class="empty-state">{{ loading ? '获取工单中…' : issue ? '暂时无法查看工单' : '没有匹配的工单' }}</div>
    <article v-for="item in filtered" :key="item.id" class="ticket">
      <div>
        <div class="meta"><b>{{ item.env.toUpperCase() }}</b> {{ item.status === 'PENDING' && Date.parse(item.expires_at) <= now ? '已过期' : labels[item.status] }} · {{ localTime(item.created_at) }} · 基线 {{ item.baseline_fingerprint }}</div>
        <div v-if="item.target">{{ item.target }}</div>
        <p v-if="item.source === 'incident'">{{ item.incident_title }} · 故障 {{ item.incident_id }}</p>
        <p v-else-if="item.source === 'cluster'">集群变更 · 执行前会重新核对基线与版本</p>
        <strong class="mono">{{ item.display_command }}</strong>
        <p v-if="item.rollback_hint">回退建议　{{ item.rollback_hint }}</p>
        <p v-if="item.status === 'PENDING'">有效期至 {{ localTime(item.expires_at) }}</p>
        <p v-if="item.approver">{{ item.approver }}　{{ item.rejection_guidance }}</p>
      </div>
      <div class="actions">
        <span v-if="item.source === 'unknown'" class="muted">来源已失效</span>
        <RouterLink v-else-if="item.source === 'copilot' && item.incident_id" :to="{ name: 'workbench', query: { mode: 'copilot', sessionId: item.incident_id } }">查看原对话</RouterLink>
        <template v-else>
          <RouterLink v-if="item.source === 'incident' && item.incident_id" :to="{ name: 'workbench', query: { mode: 'incidents', incidentId: item.incident_id } }">查看故障</RouterLink>
          <RouterLink v-else-if="item.source === 'cluster'" :to="{ name: 'k8s' }">查看集群</RouterLink>
          <template v-if="item.status === 'PENDING' && Date.parse(item.expires_at) > now && item.target">
            <el-button data-testid="review-approve" type="primary" :disabled="!!busy || loading || !!issue" @click="pending = { ticket: item, action: 'approve' }">批准</el-button>
            <el-button data-testid="review-reject" :disabled="!!busy || loading || !!issue" @click="pending = { ticket: item, action: 'reject' }">驳回</el-button>
            <el-button data-testid="review-escalate" :disabled="!!busy || loading || !!issue" @click="pending = { ticket: item, action: 'escalate' }">转人工</el-button>
          </template>
        </template>
      </div>
    </article>
  </section>
  <el-alert v-if="auditIssue" type="error" :title="auditIssue" :closable="false" />
  <AuditTrail :logs="logs" :loading="auditLoading" :error="auditIssue" />
  <el-dialog v-if="pending" :model-value="true" :title="decisionLabels[pending.action]" width="510px"
    :close-on-click-modal="false" :close-on-press-escape="!busy" :show-close="!busy" @close="pending = undefined; guidance = ''">
    <div class="space-y-3 [overflow-wrap:anywhere]">
      <strong>{{ pending.ticket.env.toUpperCase() }} · {{ pending.ticket.target }}</strong>
      <p v-if="pending.ticket.source === 'incident'">{{ pending.ticket.incident_title }} · 故障 {{ pending.ticket.incident_id }}</p>
      <p v-else-if="pending.ticket.source === 'cluster'">集群变更 · 基线 {{ pending.ticket.baseline_fingerprint }}</p>
      <pre class="code-panel">{{ pending.ticket.display_command }}</pre>
      <p v-if="pending.ticket.rollback_hint">回退建议　{{ pending.ticket.rollback_hint }}</p>
      <el-input v-if="pending.action === 'reject'" v-model="guidance" type="textarea" aria-label="驳回意见" placeholder="填写修改建议" />
      <p v-if="expired" role="alert" class="text-[var(--danger)]">审批已过期，无法提交</p>
      <p v-else-if="issue" role="alert" class="text-[var(--danger)]">工单状态同步失败，请刷新后重试。</p>
    </div>
    <template #footer>
      <el-button :disabled="!!busy" @click="pending = undefined; guidance = ''">取消</el-button>
      <el-button data-testid="submit-decision" type="primary" :loading="!!busy" :disabled="expired || loading || !!issue || (pending.action === 'reject' && !guidance.trim())" @click="submit">{{ decisionLabels[pending.action] }}</el-button>
    </template>
  </el-dialog>
</template>

<style scoped>
.search { max-width:260px }
.filters { padding:16px 20px 0 }
.filters + .ticket { margin-top:16px }
@media (max-width:767px) {
  .filters { padding:12px 14px 0 }
  .filters :deep(.el-radio-group) { display:grid; grid-template-columns:repeat(3,minmax(0,1fr)) }
  .filters :deep(.el-radio-button .el-radio-button__inner) { width:100%; padding-inline:2px; white-space:normal }
  .search { max-width:none }
}
.ticket { display:flex; flex-wrap:wrap; justify-content:space-between; align-items:center; gap:14px; border-top:1px solid var(--line); padding:16px 18px; overflow-wrap:anywhere }
.meta, .ticket p { color:var(--muted); font-size:13px }
.meta b { color:var(--ink); margin-right:8px }
.ticket strong { display:block; margin:6px 0; white-space:pre-wrap }
.actions { display:flex; align-items:center; flex-wrap:wrap; gap:8px }
.actions a { color:var(--accent); margin-right:8px; font-weight:600 }
.actions .el-button { margin:0 }
</style>
