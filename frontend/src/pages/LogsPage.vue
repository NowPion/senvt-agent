<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, shallowRef, watch } from 'vue';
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
  start, history, stop, reset, togglePause, clear, download } = useLogStream();
const expanded = ref(false);
const results = ref<HTMLElement>();
const view = computed(() => {
  if (expanded.value) return 'expanded';
  return running.value || rows.value.length ? 'active' : 'compact';
});
function exitOnEscape(event: KeyboardEvent) {
  if (event.key !== 'Escape' || event.defaultPrevented || event.isComposing) return;
  event.preventDefault();
  expanded.value = false;
}
watch(expanded, (open, _, onCleanup) => {
  if (!open) return;
  results.value?.scrollIntoView?.({ block: 'end' });
  window.addEventListener('keydown', exitOnEscape);
  onCleanup(() => window.removeEventListener('keydown', exitOnEscape));
}, { flush: 'post' });
const historical = ref(false);
const from = ref('');
const to = ref('');
const intervalValid = computed(() => {
  const duration = Date.parse(to.value) - Date.parse(from.value);
  return duration > 0 && duration <= 86400000;
});
function localInput(timestamp: number) {
  if (!Number.isFinite(timestamp)) return '';
  return new Date(timestamp - new Date(timestamp).getTimezoneOffset() * 60000).toISOString().slice(0, 19);
}
function selectMode(past: boolean) {
  if (running.value) return;
  if (past === historical.value) return;
  reset();
  historical.value = past;
  follow.value = !past;
}
function queryHistory() {
  if (selected.value.length !== 1 || !intervalValid.value) return;
  void history(selected.value[0], new Date(from.value), new Date(to.value));
}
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
  expanded.value = false;
  reset();
  selected.value = [];
  keyword.value = level.value = '';
  const query = route.query;
  const now = Date.now();
  selectMode(query.from !== undefined || query.to !== undefined);
  from.value = localInput(typeof query.from === 'string' ? Date.parse(query.from) : now - 3600000);
  to.value = localInput(typeof query.to === 'string' ? Math.min(now, Date.parse(query.to)) : now);
}, { flush: 'sync', immediate: true });
watch([from, to, selected], () => { if (historical.value && !running.value) reset(); });
watch([filtered, follow, expanded], () => {
  if (follow.value && viewport.value) viewport.value.scrollTop = viewport.value.scrollHeight;
}, { flush: 'post' });
onMounted(load);
onBeforeUnmount(() => { mounted = false; });
</script>

