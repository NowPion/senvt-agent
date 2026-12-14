<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, shallowRef, watch } from 'vue';
import { useRoute, useRouter } from 'vue-router';
import { api } from '../app/api';
import InspectionSetup from '../features/inspections/InspectionSetup.vue';
import InspectionReportPanel from '../features/inspections/InspectionReportPanel.vue';
import { batchLabels, problemCount } from '../features/inspections/report';
import type { InspectionReport, InspectionRequest, InspectionSummary } from '../features/inspections/types';
import AppIcon from '../shared/AppIcon.vue';
import { ApiError } from '../shared/api/http';
import { localTime } from '../shared/time';

const route = useRoute();
const router = useRouter();
const runId = computed(() => typeof route.query.runId === 'string' ? route.query.runId : '');
const history = shallowRef<InspectionSummary[]>([]);
const historyLoading = ref(false);
const historyError = ref('');
const historyPanel = ref<HTMLElement>();
const historyCollapsed = ref(false);
const pageTitle = ref<HTMLElement>();
const report = shallowRef<InspectionReport>();
const reportError = ref('');
const refresh = ref(0);
const starting = ref(false);
const startError = ref('');
const conflict = ref(false);
const activeRun = computed(() => history.value.find((run) => run.status === 'running'));
let created: InspectionReport | undefined;
let historyRequest: AbortController | undefined;
let mounted = true;

function openReport(id?: string) {
  if (id && id === runId.value) {
    refresh.value++;
    return;
  }
  return router.push({ path: '/inspections', query: { ...route.query, runId: id } });
}

function remember(result: InspectionReport, newest = false) {
  const index = history.value.findIndex((run) => run.id === result.id);
  if (index === -1 && !newest) return;
  const { items, ...summary } = result;
  if (index === -1) history.value = [summary, ...history.value.slice(0, 29)];
  else {
    const next = history.value.slice();
    next[index] = summary;
    history.value = next;
  }
}

async function loadHistory() {
  historyRequest?.abort();
  const controller = historyRequest = new AbortController();
  historyLoading.value = true;
  historyError.value = '';
  try {
    const data = await api.listInspections(controller.signal);
    if (controller.signal.aborted) return;
    history.value = data;
    // A list request may have started before the latest detail poll finished.
    if (report.value) {
      const current = report.value;
      const listed = data.find((run) => run.id === current.id);
      if (listed?.status === 'running' && (current.status !== 'running' || listed.completed < current.completed)) remember(current);
    }
  } catch (error) {
    if (!controller.signal.aborted) historyError.value = error instanceof Error ? error.message : '请求失败';
  } finally {
    if (!controller.signal.aborted) historyLoading.value = false;
  }
}

// Keep the active-batch banner up to date while inspecting an older report or selecting targets.
watch([activeRun, runId, historyLoading, historyError], ([active, id, loading, error], _, onCleanup) => {
  if (!active || active.id === id || loading || error) return;
  const timer = window.setTimeout(loadHistory, 1800);
  onCleanup(() => window.clearTimeout(timer));
});

watch(runId, () => pageTitle.value?.focus(), { flush: 'post' });

watch([runId, refresh], ([id], _, onCleanup) => {
  startError.value = '';
  conflict.value = false;
  reportError.value = '';
  if (report.value?.id !== id) report.value = undefined;
  if (!id) return;
  const controller = new AbortController();
  let timer: number | undefined;
  onCleanup(() => {
    controller.abort();
    window.clearTimeout(timer);
  });
  async function readReport() {
    try {
      const result = created?.id === id ? created : await api.getInspection(id, controller.signal);
      if (controller.signal.aborted) return;
      if (result.id !== id) throw new Error('报告与所选批次不符，请重新加载。');
      created = undefined;
      report.value = result;
      remember(result);
      if (result.status === 'running') timer = window.setTimeout(readReport, 1800);
    } catch (error) {
      if (!controller.signal.aborted) reportError.value = error instanceof Error ? error.message : '请求失败';
    }
  }
  void readReport();
}, { immediate: true });

async function start(request: InspectionRequest) {
  if (starting.value || activeRun.value || report.value?.status === 'running') return;
  const origin = route.fullPath;
  starting.value = true;
  startError.value = '';
  conflict.value = false;
  try {
    const result = await api.startInspection(request);
    if (!mounted) return;
    historyRequest?.abort();
    historyLoading.value = false;
    remember(result, true);
    if (historyError.value || history.value.length === 1) void loadHistory();
    if (route.fullPath === origin) {
      created = result;
      await openReport(result.id);
      created = undefined;
    }
  } catch (error) {
    if (!mounted || route.fullPath !== origin) return;
    conflict.value = error instanceof ApiError && error.status === 409;
    startError.value = conflict.value ? '已有巡检正在进行，请查看最新报告。'
      : error instanceof Error ? error.message : '提交失败，请先刷新历史确认是否已创建。';
    void loadHistory();
  } finally {
    starting.value = false;
  }
}

async function openLatest() {
  if (historyError.value || !history.value.length) await loadHistory();
  if (!historyError.value && history.value.length) void openReport(history.value[0].id);
}

onMounted(loadHistory);
onBeforeUnmount(() => {
  mounted = false;
  historyRequest?.abort();
});
</script>

