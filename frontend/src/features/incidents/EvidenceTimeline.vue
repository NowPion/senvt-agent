<script setup lang="ts">
import { computed, ref } from 'vue';
import { localTime, toolLabel, formatDuration, roleNames } from './labels';
import type { TraceRead } from './types';

const props = defineProps<{ traces: TraceRead[] }>();
const selected = ref('');
const all = ref(false);
const index = computed(() => Math.max(0, props.traces.findIndex((trace) => trace.id === selected.value)));
const current = computed(() => props.traces[index.value]);
const groups = computed(() => {
  const byRole = new Map<string, number[]>();
  props.traces.forEach(({ agent_role }, step) => {
    const group = byRole.get(agent_role);
    if (group) group.push(step);
    else byRole.set(agent_role, [step]);
  });
  return byRole;
});
</script>

<template>
  <section class="panel">
    <div class="panel-head flex-wrap gap-2">
      <h2>证据时间线 <span class="muted text-sm font-normal">{{ traces.length }} 步</span></h2>
      <div class="segmented" role="group" aria-label="时间线视图">
        <button class="segmented-btn" :class="{ 'is-active': !all }" :aria-pressed="!all" @click="all = false">分步详情</button>
        <button class="segmented-btn" :class="{ 'is-active': all }" :aria-pressed="all" @click="all = true">平铺全部</button>
      </div>
    </div>
    <div v-if="!traces.length" class="empty-state">暂无诊断步骤</div>
    <ol v-else class="timeline max-h-80 overflow-y-auto p-4">
      <li v-for="(trace, step) in traces" :key="trace.id">
        <button class="w-full py-2 text-left" :aria-current="!all && step === index" @click="selected = trace.id; all = false">
          <span class="flex flex-wrap items-baseline gap-x-3 gap-y-1 text-sm">
            <time class="muted mono text-xs">{{ localTime(trace.created_at) }}</time>
            <strong>{{ toolLabel(trace.tool_name) }}</strong>
            <span class="muted">{{ formatDuration(trace.duration_ms) }}</span>
          </span>
          <span class="mt-1 block whitespace-pre-wrap">{{ trace.summary }}</span>
        </button>
        <template v-if="all">
          <p class="muted text-sm">{{ roleNames[trace.agent_role] || trace.agent_role }} · {{ trace.tool_name }}</p>
          <pre v-if="trace.output_preview" class="code-panel my-2">{{ trace.output_preview }}</pre>
        </template>
      </li>
    </ol>
    <div v-if="!all && current" class="grid items-start gap-4 border-t border-[var(--line)] p-4 xl:grid-cols-[32%_minmax(0,1fr)]">
      <div class="max-h-64 space-y-3 overflow-y-auto">
        <div v-for="[role, steps] in groups" :key="role" data-testid="role-trace-group">
          <h3 class="mb-1 text-sm font-semibold">{{ roleNames[role] || role }}</h3>
          <button v-for="step in steps" :key="traces[step].id" data-testid="trace-step-item" class="step" :aria-current="index === step" @click="selected = traces[step].id">
            {{ step + 1 }}. {{ toolLabel(traces[step].tool_name) }}
          </button>
        </div>
      </div>
      <article data-testid="trace-detail-pane" class="min-w-0 space-y-3 rounded-lg bg-[var(--canvas)] p-3">
        <div class="flex flex-wrap items-center justify-between gap-2">
          <strong>步骤 {{ index + 1 }} / {{ traces.length }}</strong>
          <div>
            <el-button :disabled="index === 0" @click="selected = traces[index - 1].id">上一步</el-button>
            <el-button data-testid="btn-next-trace" :disabled="index >= traces.length - 1" @click="selected = traces[index + 1].id">下一步</el-button>
          </div>
        </div>
        <p>{{ roleNames[current.agent_role] || current.agent_role }} · {{ toolLabel(current.tool_name) }}</p>
        <p class="muted text-sm">{{ localTime(current.created_at) }} · {{ formatDuration(current.duration_ms) }} · <span class="mono">{{ current.tool_name }}</span></p>
        <p class="whitespace-pre-wrap">{{ current.summary }}</p>
        <pre v-if="current.output_preview" class="code-panel">{{ current.output_preview }}</pre>
      </article>
    </div>
  </section>
</template>

<style scoped>
.timeline li { position: relative; margin-left: 5px; padding-left: 18px; border-left: 1px solid var(--line); }
.timeline li::before { content: ''; position: absolute; left: -5px; top: 14px; width: 9px; height: 9px; border-radius: 50%; background: var(--muted); }
.timeline li:has([aria-current=true])::before { background: var(--accent); }
.step { display: block; width: 100%; padding: 8px; text-align: left; font-size: 14px; border-radius: 8px; }
.step:hover, .step[aria-current=true] { background: var(--soft); color: var(--accent); }
.timeline button:hover strong, .timeline button[aria-current=true] strong { color: var(--accent); }
</style>
