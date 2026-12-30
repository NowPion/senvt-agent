<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, shallowRef } from 'vue';
import { api } from '../app/api';
import type { SystemStatus } from '../features/system/api';
import { localTime } from '../shared/time';

const data = shallowRef<SystemStatus>();
const loading = ref(false);
const error = ref('');
const workerNames = {
  monitor: '主机采集', k8s_monitor: 'Kubernetes 巡检', application_probe: '应用探针',
  inspection: '巡检调度', backup: '备份调度', delivery: '通知投递',
};
const dependencyNames = { database: 'PostgreSQL', redis: 'Redis', model: '大模型' };
const dependencyStates = { healthy: '正常', failed: '连接失败', configured: '已配置', not_configured: '未配置' };
const workerStates = { healthy: '正常', stale: '失联', unknown: '未收到心跳' };
const kinds = ['inspection', 'backup'] as const;
const probes = computed(() => data.value?.checks.application_probes);
const messages = computed(() => data.value?.queues.deliveries);
const clusters = computed(() => data.value?.queues.k8s_monitor);
const workers = computed(() => {
  const current = data.value?.workers;
  if (!current) return [];
  return (Object.keys(workerNames) as (keyof typeof workerNames)[]).flatMap(key => {
    const worker = current[key];
    return worker ? [{ key, label: workerNames[key], ...worker }] : [];
  });
});
let request: AbortController | undefined;
let timer: number;

async function refresh() {
  if (loading.value) return;
  const controller = request = new AbortController();
  loading.value = true;
  const timeout = window.setTimeout(() => controller.abort(), 12000);
  try {
    const result = await api.systemStatus(controller.signal);
    if (controller.signal.aborted) return;
    data.value = result;
    error.value = '';
  } catch (reason) {
    error.value = controller.signal.aborted ? '读取系统状态超时' : reason instanceof Error ? reason.message : '读取系统状态失败';
  } finally {
    window.clearTimeout(timeout);
    loading.value = false;
  }
}
function refreshVisible() {
  if (!document.hidden) void refresh();
}
onMounted(() => {
  void refresh();
  timer = window.setInterval(refreshVisible, 15000);
  document.addEventListener('visibilitychange', refreshVisible);
});
onBeforeUnmount(() => {
  window.clearInterval(timer);
  document.removeEventListener('visibilitychange', refreshVisible);
  request?.abort();
});
</script>

