<script setup lang="ts">
import { onBeforeUnmount, onMounted, ref, shallowRef, watch } from 'vue';
import { useRoute } from 'vue-router';
import { api } from '../app/api';
import type { ApplicationRead } from '../features/applications/types';
import type { HostRead } from '../features/assets/types';
import SourcePicker from '../features/logs/SourcePicker.vue';
import { useLogStream, type Selection } from '../features/logs/useLogStream';

const route = useRoute();
const hosts = shallowRef<HostRead[]>([]);
const apps = shallowRef<ApplicationRead[]>([]);
const selected = shallowRef<Selection[]>([]);
const loading = ref(true);
const loadError = ref('');
const appError = ref(false);
const tail = ref(100);
const follow = ref(true);
const viewport = ref<HTMLElement>();
const { running, paused, received, rows, filtered, statuses, failure, keyword, sourceFilter, level,
  start, stop, reset, togglePause, clear, download } = useLogStream();
let mounted = true;

async function load() {
  loading.value = true;
  loadError.value = '';
  selected.value = [];
  const [machines, applications] = await Promise.allSettled([api.listHosts(), api.listApps()]);
  if (!mounted) return;
  if (machines.status === 'fulfilled') hosts.value = machines.value;
  else loadError.value = '无法读取主机列表，请检查服务并重试。';
  appError.value = applications.status === 'rejected';
  apps.value = applications.status === 'fulfilled' ? applications.value : [];
  loading.value = false;
}

watch(() => route.fullPath, () => {
  reset();
  selected.value = [];
  keyword.value = level.value = '';
  follow.value = true;
}, { flush: 'sync' });
watch([filtered, follow], () => {
  if (follow.value && viewport.value) viewport.value.scrollTop = viewport.value.scrollHeight;
}, { flush: 'post' });
onMounted(load);
onBeforeUnmount(() => { mounted = false; });
</script>

