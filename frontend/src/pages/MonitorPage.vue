<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, shallowRef, watch } from 'vue';
import { useRoute, useRouter } from 'vue-router';
import { api } from '../app/api';
import type { HostRead } from '../features/assets/types';
import type { MonitorHistory, MonitorHostSummary, MonitorSettings } from '../features/monitor/api';
import { metrics, reading, timestamp } from '../features/monitor/metrics';
import MonitorTrends from '../features/monitor/MonitorTrends.vue';

const route = useRoute();
const router = useRouter();
const hosts = shallowRef<HostRead[]>([]);
const loadingHosts = ref(true);
const hostsError = ref('');
const overview = shallowRef<MonitorHostSummary[]>([]);
const overviewError = ref('');
const dashboardLoading = ref(false);
const settingsDraft = ref<MonitorSettings>();
const settingsSaving = ref(false);
const settingsError = ref('');
const settingsSaved = ref(false);
const hostIds = computed(() => new Set(hosts.value.map(host => host.id)));
const detailPanel = ref<HTMLElement>();
let dashboardTimer: number;
let dashboardRequest: AbortController | undefined;
const sortedHosts = computed(() => [...overview.value].sort((a, b) =>
  b.risk_score - a.risk_score || a.name.localeCompare(b.name, 'zh-CN')));
const statusText: Record<MonitorHostSummary['status'], string> = {
  healthy: '正常', risk: '风险', failed: '采集异常', stale: '数据过期', paused: '已暂停',
  missing: '缺少采样', unmonitored: '未启用',
};
const selected = computed(() => {
  if (route.query.hostId !== undefined) return hosts.value.find(h => h.id === route.query.hostId);
  return hosts.value.find(h => h.host_key_fingerprint) ?? hosts.value[0];
});
const gauges = metrics.filter(m => !m.key.endsWith('_bps'));
const ranges = [15, 60, 360, 1440];
const minutes = ref(60);
const history = shallowRef<MonitorHistory>();
const last = computed(() => history.value?.last_success);
const recent = computed(() => history.value?.latest);
const loading = ref(false);
const action = ref<'sample' | 'toggle'>();
const actionError = ref('');
const readError = ref('');
const toggleLabel = computed(() => history.value?.enabled ? '关闭定时采集' : '开启定时采集');
let currentRequest: AbortController | undefined;
let sampleRequest: AbortController | undefined;
let version = 0;
let active = true;

async function loadDashboard() {
  dashboardRequest?.abort();
  const controller = dashboardRequest = new AbortController();
  dashboardLoading.value = true;
  try {
    const [summary, initial] = await Promise.all([
      api.getMonitorOverview(controller.signal),
      settingsDraft.value ? undefined : api.getMonitorSettings(controller.signal),
    ]);
    if (controller.signal.aborted) return;
    overview.value = summary.hosts;
    if (initial) settingsDraft.value = initial;
    overviewError.value = '';
  } catch (error) {
    if (!controller.signal.aborted) overviewError.value = error instanceof Error ? error.message : '无法加载全局监控数据';
  } finally {
    if (!controller.signal.aborted) dashboardLoading.value = false;
  }
}

async function saveSettings() {
  if (!settingsDraft.value || settingsSaving.value) return;
  settingsSaving.value = true;
  settingsError.value = '';
  settingsSaved.value = false;
  try {
    const saved = await api.setMonitorSettings(settingsDraft.value);
    settingsDraft.value = { ...saved };
    settingsSaved.value = true;
    await loadDashboard();
  } catch (error) {
    settingsError.value = error instanceof Error ? error.message : '保存阈值失败';
  } finally {
    settingsSaving.value = false;
  }
}

async function openHost(hostId: string) {
  await chooseHost(hostId);
  detailPanel.value?.focus({ preventScroll: true });
  detailPanel.value?.scrollIntoView?.({ block: 'start' });
}

function formatSample(point: MonitorHostSummary['latest']) {
  return point ? timestamp(point.sampled_at) : '暂无记录';
}

async function loadHosts() {
  loadingHosts.value = true;
  hostsError.value = '';
  try {
    const data = await api.listHosts();
    if (!active) return;
    hosts.value = data;
  } catch (error) {
    hostsError.value = error instanceof Error ? error.message : '无法加载主机列表';
  } finally {
    loadingHosts.value = false;
  }
}

function chooseHost(hostId: string) {
  return router.push({ query: { ...route.query, hostId } });
}

