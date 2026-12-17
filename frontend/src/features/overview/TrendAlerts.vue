<script setup lang="ts">
import { computed, ref, watch } from 'vue';
import AppIcon from '../../shared/AppIcon.vue';
import { localTime } from '../../shared/time';
import type { OverviewTrendAlert } from './trends';

const props = defineProps<{ alerts: OverviewTrendAlert[]; rules: string[]; env?: string }>();
const open = ref(false);
const visible = computed(() => {
  const unique = new Map<string, OverviewTrendAlert>();
  for (const alert of props.alerts) {
    if (props.env && props.env !== alert.env) continue;
    const key = `${alert.target_id}:${alert.metric}`;
    if (!unique.has(key)) unique.set(key, alert);
  }
  return [...unique.values()];
});
watch(visible, items => { if (!items.length) open.value = false; });

function draft(alert: OverviewTrendAlert) {
  const prompt = `请根据巡检趋势给出只读排查建议，列出需要人工核实的证据。${alert.summary}`;
  return { name: 'workbench', query: { mode: 'copilot', new: '1', hostId: alert.target_id, prompt } };
}
</script>

<template>
  <button v-if="visible.length" type="button" class="trend-trigger" aria-haspopup="dialog"
    :aria-expanded="open" :title="`查看 ${visible.length} 项巡检提前预警`" @click="open = true">
    <span><AppIcon name="chart" />巡检预警 <b>{{ visible.length }}</b></span>
  </button>
  <el-dialog v-model="open" title="巡检提前预警" width="660px" top="7vh" append-to-body destroy-on-close>
    <div class="trend-content">
      <details class="rules">
        <summary>预警规则 · 仅依据已有记录</summary>
        <p v-for="rule in rules" :key="rule">{{ rule }}</p>
      </details>
      <article v-for="alert in visible" :key="alert.id" data-trend-alert>
        <header>
          <h3>{{ alert.name }}</h3><span class="environment">{{ alert.env.toUpperCase() }}</span>
          <strong>{{ alert.kind === 'collection_failure' ? '连续采集失败' : `${alert.metric_label}趋势预警` }}</strong>
        </header>
        <div class="evidence">
          <b v-if="alert.kind === 'rising_metric'">{{ alert.points.map(p => `${p.value}%`).join(' → ') }}</b>
          <b v-else>连续 {{ alert.points.length }} 次失败</b>
          <span>阈值 {{ alert.threshold }}{{ alert.unit }}</span>
        </div>
        <ol aria-label="最近三次巡检记录">
          <li v-for="point in alert.points" :key="point.checked_at">
            <time :datetime="point.checked_at">{{ localTime(point.checked_at) }}</time>
            {{ point.summary }}
          </li>
        </ol>
        <p>{{ alert.summary }}</p>
        <p class="advice"><strong>建议</strong> {{ alert.recommendation }}</p>
        <footer>
          <RouterLink :to="{ name: 'inspections', query: { runId: alert.latest_report_id } }">
            <AppIcon name="inspections" />最近巡检报告
          </RouterLink>
          <RouterLink :to="draft(alert)"><AppIcon name="copilot" />运维助手</RouterLink>
          <small>仅预填草稿，不会自动发送</small>
        </footer>
      </article>
    </div>
  </el-dialog>
</template>

<style scoped>
.trend-trigger, .trend-trigger span, header, .evidence, footer, footer a { display:flex; align-items:center; gap:6px }
.trend-trigger { min-height:44px; color:var(--warning); font-size:.875rem; font-weight:600; white-space:nowrap }
.trend-trigger span { background:var(--warning-soft); border-radius:99px; padding:5px 10px }
.trend-trigger .app-icon { font-size:1.125rem }
.trend-trigger:hover span { box-shadow:inset 0 0 0 1px var(--warning) }
.trend-content { max-height:68dvh; overflow:auto; overscroll-behavior:contain; padding:3px; margin:-3px; font-size:.875rem; color:var(--ink); overflow-wrap:anywhere }
.rules { color:var(--muted); padding-bottom:12px }
.rules summary, footer a { color:var(--accent); font-weight:550 }
article { border-top:1px solid var(--line); padding-block:16px 10px }
header, .evidence, footer { flex-wrap:wrap; gap:4px 10px }
h3 { font-weight:650; font-size:1rem }
.environment, time, small { color:var(--muted); font-size:.8125rem }
header strong { margin-left:auto; color:var(--warning); font-weight:600 }
.evidence { margin-top:12px; justify-content:space-between; color:var(--warning) }
.evidence b { font-size:1.0625rem; font-weight:650 }
ol { display:grid; grid-template-columns:repeat(3,minmax(0,1fr)); margin-block:8px 12px; background:var(--soft); border-radius:var(--control-radius); padding-block:9px }
li { text-align:center; font-weight:550 }
li + li { border-left:1px solid var(--line) }
time { display:block; font-weight:400 }
p { margin-top:6px; line-height:1.6 }
.advice { color:var(--muted) }
.advice strong { color:var(--ink); font-weight:600 }
footer { margin-top:8px; column-gap:16px }
footer a { min-height:36px }
footer a:hover { text-decoration:underline }
@media (max-width:767px), (pointer:coarse) {
  footer a { min-height:44px }
  time { font-size:.75rem }
}
</style>
