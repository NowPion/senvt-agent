<script setup lang="ts">
import { computed, ref } from 'vue';
import AppIcon from '../../shared/AppIcon.vue';
import { localTime } from '../../shared/time';
import {
  batchLabels, comparison, downloadReport, isProblem, metricText, problemCount,
  resultTypes, statusLabels, statusText, thresholdText,
} from './report';
import type { InspectionItem, InspectionReport, InspectionRequest } from './types';

const props = defineProps<{ report: InspectionReport; busy: boolean; blocked: boolean }>();
const emit = defineEmits<{ start: [request: InspectionRequest] }>();
const filter = ref<'all' | 'problem' | 'changed'>('all');
const interrupted = computed(() => props.report.status === 'interrupted');
const changed = (item: InspectionItem) => item.status !== 'pending' && item.previous_status && item.previous_status !== item.status;
const retryable = computed(() => props.report.items.filter((item) => isProblem(item) || (interrupted.value && item.status === 'pending')));
const changes = computed(() => props.report.items.filter(changed));
const rows = computed(() => {
  if (filter.value === 'changed') return changes.value;
  if (filter.value === 'problem') return props.report.items.filter(isProblem);
  return props.report.items;
});
const remaining = computed(() => props.report.total - props.report.completed);

function repeat(items: InspectionItem[]) {
  const host_ids: string[] = [];
  const app_ids: string[] = [];
  for (const item of items) (item.kind === 'host' ? host_ids : app_ids).push(item.target_id);
  emit('start', { host_ids, app_ids, thresholds: props.report.thresholds });
}

function targetQuery(item: InspectionItem) {
  return item.kind === 'host' ? { hostId: item.target_id } : { appId: item.target_id };
}

function diagnosis(item: InspectionItem) {
  const summary = item.summary.replace(/\s+/g, ' ').replace(/^(.{140}).+$/u, '$1…');
  const prompt = `请排查巡检${statusText(item, interrupted.value)}：${summary}`;
  return { path: '/workbench', query: { mode: 'incidents', new: '1', ...targetQuery(item), prompt } };
}
</script>

