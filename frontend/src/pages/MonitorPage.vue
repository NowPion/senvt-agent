<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, shallowRef, watch } from 'vue';
import { useRoute, useRouter } from 'vue-router';
import { api } from '../app/api';
import type { HostRead } from '../features/assets/types';
import type { MonitorHistory } from '../features/monitor/api';
import { metrics, reading, timestamp } from '../features/monitor/metrics';
import MonitorTrends from '../features/monitor/MonitorTrends.vue';

const route = useRoute();
const router = useRouter();
const hosts = shallowRef<HostRead[]>([]);
const loadingHosts = ref(true);
const hostsError = ref('');
const selected = computed(() => {
  if (route.query.hostId !== undefined) return hosts.value.find(h => h.id === route.query.hostId);
  return hosts.value.find(h => h.host_key_fingerprint) ?? hosts.value[0];
});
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

async function loadHosts() {
  loadingHosts.value = true;
  hostsError.value = '';
  try {
    const data = await api.listHosts();
    if (!active) return;
    hosts.value = data;
    if (route.query.hostId === undefined && selected.value) {
      void router.replace({ query: { ...route.query, hostId: selected.value.id } });
    }
  } catch (error) {
    hostsError.value = error instanceof Error ? error.message : '无法加载主机列表';
  } finally {
    loadingHosts.value = false;
  }
}

function chooseHost(hostId: string) {
  void router.push({ query: { ...route.query, hostId } });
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
      await refresh();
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

onMounted(loadHosts);
onBeforeUnmount(() => {
  active = false;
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
      <el-button @click="router.push('/assets')">管理主机资产</el-button>
    </header>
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
      <section class="panel">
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
.notice { background: var(--warning-soft); color: var(--warning); padding: 14px 16px; border-radius: var(--control-radius); font-size: .875rem; overflow-wrap: anywhere }
.summary { display: grid; gap: 6px; padding: 14px 20px; font-size: .875rem; border-bottom: 1px solid var(--line) }
@media (max-width: 600px) {
  .segmented { width: 100% }
  .segmented-btn { padding-inline: 6px; font-size: .8125rem }
  .summary { padding-inline: 14px }
}
</style>
