<script setup lang="ts">
import { computed } from 'vue';
import { formatDuration, toolLabel } from '../incidents/labels';
import { stages, states, type LiveReply } from './replyStream';

const props = defineProps<{ reply: LiveReply }>();
const status = computed(() => {
  if (props.reply.stage) return stages[props.reply.stage];
  if (props.reply.text) return '正在生成回复';
  for (const tool of props.reply.tools.values()) if (tool.status === 'running') return '正在调用工具';
  return props.reply.tools.size ? '正在整理结果' : '正在等待回复';
});
</script>

<template>
  <div class="live-reply min-w-0 space-y-2">
    <div class="muted flex items-center gap-2 text-xs" role="status">
      <strong>运维助手</strong><span class="pulse" aria-hidden="true"></span>{{ status }}…
    </div>
    <ol v-if="reply.tools.size" aria-label="实时工具调用" aria-live="polite" class="calls">
      <li v-for="call in reply.tools.values()" :key="call.id" :data-state="call.status">
        <span class="tool">
          <span v-if="call.role" class="muted">{{ call.role }} · </span>
          <span v-if="toolLabel(call.name) !== call.name" class="tool-label">{{ toolLabel(call.name) }}</span>
          <code class="muted">{{ call.name }}</code>
        </span>
        <span class="outcome">{{ states[call.status] }}</span>
        <span v-if="call.duration_ms" class="muted duration">{{ formatDuration(call.duration_ms) }}</span>
      </li>
    </ol>
    <p v-if="reply.text" class="preview" aria-label="生成中的回复">{{ reply.text }}</p>
  </div>
</template>

<style scoped>
.pulse { width:7px; height:7px; border-radius:50%; background:var(--accent) }
@media (prefers-reduced-motion:no-preference) {
  .pulse { animation:pulse 1.4s ease-in-out infinite }
  @keyframes pulse { 50% { opacity:.35 } }
}
.calls { border-inline-start:2px solid var(--line); padding-inline-start:12px; font-size:.8125rem }
.calls li { display:flex; flex-wrap:wrap; align-items:baseline; gap:4px 10px; padding-block:4px }
.tool { flex:1 1 11rem; overflow-wrap:anywhere; min-width:0 }
.tool-label { margin-inline-end:.55rem }
.tool code, .duration { font-size:.75rem; font-variant-numeric:tabular-nums }
.outcome { color:var(--muted); font-weight:550 }
[data-state='running'] .outcome { color:var(--accent) }
[data-state='failed'] .outcome { color:var(--danger) }
[data-state='blocked'] .outcome { color:var(--warning) }
[data-state='succeeded'] .outcome { color:var(--success) }
.preview { width:fit-content; max-width:100%; overflow-wrap:anywhere; white-space:pre-wrap; padding:12px 16px; background:var(--soft); border-radius:20px 20px 20px 5px; line-height:1.68 }
</style>