async function refresh() {
  const id = selected.value?.id;
  currentRequest?.abort();
  if (!id) return;
  const controller = new AbortController();
  currentRequest = controller;
  loading.value = true;
  try {
    const result = await api.getMonitorHistory(id, minutes.value, controller.signal);
    if (controller.signal.aborted) return;
    if (result.host_id !== id) throw new Error('返回结果与当前主机不匹配，请重试');
    history.value = result;
    readError.value = '';
  } catch (error) {
    if (!controller.signal.aborted) readError.value = error instanceof Error ? error.message : '监控数据加载失败';
  } finally {
    if (!controller.signal.aborted) loading.value = false;
  }
}

async function perform(kind: 'sample' | 'toggle') {
  const host = selected.value;
  const data = history.value;
  if (!host || !data || action.value) return;
  const requestVersion = version;
  action.value = kind;
  actionError.value = '';
  try {
    if (kind === 'sample') {
      sampleRequest = new AbortController();
      await api.sampleMonitor(host.id, sampleRequest.signal);
    } else await api.setMonitorEnabled(host.id, !data.enabled);
  } catch (error) {
    if (version === requestVersion && !sampleRequest?.signal.aborted) {
      actionError.value = error instanceof Error ? error.message : '操作失败，请稍后重试';
    }
  } finally {
    if (version === requestVersion) {
      sampleRequest = undefined;
      await Promise.all([refresh(), loadDashboard()]);
      if (version === requestVersion) action.value = undefined;
    }
  }
}

watch([() => selected.value?.id, minutes], ([id], previous) => {
  if (id !== previous[0]) {
    version++;
    sampleRequest?.abort();
    sampleRequest = undefined;
    action.value = undefined;
    actionError.value = '';
  }
  history.value = undefined;
  readError.value = '';
  void refresh();
});

watch(() => history.value?.running ? 3000 : history.value?.enabled ? 15000 : 0, (delay, _, onCleanup) => {
  if (!delay) return;
  const timer = window.setInterval(() => {
    if (!document.hidden && !loading.value && !action.value) void refresh();
  }, delay);
  onCleanup(() => window.clearInterval(timer));
});

function refreshVisible() {
  if (!document.hidden && !dashboardLoading.value && !settingsSaving.value) void loadDashboard();
}
onMounted(() => {
  void loadHosts();
  void loadDashboard();
  dashboardTimer = window.setInterval(refreshVisible, 30000);
  document.addEventListener('visibilitychange', refreshVisible);
});
onBeforeUnmount(() => {
  active = false;
  window.clearInterval(dashboardTimer);
  document.removeEventListener('visibilitychange', refreshVisible);
  dashboardRequest?.abort();
  version++;
  sampleRequest?.abort();
  currentRequest?.abort();
});
</script>

