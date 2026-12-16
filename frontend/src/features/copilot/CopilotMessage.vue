<script setup lang="ts">
import { computed, ref } from 'vue';
import { RouterLink } from 'vue-router';
import { formatDuration, localTime, ticketNames, toolLabel } from '../incidents/labels';
import { memoryLabels, type CopilotMessageRead, type MemorySource, type ProposedTicketRead } from './types';
import AssistantReply from './AssistantReply.vue';

const props = defineProps<{ message: CopilotMessageRead; busy: boolean; deciding: string; now: number; current?: boolean }>();
defineEmits<{
  decide: [ticket: ProposedTicketRead, approve: boolean];
  answer: [text: string];
  remember: [source: MemorySource];
  reference: [id: string];
}>();
const expanded = ref(false);
const ticket = computed(() => props.message.proposed_ticket);
const expired = computed(() => ticket.value && Date.parse(ticket.value.expires_at) <= props.now);
const failed = computed(() => props.message.tool_runs.filter((run) => !run.succeeded).length);
function stepStatus(role: string) {
  const task = props.message.task;
  if (task?.pending?.includes(role)) return '待复核';
  if (task?.verified_roles) return task.verified_roles.includes(role) ? '已取证' : '未核实';
  // Earlier servers only returned raw calls. Do not treat pending work as current evidence.
  if (task?.pending?.length) return '未核实';
  const observations = task?.observations.filter(item => item.role === role) ?? [];
  const latest = observations.filter(item => item.attempt === observations.at(-1)?.attempt);
  return latest.length > 0 && latest.every(item => item.succeeded) &&
    (role !== 'logs' || latest.some(item => item.tool_name !== 'docker_ps_inspect')) ? '已取证' : '未核实';
}
</script>

<template>
  <article data-testid="copilot-message" class="min-w-0 space-y-2 [overflow-wrap:anywhere]">
    <details v-if="message.task" class="panel p-3 text-sm" :open="message.task.status !== 'completed'">
      <summary class="cursor-pointer font-medium">排查计划 · {{ { running: '进行中', partial: '部分完成', completed: '已完成', paused: '已暂停', cancelled: '已取消' }[message.task.status] }}
        <span v-if="message.task.revisions?.length" class="muted"> · 已调整 {{ message.task.revisions.length }} 轮</span>
      </summary>
      <ol class="mt-2 space-y-1">
        <li v-for="(step, index) in message.task.steps" :key="step.role">
          {{ index + 1 }}. {{ step.objective }}
          <span class="muted"> · {{ stepStatus(step.role) }}</span>
        </li>
      </ol>
    </details>
    <div v-if="message.role === 'user'" class="user-message">{{ message.content }}</div>
    <template v-else>
      <div class="muted flex flex-wrap items-center gap-2 text-xs">
        <strong>运维助手</strong><time>{{ localTime(message.created_at) }}</time><span>{{ formatDuration(message.duration_ms) }}</span>
      </div>
      <p v-if="message.clarification" class="font-medium">{{ message.content }}</p>
      <AssistantReply v-else-if="message.content" :content="message.content" />
      <div v-if="message.clarification && current" class="space-y-2">
        <p class="muted text-sm">请在下方补充信息，也可以直接选择。无需提供凭据。</p>
        <div class="flex flex-wrap gap-2">
          <el-button v-for="option in message.clarification.options" :key="option" type="primary" plain
            :disabled="busy" @click="$emit('answer', option)">{{ option }}</el-button>
          <el-button :disabled="busy" @click="$emit('answer', '取消')">取消本次</el-button>
        </div>
      </div>
      <p v-if="!message.query_results?.length && message.tool_runs.some(run => run.succeeded && run.tool_name === 'database_query_rows')"
        class="muted text-sm">历史对话只保存查询摘要，行明细仅在查询时显示。如需查看当前数据，请选中原数据库后重新查询。</p>
      <section v-for="(result, index) in message.query_results" :key="index" class="min-w-0 space-y-1 text-sm">
        <div class="flex flex-wrap items-baseline gap-x-3 gap-y-1">
          <strong>{{ result.source }} · {{ result.schema_name ? `${result.schema_name}.` : '' }}{{ result.table }}</strong>
          <code v-if="result.filter_label" class="text-[var(--accent)]">{{ result.filter_label }}</code>
          <span v-if="result.order" class="muted">按 {{ result.order }} {{ result.descending ? '降序' : '升序' }}</span>
          <span v-if="result.more" class="muted">还有更多记录</span>
          <span v-if="result.truncated" class="text-[var(--warning)]">结果已截断</span>
        </div>
        <div class="query-scroll" role="region" tabindex="0" :aria-label="`${result.source} ${result.table} 查询明细`">
          <table>
            <thead><tr><th v-for="(column, i) in result.columns" :key="i" scope="col">{{ column }}</th></tr></thead>
            <tbody>
              <tr v-for="(row, r) in result.rows" :key="r">
                <td v-for="(cell, c) in row" :key="c"><span v-if="cell === null" class="muted italic">NULL</span><template v-else>{{ cell }}</template></td>
              </tr>
              <tr v-if="!result.rows.length"><td :colspan="result.columns.length || 1" class="muted">暂无记录</td></tr>
            </tbody>
          </table>
        </div>
      </section>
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
      <div v-if="message.memory_target || message.memory_refs?.length" class="memory-actions flex flex-wrap items-center gap-x-4 text-xs">
        <button v-if="message.memory_target" type="button" aria-label="纠正 / 记住" aria-haspopup="dialog" :disabled="busy"
          @click="$emit('remember', { sessionId: message.session_id, messageId: message.id, target: message.memory_target })">纠正 / 记住</button>
        <div v-if="message.memory_refs?.length" role="group" aria-label="本轮历史参考" class="muted flex min-w-0 flex-wrap items-center gap-x-3">
          <span>本轮历史参考（非实时证据）</span>
          <template v-for="item in message.memory_refs" :key="`${item.kind}:${item.id}`">
            <RouterLink v-if="item.kind === 'review'" :to="{ path: '/automation', query: { kind: 'incident', reviewId: item.id } }">
              故障复盘 · {{ item.topic }}
            </RouterLink>
            <button v-else type="button" aria-haspopup="dialog"
              :aria-label="`管理记忆 ${memoryLabels[item.kind]} ${item.topic}`" @click="$emit('reference', item.id)">
              {{ memoryLabels[item.kind] }} · {{ item.topic }}
            </button>
          </template>
        </div>
      </div>
    </template>
  </article>
</template>

<style scoped>
.memory-actions :is(button, a) { min-height:28px; color:var(--accent); text-align:left; overflow-wrap:anywhere; align-content:center }
.memory-actions :is(button, a):hover { text-decoration:underline }
.memory-actions button:disabled { color:var(--muted) }
@media (max-width:767px), (pointer:coarse) { .memory-actions :is(button, a) { min-height:44px } }
.query-scroll { max-width:100%; overflow-x:auto; overscroll-behavior-x:contain; border:1px solid var(--line); border-radius:var(--control-radius) }
.query-scroll:focus-visible { outline-offset:-3px }
table { min-width:100%; border-collapse:collapse; text-align:left }
th, td { min-width:6em; max-width:28em; padding:8px 12px; vertical-align:top; overflow-wrap:anywhere; white-space:pre-wrap }
th { background:var(--soft); font-weight:620 }
td { border-top:1px solid var(--line) }
</style>