<template>
  <div class="system">
    <header class="page-head">
      <div>
        <h1>系统状态</h1>
        <p>每 15 秒刷新<span v-if="data"> · 上次更新 {{ localTime(data.updated_at) }}</span></p>
      </div>
      <button class="refresh" :disabled="loading" @click="refresh">{{ loading ? '刷新中…' : '刷新状态' }}</button>
    </header>
    <div v-if="error" class="error" role="alert">
      {{ error }}。{{ data ? '下方为上次成功获取的数据，当前状态未知。' : '请检查后端服务后刷新。' }}
    </div>
    <template v-if="data">
      <section class="panel summary" aria-labelledby="summary-title">
        <div>
          <h2 id="summary-title" role="status" :class="{ risk: error || data.status === 'degraded' }">
            {{ error ? '状态已过期' : !data.ready ? '控制台未就绪' : data.status === 'degraded' ? '控制台已就绪，有异常待处理' : '控制台已就绪' }}
          </h2>
          <p class="muted">{{ data.external_worker ? '独立后台进程' : '内置后台任务' }} · 积压 {{ data.queues.overdue }} 项</p>
        </div>
        <dl class="dependencies">
          <div v-for="(label, key) in dependencyNames" :key="key">
            <dt>{{ label }}<RouterLink v-if="key === 'model'" class="models" to="/models">模型管理</RouterLink></dt>
            <dd :class="{ risk: data.checks[key].status === 'failed' }">{{ dependencyStates[data.checks[key].status] }}</dd>
            <dd class="muted">{{ data.checks[key].detail }}</dd>
          </div>
        </dl>
      </section>
      <div class="columns" :class="{ 'is-stacked': workers.length < 3 }">
        <section class="panel" aria-labelledby="workers-title">
          <header class="panel-head"><h2 id="workers-title">后台心跳</h2></header>
          <p v-if="!workers.length" class="note muted">当前模式未运行后台任务</p>
          <dl v-else>
            <div v-for="worker in workers" :key="worker.key" class="row">
              <dt>{{ worker.label }}</dt>
              <dd v-if="worker.key === 'k8s_monitor' && worker.status === 'healthy' && clusters?.enabled === 0">空闲（无启用目标）</dd>
              <dd v-else :class="{ risk: worker.status !== 'healthy' }">{{ workerStates[worker.status] }}</dd>
              <dd class="muted">
                <span v-if="worker.age_seconds !== null" :title="worker.last_beat_at ? localTime(worker.last_beat_at) : ''">{{ worker.age_seconds }} 秒未更新 · </span>
                超过 {{ worker.stale_after_seconds }} 秒判为失联
              </dd>
            </div>
          </dl>
        </section>
        <section class="panel" aria-labelledby="queue-title">
          <header class="panel-head"><h2 id="queue-title">任务与通知</h2><RouterLink to="/schedules">定时任务</RouterLink></header>
          <dl>
            <div v-for="kind in kinds" :key="kind" class="row">
              <dt>{{ workerNames[kind] }}</dt>
              <dd :class="{ risk: data.queues.schedules[kind].overdue }">积压 {{ data.queues.schedules[kind].overdue }}</dd>
              <dd class="muted">待执行 {{ data.queues.schedules[kind].due }} · 执行中 {{ data.queues.schedules[kind].running }}</dd>
            </div>
            <div class="row">
              <dt><RouterLink to="/monitor">主机采集</RouterLink></dt>
              <dd :class="{ risk: data.queues.monitor.overdue }">积压 {{ data.queues.monitor.overdue }}</dd>
              <dd class="muted">已启用 {{ data.queues.monitor.enabled }} 台</dd>
            </div>
            <div v-if="clusters" class="row">
              <dt><RouterLink to="/k8s">{{ workerNames.k8s_monitor }}</RouterLink></dt>
              <dd :class="{ risk: clusters.overdue }">积压 {{ clusters.overdue }}</dd>
              <dd class="muted">
                已启用 {{ clusters.enabled }} 个目标 ·
                <span :class="{ risk: clusters.stale }">记录过期 {{ clusters.stale }}</span> ·
                <span :class="{ risk: clusters.failed }">采集异常 {{ clusters.failed }}</span>
              </dd>
            </div>
            <div v-if="messages" class="row">
              <dt><RouterLink to="/alerts?tab=deliveries">通知记录</RouterLink></dt>
              <dd :class="{ risk: messages.failed || messages.overdue }">失败 {{ messages.failed }} · 积压 {{ messages.overdue }}</dd>
              <dd class="muted">待发送 {{ messages.pending }} · 发送中 {{ messages.sending }} · 等待重试 {{ messages.retry }}</dd>
            </div>
          </dl>
          <div class="note muted">
            <p>积压指到期后仍未领取的任务。主机采集、Kubernetes 巡检与通知宽限 2 分钟，巡检调度与备份调度宽限 17 分钟。</p>
            <p v-if="clusters?.enabled">Kubernetes 定时巡检记录 3 分钟未更新即过期。采集异常指尚未恢复的采集告警，手动巡检不计入。</p>
          </div>
        </section>
      </div>
      <section v-if="probes" class="panel" aria-labelledby="probes-title">
        <header class="panel-head"><h2 id="probes-title">应用探针 · 已配置 {{ probes.configured }}</h2><RouterLink to="/apps">应用与发布</RouterLink></header>
        <div class="note">
          <p>正常 {{ probes.healthy }} · 失败 {{ probes.failed }} · 无记录或超过 5 分钟未更新 {{ probes.stale }}</p>
          <p v-if="probes.unknown" class="risk">{{ probes.unknown }} 个容器存活，应用健康未知。请为容器配置健康检查。</p>
        </div>
      </section>
    </template>
    <div v-else-if="loading" class="panel empty-state" role="status">正在检查控制台依赖与后台任务…</div>
  </div>
</template>

<style scoped>
.system { font-variant-numeric:tabular-nums; overflow-wrap:anywhere }
.refresh { min-height:44px; padding:8px 16px; border-radius:var(--control-radius); background:var(--surface); box-shadow:var(--panel-shadow); font-weight:550 }
.refresh:disabled { opacity:.65 }
.error { color:var(--danger); background:var(--danger-soft); border-radius:var(--control-radius); padding:14px 18px; margin-bottom:16px }
.risk { color:var(--danger) }
.summary { padding:20px }
.summary h2 { font-size:1.25rem; font-weight:680 }
.muted, .note { font-size:.875rem; line-height:1.6 }
.dependencies, .columns { display:grid; gap:16px; margin-block:16px; grid-template-columns:repeat(2,minmax(0,1fr)) }
.columns { align-items:start }
.columns.is-stacked { grid-template-columns:minmax(0,1fr) }
.panel-head { flex-wrap:wrap; gap:8px }
.dependencies { grid-template-columns:repeat(3,minmax(0,1fr)); border-top:1px solid var(--line); margin-bottom:0; padding-top:14px }
.dependencies > div, .row { display:grid; gap:4px 10px; grid-template-columns:minmax(0,1fr) auto; align-items:center }
dt { font-weight:600 }
dd { font-size:.875rem }
dd.muted { grid-column:1 / -1 }
.row, .note { padding:14px 20px }
.row + .row, dl + .note { border-top:1px solid var(--line) }
.row a, .models { color:var(--accent); text-decoration:underline; text-underline-offset:3px }
.models { margin-inline-start:10px; font-size:.875rem; font-weight:520 }
.note p + p { margin-top:6px }
@media (min-width:901px) {
  .is-stacked dl { display:grid; grid-template-columns:repeat(2,minmax(0,1fr)) }
  .is-stacked .row:nth-child(2) { border-top:0 }
  .is-stacked .row:nth-child(even) { border-inline-start:1px solid var(--line) }
  .is-stacked .row:last-child:nth-child(odd) { grid-column:1 / -1; display:flex; flex-wrap:wrap; column-gap:16px }
}
@media (max-width:900px) {
  .dependencies, .columns { grid-template-columns:minmax(0,1fr) }
  .summary, .row, .note { padding:14px 16px }
  .row a, .models { display:inline-flex; min-height:44px; align-items:center }
}
</style>