<template>
  <div class="space-y-4 monitor">
    <header class="page-head">
      <div>
        <h1>监控大盘</h1>
        <p>查看 Linux 主机近 24 小时的资源变化。打开页面只读取已保存的记录。</p>
      </div>
      <div class="flex flex-wrap items-center">
        <button type="button" class="min-h-11 text-sm font-medium text-[var(--accent)]" @click="router.push('/alerts')">查看告警</button>
        <el-button @click="router.push('/assets')">管理主机资产</el-button>
      </div>
    </header>
    <section class="panel overview-panel" aria-labelledby="overview-title">
      <div class="panel-head">
        <div><h2 id="overview-title">全部主机</h2><p class="muted text-sm">按风险排序，每 30 秒刷新已采集的数据。</p></div>
        <el-button :loading="dashboardLoading" @click="loadDashboard">刷新大盘</el-button>
      </div>
      <p v-if="overviewError" class="notice" role="alert">{{ overviewError }}</p>
      <div v-else-if="dashboardLoading && !overview.length" class="empty-state" role="status">正在读取全局监控数据…</div>
      <div v-else-if="!overview.length" class="empty-state">暂无主机记录。</div>
      <div v-else class="host-grid">
        <article v-for="item in sortedHosts" :key="item.id" class="host-row" :data-status="item.status">
          <div class="host-name"><strong>{{ item.name }}</strong><span class="muted">{{ item.ip }}:{{ item.port }} · {{ item.env.toUpperCase() }}</span></div>
          <span class="state-pill" :data-status="item.status">{{ statusText[item.status] }}<span v-if="item.running"> · 采样中</span></span>
          <p class="host-reason">{{ item.reason }}<span v-if="item.consecutive_failures"> · 连续失败 {{ item.consecutive_failures }} 次</span></p>
          <div class="host-metrics">
            <span v-for="m in gauges" :key="m.key">{{ m.label }} {{ reading(m.key, item.latest?.[m.key] ?? null) }}</span>
          </div>
          <div class="host-foot"><span class="muted">最近 {{ formatSample(item.latest) }}</span>
            <el-button :disabled="!hostIds.has(item.id)" @click="openHost(item.id)">查看详情</el-button>
          </div>
        </article>
      </div>
    </section>
    <details class="panel settings-panel">
      <summary>监控阈值与失联告警</summary>
      <p class="muted">资源连续 2 次超限后告警，连续 2 次恢复后解除；连续采集失败达到设置次数后告警。</p>
      <div v-if="settingsDraft" class="settings-grid" @input="settingsSaved = false">
        <label>CPU（%）<el-input-number v-model="settingsDraft.cpu_pct" :min="1" :max="100" /></label>
        <label>内存（%）<el-input-number v-model="settingsDraft.memory_pct" :min="1" :max="100" /></label>
        <label>根盘（%）<el-input-number v-model="settingsDraft.disk_pct" :min="1" :max="100" /></label>
        <label>每核负载<el-input-number v-model="settingsDraft.load_per_core" :min="0.1" :max="100" :step="0.1" /></label>
        <label>连续失败次数<el-input-number v-model="settingsDraft.failure_count" :min="2" :max="20" /></label>
        <el-button type="primary" :loading="settingsSaving" @click="saveSettings">保存阈值</el-button>
      </div>
      <p v-if="settingsSaved" role="status" class="text-[var(--success)]">阈值已保存。</p>
      <p v-if="settingsError" role="alert" class="text-[var(--danger)]">{{ settingsError }}</p>
    </details>
    <section v-if="loadingHosts" class="panel empty-state" role="status">正在加载主机列表…</section>
    <section v-else-if="hostsError" class="panel empty-state space-y-3">
      <p role="alert">{{ hostsError }}</p>
      <el-button @click="loadHosts">重试</el-button>
    </section>
    <section v-else-if="!hosts.length" class="panel empty-state space-y-3">
      <h2 class="font-semibold text-base">尚未接入主机</h2>
      <p>添加 Linux SSH 主机并完成连通探测后，即可手动采样或开启定时采集。</p>
      <el-button type="primary" @click="router.push('/assets')">接入主机</el-button>
    </section>
    <template v-else>
      <section ref="detailPanel" tabindex="-1" class="panel" aria-label="单机监控详情">
        <div class="panel-head">
          <el-select :model-value="selected?.id" filterable aria-label="选择监控主机" placeholder="选择监控主机"
            style="flex: 1 1 280px; min-width: 0" @change="chooseHost">
            <el-option v-for="host in hosts" :key="host.id" :value="host.id"
              :label="`${host.name} · ${host.ip}:${host.port} · ${host.env.toUpperCase()}`" />
          </el-select>
          <div v-if="selected" class="flex flex-wrap items-center gap-2">
            <el-button v-if="action === 'sample'" @click="sampleRequest?.abort()">取消采样</el-button>
            <el-button v-else :loading="loading && !action" :disabled="!!action" @click="refresh">刷新记录</el-button>
            <el-button type="primary" aria-label="立即采样" :loading="action === 'sample'"
              :disabled="!selected.host_key_fingerprint || !history || history.running || !!action" @click="perform('sample')">
              {{ history?.running || action === 'sample' ? '采样中…' : '立即采样' }}
            </el-button>
          </div>
        </div>
        <p v-if="!selected" role="alert" class="p-4 text-sm text-[var(--warning)]">未找到链接中的主机，请重新选择。</p>
        <div v-else-if="history" class="flex flex-wrap items-center justify-between gap-3 p-4">
          <div class="text-sm space-y-1">
            <strong :class="history.enabled ? 'text-[var(--success)]' : ''">定时采集已{{ history.enabled ? '开启' : '关闭' }}</strong>
            <p class="muted">开启后，服务端每 {{ history.interval_seconds }} 秒通过 SSH 采样一次，关闭页面后仍会继续。</p>
          </div>
          <el-button :aria-label="toggleLabel" :loading="action === 'toggle'" @click="perform('toggle')"
            :disabled="(!selected.host_key_fingerprint && !history.enabled) || !!action || !!readError">{{ toggleLabel }}</el-button>
        </div>
      </section>
      <template v-if="selected">
        <p v-if="!selected.host_key_fingerprint" class="notice" role="status">请先在资产页完成主机连通探测，固定 SSH 指纹后再采样。</p>
        <p v-if="actionError" role="alert" class="notice">{{ actionError }}</p>
        <p v-if="readError" role="alert" class="notice">记录刷新失败，{{ readError }}。{{ history ? '当前显示上次读取的记录。' : '' }}</p>
        <section class="panel">
          <div class="panel-head">
            <h2>资源趋势</h2>
            <div class="segmented" role="group" aria-label="时间范围">
              <button v-for="range in ranges" :key="range" type="button" class="segmented-btn" :class="{ 'is-active': range === minutes }"
                :aria-pressed="range === minutes" :disabled="!!action" @click="minutes = range">{{ range < 60 ? `${range} 分钟` : `${range / 60} 小时` }}</button>
            </div>
          </div>
          <div v-if="history && recent" class="summary">
            <p v-if="recent.error" role="alert" class="text-[var(--danger)]">最近采样 {{ timestamp(recent.sampled_at) }} 失败，{{ recent.error }}</p>
            <p v-if="last" class="muted">最近成功 {{ timestamp(last.sampled_at) }}</p>
            <p v-else class="muted">近 24 小时内没有成功的采样。</p>
            <dl v-if="last && (recent.error || !history.points.length)" class="flex flex-wrap gap-x-5 gap-y-1">
              <div v-for="m in metrics" :key="m.key" class="flex gap-1">
                <dt class="muted">{{ m.label }}</dt><dd class="font-medium">{{ reading(m.key, last[m.key]) }}</dd>
              </div>
            </dl>
          </div>
          <MonitorTrends v-if="history?.points.length" :history="history" />
          <div v-else-if="history" class="empty-state space-y-2" role="status">
            <h2 class="font-semibold">{{ recent ? '所选时间段没有记录' : '暂无采样记录' }}</h2>
            <p v-if="recent">扩大时间范围或立即采样查看新的读数。</p>
            <p v-else-if="history.running || history.enabled || action === 'sample'">正在等待首次采样结果，记录将自动刷新。</p>
            <p v-else-if="selected.host_key_fingerprint">点击「立即采样」获取一次读数，或开启定时采集查看连续变化。</p>
          </div>
          <p v-else-if="loading" class="empty-state" role="status">正在读取历史记录…</p>
          <p v-else class="empty-state">请点击「刷新记录」重试。</p>
        </section>
      </template>
    </template>
  </div>
