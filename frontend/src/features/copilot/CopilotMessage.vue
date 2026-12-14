<script setup lang="ts">
import { computed, ref } from 'vue';
import { formatDuration, localTime, ticketNames, toolLabel } from '../incidents/labels';
import type { CopilotMessageRead, ProposedTicketRead } from './types';
import AssistantReply from './AssistantReply.vue';

const props = defineProps<{ message: CopilotMessageRead; busy: boolean; deciding: string; now: number }>();
defineEmits<{ decide: [ticket: ProposedTicketRead, approve: boolean] }>();
const expanded = ref(false);
const ticket = computed(() => props.message.proposed_ticket);
const expired = computed(() => ticket.value && Date.parse(ticket.value.expires_at) <= props.now);
const failed = computed(() => props.message.tool_runs.filter((run) => !run.succeeded).length);
</script>

<template>
  <article data-testid="copilot-message" class="min-w-0 space-y-2 [overflow-wrap:anywhere]">
    <div v-if="message.role === 'user'" class="user-message">{{ message.content }}</div>
    <template v-else>
      <div class="muted flex flex-wrap items-center gap-2 text-xs">
        <strong>运维助手</strong><time>{{ localTime(message.created_at) }}</time><span>{{ formatDuration(message.duration_ms) }}</span>
      </div>
      <AssistantReply v-if="message.content" :content="message.content" />
      <div v-if="message.tool_runs.length" class="space-y-2">
        <button data-testid="btn-toggle-tool-runs" class="py-1 text-left text-sm text-[var(--accent)]" :aria-expanded="expanded" @click="expanded = !expanded">
          {{ expanded ? '收起原文' : '查看原始输出' }} · {{ message.tool_runs.length }} 项工具调用
          <strong v-if="failed" class="text-[var(--danger)]">（{{ failed }} 项失败）</strong>
        </button>
        <template v-if="expanded">
          <div v-for="(run, index) in message.tool_runs" :key="index" class="space-y-1 text-sm">
            <p>{{ toolLabel(run.tool_name) }} <span class="muted">{{ run.tool_name }} · {{ formatDuration(run.duration_ms) }}</span>
              <strong :class="{ 'text-[var(--danger)]': !run.succeeded }"> {{ run.succeeded ? '成功' : '失败' }}</strong>
            </p>
            <pre class="code-panel">{{ run.output || '无输出' }}</pre>
          </div>
        </template>
      </div>
      <section v-if="ticket" data-testid="copilot-inline-ticket" class="panel space-y-3 p-4">
        <div class="flex flex-wrap items-center justify-between gap-2">
          <h3 class="font-semibold">L2 · {{ ticket.env.toUpperCase() }} · {{ toolLabel(ticket.action_type) }}</h3>
          <strong :class="{ 'text-[var(--warning)]': ticket.status === 'PENDING' }">{{ ticket.status === 'PENDING' && expired ? '已过期' : ticketNames[ticket.status] }}</strong>
        </div>
        <pre class="code-panel">{{ ticket.display_command }}</pre>
        <p v-if="ticket.rollback_hint" class="muted text-sm">回退建议：{{ ticket.rollback_hint }}</p>
        <template v-if="ticket.status === 'PENDING'">
          <p class="muted text-sm">有效期至 {{ localTime(ticket.expires_at) }}</p>
          <div v-if="!expired" class="flex flex-wrap gap-2">
            <el-button data-testid="btn-copilot-approve" type="primary" :disabled="busy" :loading="deciding === ticket.id" @click="$emit('decide', ticket, true)">批准并立即执行</el-button>
            <el-button :disabled="busy" @click="$emit('decide', ticket, false)">取消执行</el-button>
          </div>
        </template>
        <p v-else-if="ticket.status === 'APPROVED'" :class="{ 'text-[var(--danger)]': ticket.execution_succeeded === false }">
          {{ ticket.execution_succeeded === null ? '暂无执行结果，请刷新对话核对。' : ticket.execution_succeeded ? '动作执行成功，服务状态见复检记录。' : '执行失败' }}
        </p>
        <pre v-if="ticket.execution_output" class="code-panel">{{ ticket.execution_output }}</pre>
      </section>
    </template>
  </article>
</template>