<template>
  <div class="log-center space-y-4" :data-view="view">
    <header class="page-head">
      <div>
        <h1>实时日志中心</h1>
        <p>实时跟踪最多 6 个来源，历史查询每次选 1 个来源。手动发现容器、接收或查询时才连接主机。</p>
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
        <div class="segmented" role="group" aria-label="日志模式">
          <button v-for="item in [{ past: false, text: '实时跟踪' }, { past: true, text: '历史日志' }]" :key="item.text"
            class="segmented-btn" :class="{ 'is-active': historical === item.past }" :aria-pressed="historical === item.past"
            :disabled="running" @click="selectMode(item.past)">{{ item.text }}</button>
        </div>
        <div class="flex flex-wrap items-center gap-2">
          <label v-if="!historical && !running" class="flex items-center gap-2 muted">每个来源回看
            <select v-model="tail" aria-label="回看行数">
              <option v-for="count in [0, 20, 50, 100, 200, 500, 1000]" :key="count" :value="count">
                {{ count ? `${count} 行` : '只看新增' }}
              </option>
            </select>
          </label>
          <template v-if="running">
            <el-button v-if="!historical" @click="togglePause">{{ paused ? '继续显示' : '暂停显示' }}</el-button>
            <el-button type="danger" @click="stop">停止</el-button>
          </template>
          <el-button v-else-if="historical" type="primary" :disabled="selected.length !== 1 || !intervalValid" @click="queryHistory">查询历史</el-button>
          <el-button v-else type="primary" :disabled="!selected.length" @click="start(selected, tail)">开始接收</el-button>
        </div>
      </header>
      <div v-show="!running" class="p-4">
        <p v-if="appError" class="notice mb-2" role="alert">应用列表加载失败，仍可选择主机和容器。</p>
        <SourcePicker v-model="selected" :hosts="hosts" :apps="apps" :running="running" />
        <div v-if="historical" class="flex gap-3 flex-wrap mt-4">
          <label class="grow-field">开始时间<input v-model="from" type="datetime-local" step="1" aria-label="日志开始时间" /></label>
          <label class="grow-field">结束时间<input v-model="to" type="datetime-local" step="1" aria-label="日志结束时间" /></label>
          <p class="w-full text-sm muted">按浏览器本地时间查询，范围最长 24 小时，最多 500 行。故障窗口尚未结束时，默认截至打开页面时。</p>
          <p v-if="!intervalValid" class="notice" role="alert">请检查起止时间，范围不能超过 24 小时。</p>
          <p v-if="selected.length !== 1" class="notice">请选择一个日志来源。</p>
        </div>
      </div>
    </section>

    <section v-if="statuses.length || hosts.some(item => item.host_key_fingerprint)" ref="results" class="panel log-results text-sm">
      <header class="panel-head">
        <h2>{{ historical ? '历史查询结果' : paused ? '已暂停显示' : running ? '实时接收' : statuses.length ? '本次日志' : '日志预览' }}</h2>
        <div class="flex flex-wrap items-center gap-2">
          <el-checkbox v-model="follow">跟随最新</el-checkbox>
          <el-button :disabled="!received && !running" @click="clear">清空</el-button>
          <el-button :disabled="!filtered.length" @click="download">下载筛选结果</el-button>
          <el-button aria-controls="log-viewport" :aria-expanded="expanded" :aria-keyshortcuts="expanded ? 'Escape' : undefined"
            :title="expanded ? '退出扩展（Esc）' : '扩展查看'" @click="expanded = !expanded">
            {{ expanded ? '退出扩展' : '扩展查看' }}
          </el-button>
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
      <div id="log-viewport" ref="viewport" class="viewport mono" tabindex="0" role="region" aria-label="日志内容">
        <p v-if="!filtered.length" class="log-hint muted">
          {{ rows.length ? '没有匹配的日志，请调整筛选条件。' : paused ? '已暂停显示，恢复后查看新日志。'
            : running ? '正在等待日志…' : statuses.length ? '当前没有保留的日志。' : historical ? '请选定来源和时间后查询。'
            : selected.length ? '来源已选好，点击「开始接收」。' : '添加来源后，点击「开始接收」。' }}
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
        <span>{{ historical ? '单次最多 500 行。' : '仅保留最近 2,000 行。' }}下载前请检查敏感信息。</span>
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
.log-center, .log-results { display:flex; flex-direction:column; min-width:0 }
.log-center[data-view=active] { min-height:calc(100vh - 6rem); min-height:calc(100dvh - 6rem) }
.log-results { scroll-margin-block-end:1rem }
.log-center[data-view=active] .log-results { flex:1 0 auto }
.log-results .panel-head { flex-wrap:wrap; gap:8px }
.log-results footer { font-variant-numeric:tabular-nums }
.viewport { background:var(--soft); overflow:auto; overscroll-behavior:contain; padding-block:8px; font-size:.8125rem }
.viewport:focus-visible { outline:2px solid var(--accent); outline-offset:-2px }
.log-hint { padding:10px 16px; text-align:center; line-height:1.6 }
/* 固定滚动区的初始高度，让剩余空间由页面布局分配，不随行数变化。 */
.log-center:not([data-view=compact]) .viewport { flex:1 0 auto; height:clamp(12rem, 28vh, 20rem); scrollbar-gutter:stable }
.log-center[data-view=expanded] .log-results { min-height:calc(100dvh - 2rem) }
@media (min-width:1024px) and (min-height:600px) {
  /* Leave the sticky page heading and the log footer in view. */
  .log-center[data-view=expanded] .log-results { min-height:calc(100dvh - var(--top-inset) - 8rem) }
}
.record { display:grid; grid-template-columns: 15ch 3ch 5ch minmax(0, 1fr); gap:0 12px; align-items:baseline; padding:3px 16px; line-height:1.6 }
.record:hover { background-color:var(--fill) }
.record strong { font-weight:600; color:var(--muted) }
.record[data-level=error] { background-color:var(--danger-soft) }
.record[data-level=error] strong { color:var(--danger) }
.record[data-level=warn] strong { color:var(--warning) }
.source { color:var(--accent) }
.message { white-space:pre-wrap; overflow-wrap:anywhere }
@media (max-width:767px) {
  .log-center[data-view=expanded] .log-results { min-height:calc(100dvh - var(--dock-space) - 5rem) }
  .record { grid-template-columns:15ch 3ch 1fr; padding-block:6px; border-bottom:1px solid var(--line) }
  .message { grid-column:1 / -1 }
  .level-field { flex:1 1 130px }
  .log-center :deep(select), .log-center :deep(input:not([type=checkbox])) { font-size:1rem; min-height:44px }
}
</style>
