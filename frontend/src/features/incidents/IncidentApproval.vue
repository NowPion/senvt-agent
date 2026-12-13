<script setup lang="ts">
import { computed, onBeforeUnmount, ref } from 'vue';
import type { TicketSummaryRead } from '../approvals/types';
import { localTime, toolLabel } from './labels';
import { useIncidentStore } from './store';

const props = defineProps<{ ticket: TicketSummaryRead }>();
const store = useIncidentStore();
const submitting = ref('');
const rejecting = ref(false);
const guidance = ref('');
const now = ref(Date.now());
const seconds = computed(() => Math.ceil((Date.parse(props.ticket.expires_at) - now.value) / 1000));
const valid = computed(() => seconds.value > 0 && props.ticket.status === 'PENDING');
const timer = setInterval(() => {
  now.value = Date.now();
  if (!valid.value) clearInterval(timer);
}, 1000);
onBeforeUnmount(() => clearInterval(timer));

async function decide(action: 'approve' | 'reject' | 'escalate') {
  now.value = Date.now();
  if (store.deciding || !valid.value) return;
  if (action === 'reject' && !guidance.value.trim()) return;
  submitting.value = action;
  try {
    if (action === 'approve') await store.approveTicket(props.ticket.id);
    else if (action === 'reject') await store.rejectTicket(props.ticket.id, guidance.value.trim());
    else await store.escalateTicket(props.ticket.id);
  } finally {
    rejecting.value = false;
    submitting.value = '';
  }
}
</script>

<template>
  <section class="panel">
    <div class="panel-head flex-wrap gap-2">
      <h2>L2 待人工审批 · {{ ticket.env.toUpperCase() }}</h2>
      <strong class="mono text-[var(--warning)]">{{ valid ? `剩余 ${Math.floor(seconds / 60)}分 ${String(seconds % 60).padStart(2, '0')}秒` : '已过期' }}</strong>
    </div>
    <div class="space-y-3 p-4">
      <p>{{ toolLabel(ticket.action_type) }} <span class="muted text-sm">有效期至 {{ localTime(ticket.expires_at) }}</span></p>
      <pre class="code-panel">{{ ticket.display_command }}</pre>
      <p v-if="ticket.rollback_hint">回退指引：{{ ticket.rollback_hint }}</p>
      <div class="muted space-y-1 text-sm">
        <p>基线指纹 <span class="mono">{{ ticket.baseline_fingerprint }}</span></p>
        <p>锁定摘要 SHA-256 <span class="mono">{{ ticket.payload_sha256 }}</span></p>
      </div>
      <div class="flex flex-wrap gap-2">
        <el-button data-testid="btn-approve-ticket" type="primary" :loading="submitting === 'approve'" :disabled="!!store.deciding || !valid" @click="decide('approve')">批准并受控执行</el-button>
        <el-button data-testid="btn-reject-guidance" :disabled="!!store.deciding || !valid" @click="rejecting = true">驳回并给出修改意见</el-button>
        <el-button data-testid="btn-escalate" :loading="submitting === 'escalate'" :disabled="!!store.deciding || !valid" @click="decide('escalate')">转人工接管</el-button>
      </div>
      <p v-if="submitting" role="status" class="muted">正在提交决定，请勿重复操作。</p>
      <p v-if="!valid" class="muted">工单已过期，下一轮巡检将转交人工。请刷新事件队列核对状态。</p>
    </div>
    <el-dialog v-model="rejecting" title="驳回预案并重新规划" width="min(92vw, 460px)">
      <el-input v-model="guidance" type="textarea" :rows="3" aria-label="修改意见" placeholder="请说明需修改的操作和约束" />
      <template #footer>
        <el-button @click="rejecting = false">取消</el-button>
        <el-button type="primary" :loading="submitting === 'reject'" :disabled="!valid || !guidance.trim()" @click="decide('reject')">提交意见并重新规划</el-button>
      </template>
    </el-dialog>
  </section>
</template>