<template>
  <div class="log-center space-y-4">
    <header class="page-head">
      <div>
        <h1>实时日志中心</h1>
        <p>可同时查看 6 个来源。点击发现容器或开始接收时才连接主机。</p>
      </div>
      <div class="flex flex-wrap">
        <el-button :disabled="loading || running" @click="load">刷新资产</el-button>
        <RouterLink to="/assets" class="inline-flex items-center text-sm text-[var(--accent)] hover:underline">管理主机</RouterLink>
      </div>
    </header>
    <section v-if="loading" class="panel empty-state" role="status">正在加载资产…</section>
    <section v-else-if="loadError" class="panel empty-state space-y-3">
      <p role="alert">{{ loadError }}</p>
      <el-button @click="load">重试</el-button>
    </section>
    <section v-else-if="!hosts.some(item => item.host_key_fingerprint)" class="panel empty-state space-y-2">
      <h2 class="text-base font-semibold">没有已验证的 SSH 主机</h2>
      <p>请在资产页接入主机并完成连通探测，再回来刷新资产。</p>
    </section>
    <section v-else class="panel text-sm">
      <header class="panel-head">
        <h2>日志来源 <span class="muted text-sm">{{ selected.length }} / 6</span></h2>
        <div class="flex flex-wrap items-center gap-2">
          <label v-if="!running" class="flex items-center gap-2 muted">每个来源回看
            <select v-model="tail" aria-label="回看行数">
              <option v-for="count in [0, 20, 50, 100, 200, 500, 1000]" :key="count" :value="count">
                {{ count ? `${count} 行` : '只看新增' }}
              </option>
            </select>
          </label>
          <template v-if="running">
            <el-button @click="togglePause">{{ paused ? '继续显示' : '暂停显示' }}</el-button>
            <el-button type="danger" @click="stop">停止</el-button>
          </template>
          <el-button v-else type="primary" :disabled="!selected.length" @click="start(selected, tail)">开始接收</el-button>
        </div>
      </header>
      <div v-show="!running" class="p-4">
        <p v-if="appError" class="notice mb-2" role="alert">应用列表加载失败，仍可选择主机和容器。</p>
        <SourcePicker v-model="selected" :hosts="hosts" :apps="apps" :running="running" />
      </div>
    </section>

    <section v-if="statuses.length || hosts.some(item => item.host_key_fingerprint)" class="panel text-sm">
      <header class="panel-head">
        <h2>{{ paused ? '已暂停显示' : running ? '实时接收' : statuses.length ? '本次日志' : '日志预览' }}</h2>
        <div class="flex flex-wrap items-center gap-2">
          <el-checkbox v-model="follow">跟随最新</el-checkbox>
          <el-button :disabled="!received && !running" @click="clear">清空</el-button>
          <el-button :disabled="!filtered.length" @click="download">下载筛选结果</el-button>
        </div>
      </header>
      <ul v-if="statuses.length" class="px-4 pt-3 space-y-1" aria-live="polite" aria-label="来源状态">
        <li v-for="(item, index) in statuses" :key="index" class="flex flex-wrap gap-x-2 break-all">
          <span class="mono muted">#{{ index + 1 }}</span>
          <span>{{ item.label }}</span>
          <span :class="item.error ? 'notice' : item.status === '接收中' ? 'text-[var(--success)]' : 'muted'">
            {{ item.error ?? item.status }}
          </span>
        </li>
      </ul>
      <p v-if="failure" class="notice px-4 pt-3" role="alert">{{ failure }}</p>
      <div class="flex flex-wrap items-end gap-3 p-4">
        <label class="grow-field">关键词
          <input v-model="keyword" type="search" aria-label="搜索日志" placeholder="搜索日志内容" />
        </label>
        <label class="grow-field">来源
          <select v-model="sourceFilter" aria-label="筛选来源">
            <option :value="-1">全部来源</option>
            <option v-for="(item, index) in statuses" :key="index" :value="index">#{{ index + 1 }} {{ item.label }}</option>
          </select>
        </label>
        <label class="level-field">级别
          <select v-model="level" aria-label="日志级别">
            <option value="">全部级别</option>
            <option value="error">错误</option>
            <option value="warn">警告</option>
            <option value="info">信息</option>
            <option value="debug">调试</option>
          </select>
        </label>
      </div>
      <div ref="viewport" class="viewport mono" tabindex="0" role="region" aria-label="日志内容">
        <p v-if="!filtered.length" class="empty-state">
          {{ rows.length ? '没有匹配的日志，请调整筛选条件。' : paused ? '已暂停显示，恢复后查看新日志。'
            : running ? '正在等待日志…' : statuses.length ? '当前没有保留的日志。' : '添加来源后，点击「开始接收」。' }}
        </p>
        <div v-for="row in filtered" :key="row.id" v-memo="[row]" class="record" :data-level="row.level">
          <time class="muted" :datetime="row.time" :title="row.time">{{ row.clock }}</time>
          <span class="source" :title="statuses[row.source].label">#{{ row.source + 1 }}<span class="sr-only"> {{ statuses[row.source].label }}</span></span>
          <strong>{{ row.level.toUpperCase() }}</strong>
          <span class="message">{{ row.text }}</span>
        </div>
      </div>
      <footer class="flex flex-wrap justify-between gap-2 p-4 text-xs muted">
        <span>已接收 {{ received }} 行 · 显示 {{ filtered.length }} 行{{ paused ? ' · 暂停期间仍接收' : '' }}</span>
        <span>仅保留最近 2,000 行。下载前请检查敏感信息。</span>
      </footer>
    </section>
  </div>
</template>

<style scoped>
.log-center :deep(.grow-field), .level-field { display:grid; gap:6px; min-width:0; color:var(--muted); font-size:.8125rem }
.log-center :deep(.grow-field) { flex:1 1 220px }
.level-field { flex:0 1 140px }
.log-center :deep(select), .log-center :deep(input:not([type=checkbox])) {
  color:var(--ink); background:var(--soft); padding:8px 12px; font-size:.875rem; min-height:40px;
  max-width:100%; min-width:0; border:1px solid var(--line); border-radius:var(--control-radius);
}
.log-center :deep(.grow-field select), .log-center :deep(.grow-field input), .level-field select { width:100% }
.log-center :deep(.notice) { color:var(--danger) }
.viewport { height:clamp(300px, 48vh, 760px); background:var(--soft); overflow:auto; overscroll-behavior:contain; padding-block:8px; font-size:.8125rem }
.record { display:grid; grid-template-columns: 15ch 3ch 5ch minmax(0, 1fr); gap:0 12px; align-items:baseline; padding:3px 16px; line-height:1.6 }
.record:hover { background-color:var(--fill) }
.record strong { font-weight:600; color:var(--muted) }
.record[data-level=error] { background-color:var(--danger-soft) }
.record[data-level=error] strong { color:var(--danger) }
.record[data-level=warn] strong { color:var(--warning) }
.source { color:var(--accent) }
.message { white-space:pre-wrap; overflow-wrap:anywhere }
@media (max-width:767px) {
  .record { grid-template-columns:15ch 3ch 1fr; padding-block:6px; border-bottom:1px solid var(--line) }
  .message { grid-column:1 / -1 }
  .level-field { flex:1 1 130px }
  .log-center :deep(select), .log-center :deep(input:not([type=checkbox])) { font-size:1rem; min-height:44px }
}
</style>
