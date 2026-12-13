<script setup lang="ts">
import { computed, ref } from 'vue';
import type { MonitorHistory } from './api';
import { metrics, plot, reading, timestamp } from './metrics';

const props = defineProps<{ history: MonitorHistory }>();
const points = computed(() => props.history.points);
const pinned = ref<{ at: string; index: number }>();
const chart = ref<HTMLElement>();
const start = computed(() => Date.parse(props.history.start_at));
const span = computed(() => Date.parse(props.history.end_at) - start.value);
const times = computed(() => points.value.map(point => (Date.parse(point.sampled_at) - start.value) * 1000 / span.value));
const series = computed(() => {
  const maxGap = props.history.interval_seconds * 1.5 * 1_000_000 / span.value;
  return metrics.map(metric => ({ ...metric, ...plot(points.value, times.value, metric.key, maxGap) }));
});
const failures = computed(() => points.value.flatMap((p, i) => p.error ? `M${times.value[i].toFixed(3)} 0v8` : []));
const selected = computed(() => {
  const saved = pinned.value;
  if (!saved) return points.value.length - 1;
  if (points.value[saved.index]?.sampled_at === saved.at) return saved.index;
  const index = points.value.findIndex(point => point.sampled_at === saved.at);
  return index < 0 ? points.value.length - 1 : index;
});
const current = computed(() => points.value[selected.value]);
const detail = computed(() => {
  const p = current.value;
  const text = p.error || metrics.map(m => `${m.label} ${reading(m.key, p[m.key])}`).join('，');
  return `${timestamp(p.sampled_at)}，${text}`;
});
const axis = computed(() => [0, .25, .5, .75, 1].map(fraction => new Date(start.value + span.value * fraction)
  .toLocaleTimeString('zh-CN', { hour: '2-digit', minute: '2-digit', hourCycle: 'h23' })));

function inspect(event: PointerEvent) {
  const box = (event.currentTarget as HTMLElement).getBoundingClientRect();
  const x = (event.clientX - box.left) * 1000 / box.width;
  const offsets = times.value;
  let left = 0;
  let right = offsets.length - 1;
  while (left < right) {
    const mid = (left + right) >> 1;
    if (offsets[mid] < x) left = mid + 1;
    else right = mid;
  }
  const index = left && x - offsets[left - 1] < offsets[left] - x ? left - 1 : left;
  if (index === points.value.length - 1) pinned.value = undefined;
  else if (index !== selected.value) pinned.value = { at: points.value[index].sampled_at, index };
}

function navigate(event: KeyboardEvent) {
  const index = selected.value;
  const last = points.value.length - 1;
  const targets: Record<string, number> = {
    ArrowLeft: index - 1, ArrowDown: index - 1, ArrowUp: index + 1, ArrowRight: index + 1,
    PageDown: index - 10, PageUp: index + 10, Home: 0, End: last, Escape: last,
  };
  if (!(event.key in targets)) return;
  event.preventDefault();
  const next = Math.min(last, Math.max(0, targets[event.key]));
  pinned.value = next === last ? undefined : { at: points.value[next].sampled_at, index: next };
}
</script>