<template>
  <section class="panel" aria-label="巡检报告">
    <div class="panel-head">
      <h2>巡检报告 <span class="muted ml-1 text-sm font-normal">{{ localTime(report.created_at) }} · #{{ report.id.slice(-6) }}</span></h2>
      <div class="flex flex-wrap items-center gap-3">
        <RouterLink v-if="report.status !== 'running'" :to="{ path: '/automation', query: { runId: report.id } }">AI 分析</RouterLink>
        <RouterLink :to="{ path: '/schedules', query: { runId: report.id } }">设为定时任务</RouterLink>
        <el-button @click="downloadReport(report)"><AppIcon name="logs" />下载 Markdown</el-button>
      </div>
    </div>
    <div class="space-y-3 p-4 sm:p-5">
      <div role="status" aria-atomic="true" class="flex flex-wrap items-baseline justify-between gap-2">
        <strong :class="{ 'text-[var(--warning)]': interrupted }">{{ batchLabels[report.status] }} · 已处理 {{ report.completed }}/{{ report.total }}</strong>
        <span v-if="report.finished_at" class="muted text-sm">结束于 {{ localTime(report.finished_at) }}</span>
        <span v-else-if="report.status === 'running'" class="muted text-sm">离开页面后仍会继续</span>
      </div>
      <div class="breakdown" aria-hidden="true">
        <span v-for="key in resultTypes" :key="key" :class="key" :style="{ flexGrow: report.counts[key] }" />
        <span class="pending" :style="{ flexGrow: remaining }" />
      </div>
      <div class="flex flex-wrap gap-x-4 gap-y-2 text-sm">
        <span v-for="key in resultTypes" :key="key" :class="report.counts[key] ? key : 'muted'">
          {{ statusLabels[key] }} <strong>{{ report.counts[key] }}</strong>
        </span>
        <span v-if="remaining" class="pending">{{ interrupted ? '未执行' : '待检查' }} <strong>{{ remaining }}</strong></span>
      </div>
      <p v-if="interrupted || report.counts.skipped || report.counts.unknown" class="notice">
        <span v-if="interrupted">本批巡检已中断，未执行的目标可一起重试。</span>
        覆盖不完整。未知表示未能确认状态，已跳过表示未检查，请查看各项原因。
      </p>
      <p class="muted text-[13px]">{{ thresholdText(report.thresholds) }}</p>
      <div v-if="report.status !== 'running'" class="flex flex-wrap items-center gap-2">
        <el-button :disabled="busy || blocked" @click="repeat(report.items)">
          <AppIcon name="refresh" />再次巡检全部（{{ report.total }}）
        </el-button>
        <el-button v-if="retryable.length" type="primary" :disabled="busy || blocked" @click="repeat(retryable)">
          重试问题{{ interrupted && remaining ? '及未执行项' : '项' }}（{{ retryable.length }}）
        </el-button>
        <span class="muted text-[13px]">沿用本批阈值</span>
      </div>
      <div class="segmented" role="group" aria-label="筛选巡检结果">
        <button class="segmented-btn" :aria-pressed="filter === 'all'" :class="{ 'is-active': filter === 'all' }" @click="filter = 'all'">全部 {{ report.total }}</button>
        <button class="segmented-btn" :aria-pressed="filter === 'problem'" :class="{ 'is-active': filter === 'problem' }" @click="filter = 'problem'">只看问题 {{ problemCount(report) }}</button>
        <button class="segmented-btn" :aria-pressed="filter === 'changed'" :class="{ 'is-active': filter === 'changed' }" @click="filter = 'changed'">有变化 {{ changes.length }}</button>
      </div>
      <p v-if="filter === 'problem'" class="muted text-[13px]">仅显示严重、警告和未知。排查链接只会预填摘要，需手动发送。</p>
    </div>
    <ul aria-label="巡检结果">
      <li v-for="item in rows" :key="`${item.kind}:${item.target_id}`" class="result">
        <div class="flex flex-wrap items-center gap-x-3 gap-y-1">
          <span class="badge" :class="item.status">{{ statusText(item, interrupted) }}</span>
          <router-link v-if="item.env" :to="{ path: item.kind === 'host' ? '/hosts' : '/apps', query: targetQuery(item) }" class="font-semibold">
            <AppIcon :name="item.kind === 'host' ? 'hosts' : 'apps'" />{{ item.name }}
          </router-link>
          <strong v-else>{{ item.name }}</strong>
          <span class="muted text-[13px]">{{ item.kind === 'host' ? '主机' : '应用' }} {{ item.env?.toUpperCase() }}</span>
          <router-link v-if="isProblem(item) && item.env" :to="diagnosis(item)" class="ml-auto text-sm" :aria-label="`预填 ${item.name} 的排查摘要，不自动发送`">
            预填排查
          </router-link>
        </div>
        <p v-if="item.status !== 'pending' && item.summary" class="text-sm">{{ item.summary }}</p>
        <p v-if="Object.keys(item.metrics).length" class="text-sm">{{ metricText(item) }}</p>
        <p class="muted flex flex-wrap gap-x-3 text-[13px]">
          <span :class="{ 'font-semibold text-[var(--ink)]': changed(item) }">{{ comparison(item) }}</span>
          <span v-if="item.checked_at">本次 {{ localTime(item.checked_at) }}</span>
          <span v-if="item.duration_ms != null">{{ item.duration_ms }} ms</span>
        </p>
      </li>
      <li v-if="!rows.length" class="empty-state">当前筛选下没有结果。</li>
    </ul>
  </section>
</template>

<style scoped>
.breakdown { display:flex; height:9px; overflow:hidden; border-radius:99px }
.breakdown span { background:currentColor }
.critical { color:var(--danger); --tint:var(--danger-soft) }
.warning { color:var(--warning); --tint:var(--warning-soft) }
.unknown { color:var(--accent); --tint:var(--selection) }
.ok { color:var(--success); --tint:var(--success-soft) }
.skipped, .pending { color:var(--muted); --tint:var(--fill) }
.breakdown .pending { background:var(--fill) }
.notice { color:var(--warning); background:var(--warning-soft); border-radius:var(--control-radius); padding:10px 12px; font-size:.875rem }
.result { padding:14px 20px; border-top:1px solid var(--line); overflow-wrap:anywhere }
.result p { margin-top:5px }
.result a { display:inline-flex; gap:6px; align-items:center; min-height:30px; color:var(--accent) }
.result a:hover { text-decoration:underline }
.result a .app-icon { flex:none }
.badge { font-size:.8125rem; border-radius:8px; padding:3px 8px; background:var(--tint); font-weight:600 }
@media (max-width:767px), (pointer:coarse) {
  .result { padding:10px 16px }
  .result a { min-height:44px }
  .segmented-btn { padding-inline:8px }
}
</style>