</template>

<style scoped>
.monitor .el-button { min-height: 44px }
.overview-panel { overflow: hidden }
.host-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(min(100%, 310px), 1fr)); gap: 1px; background: var(--line); max-height: min(52vh, 680px); overflow-y: auto }
.host-row { min-width: 0; background: var(--surface); padding: 16px 18px; display: grid; gap: 10px; align-content: start }
.host-name, .host-foot { display: flex; justify-content: space-between; align-items: center; gap: 10px; min-width: 0 }
.host-name strong { overflow-wrap: anywhere }
.host-name .muted, .host-foot .muted { font-size: .8125rem; overflow-wrap: anywhere }
.state-pill { justify-self: start; border: 1px solid var(--line); border-radius: 999px; padding: 3px 9px; font-size: .8125rem }
.state-pill[data-status="risk"], .state-pill[data-status="failed"], .state-pill[data-status="stale"] { color: var(--danger); border-color: var(--danger) }
.state-pill[data-status="healthy"] { color: var(--success); border-color: var(--success) }
.host-reason { font-size: .875rem; overflow-wrap: anywhere }
.host-metrics { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 6px 12px; font-size: .8125rem }
.settings-panel { padding: 16px 20px }
.settings-panel summary { cursor: pointer; font-weight: 600; min-height: 28px }
.settings-grid { display: flex; flex-wrap: wrap; align-items: end; gap: 14px; margin-top: 14px }
.settings-grid label { display: grid; gap: 6px; font-size: .8125rem }
.notice { background: var(--warning-soft); color: var(--warning); padding: 14px 16px; border-radius: var(--control-radius); font-size: .875rem; overflow-wrap: anywhere }
.summary { display: grid; gap: 6px; padding: 14px 20px; font-size: .875rem; border-bottom: 1px solid var(--line) }
@media (max-width: 600px) {
  .segmented { width: 100% }
  .segmented-btn { padding-inline: 6px; font-size: .8125rem }
  .summary { padding-inline: 14px }
  .host-row { padding: 14px }
  .host-name, .host-foot { align-items: flex-start; flex-direction: column }
  .settings-panel { padding-inline: 14px }
}
</style>