<template>
  <div class="trends">
    <div class="flex flex-wrap items-center justify-between gap-x-4 gap-y-1 text-sm mb-3">
      <div class="flex flex-wrap items-center gap-x-3">
        <strong>{{ selected === points.length - 1 ? '最新采样' : '历史采样' }} {{ timestamp(current.sampled_at) }}</strong>
        <span v-if="current.error" class="text-[var(--danger)]">{{ current.error }}</span>
      </div>
      <span class="muted">{{ points.length }} 次采样，{{ failures.length }} 次失败</span>
    </div>
    <div ref="chart" class="chart" role="slider" tabindex="0" aria-label="按时间查看主机指标"
      aria-describedby="monitor-instructions" :aria-valuemin="1" :aria-valuemax="points.length"
      :aria-valuenow="selected + 1" :aria-valuetext="detail" @keydown="navigate">
      <div v-for="s in series" :key="s.key" class="row" :style="{ '--series': s.color }">
        <div class="legend">
          <span>{{ s.label }}</span>
          <strong>{{ reading(s.key, current[s.key]) }}</strong>
        </div>
        <div class="track" @pointermove="inspect" @pointerdown="inspect" @click="chart?.focus({ preventScroll: true })">
          <svg viewBox="0 0 1000 100" preserveAspectRatio="none" aria-hidden="true">
            <path :d="s.path" vector-effect="non-scaling-stroke" fill="none" stroke="var(--series)" stroke-width="2.5" stroke-linejoin="round" stroke-linecap="round" />
          </svg>
          <span v-if="!s.path" class="missing">暂无读数</span>
          <div class="cursor" :style="{ left: `${times[selected] / 10}%` }">
            <i v-if="current[s.key] !== null" :style="{ bottom: `${100 * Number(current[s.key]) / s.peak}%` }" />
          </div>
        </div>
        <div class="scale muted"><span>{{ reading(s.key, s.peak) }}</span><span>0</span></div>
      </div>
      <div class="timeline muted" aria-hidden="true">
        <svg v-if="failures.length" viewBox="0 0 1000 8" preserveAspectRatio="none" class="absolute -top-3 w-full h-2">
          <path :d="failures.join('')" stroke="var(--danger)" stroke-width="2" vector-effect="non-scaling-stroke" />
        </svg>
        <span v-for="(label, i) in axis" :key="i">{{ label }}</span>
      </div>
    </div>
    <div class="flex flex-wrap items-center justify-between gap-x-4 mt-3 text-sm">
      <p id="monitor-instructions" class="muted">移动指针、轻点图表或按左右方向键查看采样。缺失读数显示为 —，长时间未采集会断线。</p>
      <button type="button" class="min-h-11 font-medium text-[var(--accent)] hover:underline" @click="pinned = undefined">回到最新</button>
    </div>
    <p class="muted text-xs">每核负载取 1 分钟平均值。网络为所有非回环接口的速率之和，包含虚拟接口。</p>
  </div>
</template>

<style scoped>
.trends { padding: 16px 20px 20px; container-type: inline-size }
.chart { --legend: 9rem; --scale: 5.25rem; --spacing: 1rem; border-radius: var(--control-radius) }
.row { display: grid; grid-template-columns: var(--legend) minmax(0, 1fr) var(--scale); gap: var(--spacing); align-items: center; padding-block: 14px; border-top: 1px solid var(--line) }
.legend { display: grid; align-content: center; gap: 3px; font-size: .8125rem; color: var(--muted); overflow-wrap: anywhere }
.legend strong { color: var(--ink); font-size: 1.125rem; letter-spacing: -.02em; line-height: 1.25 }
.track { position: relative; height: 56px; cursor: crosshair; touch-action: pan-y; background: repeating-linear-gradient(90deg, var(--line) 0 1px, transparent 1px 25%), linear-gradient(transparent 49%, var(--line) 50%, transparent 51%); box-shadow: inset 0 -1px var(--line), inset 0 1px var(--line), inset -1px 0 var(--line) }
.track svg { width: 100%; height: 100%; overflow: visible }
.cursor { position: absolute; top: 0; bottom: 0; border-left: 1px dashed var(--muted); pointer-events: none }
.cursor i { position: absolute; left: -1px; width: 9px; height: 9px; transform: translate(-50%, 50%); border-radius: 50%; background: var(--series); box-shadow: 0 0 0 2px var(--surface) }
.scale { display: flex; height: 68px; flex-direction: column; justify-content: space-between; text-align: right; font-size: .75rem; overflow-wrap: anywhere }
.missing { position: absolute; inset: 0; display: grid; place-items: center; color: var(--muted); font-size: .8125rem }
.timeline { position: relative; height: 1rem; margin-inline: calc(var(--legend) + var(--spacing)) calc(var(--scale) + var(--spacing)); display: flex; justify-content: space-between; align-items: center; font-size: .75rem }
.timeline span { width: 0; display: flex; justify-content: center }
@container (max-width: 600px) {
  .chart { --legend: 5.5rem; --scale: 3rem; --spacing: .5rem }
  .legend strong { font-size: .9375rem }
  .timeline span:nth-of-type(even) { display: none }
}
@container (max-width: 340px) {
  .chart { --legend: 4.5rem; --scale: 2.5rem }
  .timeline span:nth-of-type(3) { display: none }
}
@media (max-width: 767px) { .trends { padding-inline: 14px } }
</style>
