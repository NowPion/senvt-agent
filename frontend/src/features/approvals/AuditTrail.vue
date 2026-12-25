<script setup lang="ts">
import { computed, ref } from 'vue';
import { localTime } from '../../shared/time';
import type { AuditLogRead } from './types';
import { clusterOutcome } from './outcome';

const success = { label: '成功', tone: 'success' };
const failure = { label: '失败', tone: 'danger' };
function outcome(log: AuditLogRead) {
  if (log.execution_state) return clusterOutcome[log.execution_state];
  return log.succeeded ? success : failure;
}

const props = defineProps<{ logs: AuditLogRead[]; loading: boolean; error: string }>();
const term = ref('');
const failedOnly = ref(false);
const visible = computed(() => {
  const query = term.value.trim().toLowerCase();
  return props.logs.filter(log => (!failedOnly.value || outcome(log).tone === 'danger') &&
    [log.target_summary, log.command_summary, log.actor, log.approver, log.action_type, log.ticket_id]
      .some(value => value?.toLowerCase().includes(query)));
});
</script>

<template>
  <section class="panel">
    <div class="panel-head">
      <h2>最近操作 <small class="muted">{{ visible.length }} / {{ logs.length }}</small></h2>
      <div class="tools">
        <el-checkbox v-model="failedOnly">只看失败</el-checkbox>
        <el-input v-model="term" type="search" aria-label="查询审计日志" placeholder="目标、工单或操作人" clearable />
      </div>
    </div>
    <div v-if="!visible.length" class="empty-state">{{ loading ? '获取记录中…' : error ? '暂时无法查看记录' : '没有匹配的操作记录' }}</div>
    <details v-for="entry in visible" :key="entry.id">
      <summary>
        <time :datetime="entry.created_at">{{ localTime(entry.created_at) }}</time>
        <b :class="outcome(entry).tone">{{ outcome(entry).label }}</b>
        <span>{{ entry.target_summary }}</span>
        <span class="mono">{{ entry.command_summary }}</span>
        <span>{{ entry.actor }}</span>
      </summary>
      <div class="details">
        <p>{{ entry.risk_level }} · {{ entry.action_type }} · 审批人 {{ entry.approver || '无' }} <span v-if="entry.ticket_id">· 工单 {{ entry.ticket_id }}</span></p>
        <pre class="code-panel">{{ entry.output || '本次操作未返回输出' }}</pre>
      </div>
    </details>
  </section>
</template>

<style scoped>
.tools { display:flex; align-items:center; gap:16px; min-width:0; max-width:100% }
.tools .el-input { width:230px; max-width:100%; min-width:0 }
summary { display:grid; grid-template-columns:105px minmax(6em, 10em) 1fr 1.5fr minmax(85px, .6fr); align-items:center; gap:12px; padding:13px 18px; font-size:13px; overflow-wrap:anywhere }
summary span:last-child::after { content:' ＋'; color:var(--accent) }
details[open] summary span:last-child::after { content:' −' }
summary:hover { background:var(--canvas) }
summary b { color:var(--success) }
summary time, p { color:var(--muted) }
summary .danger { color:var(--danger) }
summary .warning { color:var(--warning) }
details + details { border-top:1px solid var(--line) }
.details { padding:0 18px 16px; overflow-wrap:anywhere }
.details p { font-size:13px; margin-bottom:8px }
@media (max-width:767px) {
  .tools { width:100%; flex-wrap:wrap; gap:8px 12px }
  .tools .el-input { flex:1 1 204px }
  summary { grid-template-columns:auto 1fr; gap:6px }
  summary span { grid-column:1/-1 }
}
</style>