<template>
  <div class="space-y-4">
    <header class="page-head">
      <div>
        <h1 ref="pageTitle" tabindex="-1">巡检中心</h1>
        <p>手动检查主机资源、容器和应用健康状态，对比上次结果。</p>
      </div>
      <div class="flex flex-wrap">
        <el-button class="history-shortcut" @click="historyPanel?.focus()"><AppIcon name="history" />历史报告</el-button>
        <el-button v-if="runId" class="history-toggle" aria-controls="inspection-history" :aria-expanded="!historyCollapsed"
                   @click="historyCollapsed = !historyCollapsed"><AppIcon name="history" />{{ historyCollapsed ? '展开历史' : '收起历史' }}</el-button>
        <el-button v-if="runId" :disabled="starting" @click="openReport()"><AppIcon name="plus" />新建巡检</el-button>
      </div>
    </header>
    <div v-if="startError" role="alert" class="panel feedback">
      {{ startError }}
      <el-button v-if="conflict" :loading="historyLoading" @click="openLatest">查看最新报告</el-button>
    </div>
    <div v-else-if="activeRun && activeRun.id !== runId" class="panel feedback" role="status">
      已有巡检正在进行，已处理 {{ activeRun.completed }}/{{ activeRun.total }}。完成后可发起下一批。
      <el-button @click="openReport(activeRun.id)">查看进度</el-button>
    </div>
    <p v-if="starting" role="status" class="muted text-sm">正在提交巡检…</p>
    <div class="inspection-layout" :class="{ 'setup-layout': !runId, 'report-wide': runId && historyCollapsed }">
      <InspectionSetup v-if="!runId" :busy="starting" :blocked="!!activeRun" @start="start" />
      <div v-else class="min-w-0 space-y-4">
        <div v-if="reportError" class="panel feedback" role="alert">
          {{ report ? '更新失败，当前显示上次结果' : '报告加载失败' }} · {{ reportError }}
          <el-button @click="refresh++">重新加载报告</el-button>
        </div>
        <InspectionReportPanel
          v-if="report" :key="report.id" :report="report" :busy="starting" :blocked="!!activeRun" @start="start"
        />
        <div v-else-if="!reportError" role="status" class="panel empty-state">正在加载巡检报告…</div>
      </div>
      <section id="inspection-history" ref="historyPanel" tabindex="-1" class="panel history" aria-label="历史报告">
        <div class="panel-head">
          <h2>历史报告</h2>
          <el-button :loading="historyLoading" :disabled="starting" @click="loadHistory"><AppIcon name="refresh" />刷新</el-button>
        </div>
        <p class="muted px-4 pt-3 text-[13px]">保留最近 30 批，点击查看详情。</p>
        <p v-if="historyError" class="feedback" role="alert">历史加载失败 · {{ historyError }}</p>
        <div v-if="history.length" class="history-list">
          <button
            v-for="run in history" :key="run.id" :aria-current="run.id === runId ? 'true' : undefined"
            class="history-row" :disabled="starting" @click="openReport(run.id)"
          >
            <span class="flex flex-wrap items-center justify-between gap-1">
              <strong>{{ localTime(run.created_at) }}</strong><span>{{ batchLabels[run.status] }}</span>
            </span>
            <span class="muted mt-1 flex flex-wrap gap-x-3 text-[13px]">
              <span class="mono">#{{ run.id.slice(-6) }}</span>
              <span>已处理 {{ run.completed }}/{{ run.total }}</span>
              <span :class="{ 'text-[var(--danger)]': problemCount(run) }">问题 {{ problemCount(run) }}</span>
              <span v-if="run.counts.skipped">跳过 {{ run.counts.skipped }}</span>
            </span>
          </button>
        </div>
        <div v-else-if="!historyError" role="status" class="empty-state">{{ historyLoading ? '正在加载历史…' : '完成首次巡检后，可在这里回看和重试。' }}</div>
      </section>
    </div>
  </div>
</template>

<style scoped>
.inspection-layout { display:grid; align-items:start; gap:16px; grid-template-columns:minmax(0,1fr) minmax(284px,28%) }
.setup-layout { grid-template-areas:'targets history' 'targets thresholds' 'actions actions'; grid-template-rows:auto 1fr auto }
.setup-layout .history { grid-area:history }
.history .empty-state { padding:18px 16px }
.feedback { display:flex; align-items:center; justify-content:space-between; flex-wrap:wrap; gap:10px; padding:14px 18px; color:var(--warning); font-size:.875rem; overflow-wrap:anywhere }
.history-list { max-height:min(65vh,46rem); overflow:auto; padding:8px }
.history-row { display:block; width:100%; padding:12px; border-radius:var(--control-radius); font-size:.875rem; text-align:left }
.history-row:hover { background:var(--soft) }
.history-row[aria-current] { background:var(--selection); color:var(--accent) }
.history-row:focus-visible { outline-offset:-3px }
@media (min-width:1100px) {
  .history-shortcut, .report-wide .history { display:none }
  .report-wide { grid-template-columns:minmax(0,1fr) }
  .setup-layout .history-list { max-height:min(24dvh,13rem) }
}
@media (max-width:1099px) {
  .history-toggle { display:none }
  .inspection-layout { grid-template-columns:minmax(0,1fr) }
  .setup-layout { grid-template-areas:'targets' 'thresholds' 'actions' 'history'; grid-template-rows:auto }
}
</style>
