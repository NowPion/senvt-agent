<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, ref, shallowRef, watch } from 'vue';
import { ElMessage } from 'element-plus';
import { api } from '../../app/api';
import { ApiError } from '../../shared/api/http';
import type { ClusterOverview, PodLog } from './types';

type PodItem = ClusterOverview['pods']['items'][number];

const props = defineProps<{
  clusterId: string;
  namespace: string;
  pods: PodItem[];
}>();

const root = ref<HTMLElement>();
const viewport = ref<HTMLElement>();
const selectedPod = ref('');
const selectedContainer = ref('');
const instance = ref<'current' | 'previous'>('current');
const tail = ref(100);
const keyword = ref('');
const wrap = ref(true);
const expanded = ref(false);
const logs = shallowRef<PodLog>();
const loadedAt = ref('');
const pending = shallowRef<AbortController>();
const error = ref('');

const currentPod = computed(() => props.pods.find(p => p.name === selectedPod.value));
const containers = computed(() => currentPod.value?.containers ?? []);
const filteredLines = computed(() => {
  const lines = logs.value?.lines ?? [];
  const q = keyword.value.trim().toLowerCase();
  if (!q) return lines;
  return lines.filter(line => line.toLowerCase().includes(q));
});

function clearLogs() {
  pending.value?.abort();
  pending.value = undefined;
  logs.value = undefined;
  loadedAt.value = '';
  error.value = '';
}

watch(() => [props.clusterId, props.namespace, props.pods], () => {
  clearLogs();
  keyword.value = '';
  if (!props.pods.some(p => p.name === selectedPod.value)) {
    selectedPod.value = props.pods[0]?.name ?? '';
  }
  const nextContainers = props.pods.find(p => p.name === selectedPod.value)?.containers ?? [];
  selectedContainer.value = nextContainers.length ? nextContainers[0].name : '';
}, { immediate: true, flush: 'sync' });

watch(selectedPod, () => {
  clearLogs();
  const next = containers.value;
  selectedContainer.value = next.length ? next[0].name : '';
}, { flush: 'sync' });

watch([selectedContainer, instance, tail], clearLogs, { flush: 'sync' });
onBeforeUnmount(clearLogs);

async function fetchLogs() {
  if (!selectedPod.value || !selectedContainer.value || pending.value) return;
  clearLogs();
  const request = new AbortController();
  pending.value = request;
  try {
    const result = await api.readPodLogs(props.clusterId, {
      namespace: props.namespace,
      pod: selectedPod.value,
      container: selectedContainer.value,
      previous: instance.value === 'previous',
      tail: tail.value,
    }, request.signal);
    if (!request.signal.aborted) {
      logs.value = result;
      loadedAt.value = new Date().toLocaleTimeString('zh-CN', { hour12: false });
      await nextTick();
      if (viewport.value) viewport.value.scrollTop = viewport.value.scrollHeight;
    }
  } catch (reason) {
    if (!request.signal.aborted) {
      error.value = reason instanceof ApiError ? reason.message : '未取得容器日志，请检查 Pod 状态与权限';
    }
  } finally {
    if (pending.value === request) pending.value = undefined;
  }
}

async function openForPod(podName: string) {
  const target = props.pods.find(p => p.name === podName);
  if (!target) return;
  selectedPod.value = target.name;
  const list = target.containers ?? [];
  selectedContainer.value = list[0]?.name ?? '';
  await nextTick();
  root.value?.scrollIntoView?.({ behavior: 'smooth', block: 'start' });
  if (selectedContainer.value) {
    void fetchLogs();
  }
}

async function copyLogs() {
  const text = filteredLines.value.join('\n');
  if (!text) return;
  try {
    await navigator.clipboard.writeText(text);
    ElMessage.success('已复制当前日志内容');
  } catch {
    ElMessage.warning('无法访问剪贴板，请手动选中复制');
  }
}

defineExpose({ openForPod });
</script>

<template>
  <section ref="root" class="panel log-window" data-section="pod-log-window" aria-label="Pod 日志窗口">
    <header class="panel-head window-head">
      <div class="title-group">
        <h2>Pod 日志窗口</h2>
        <span class="muted text-xs">
          {{ namespace }} · 按需拉取，最多 200 行 / 64 KiB
          <template v-if="loadedAt"> · 最近读取 {{ loadedAt }}</template>
        </span>
      </div>
      <div class="window-actions">
        <el-button size="small" :disabled="!filteredLines.length" aria-label="复制窗口日志" @click="copyLogs">复制</el-button>
        <el-button size="small" aria-label="切换日志窗口高度" @click="expanded = !expanded">
          {{ expanded ? '恢复高度' : '放大窗口' }}
        </el-button>
      </div>
    </header>

    <div v-if="!pods.length" class="empty-state">当前命名空间暂无可查看日志的 Pod。</div>
    <template v-else>
      <div class="toolbar">
        <label class="field pod-field">Pod
          <select v-model="selectedPod" aria-label="日志窗口 Pod" :disabled="!!pending">
            <option v-for="pod in pods" :key="pod.name" :value="pod.name">
              {{ pod.name }} ({{ pod.phase }})
            </option>
          </select>
        </label>
        <label class="field container-field">容器
          <select v-model="selectedContainer" aria-label="日志窗口容器" :disabled="!!pending || !containers.length">
            <option v-if="!containers.length" value="">无容器</option>
            <option v-for="item in containers" :key="item.name" :value="item.name">
              {{ item.name }}{{ item.init ? ' (init)' : '' }}
            </option>
          </select>
        </label>
        <label class="field compact-field">实例
          <select v-model="instance" aria-label="日志窗口实例" :disabled="!!pending">
            <option value="current">当前实例</option>
            <option value="previous">上一次实例</option>
          </select>
        </label>
        <label class="field compact-field">行数
          <select v-model.number="tail" aria-label="日志窗口行数" :disabled="!!pending">
            <option :value="60">最近 60 行</option>
            <option :value="100">最近 100 行</option>
            <option :value="200">最近 200 行</option>
          </select>
        </label>
        <div class="toolbar-buttons">
          <el-button type="primary" :loading="!!pending" :disabled="!selectedPod || !selectedContainer || !!pending"
            aria-label="拉取窗口日志" @click="fetchLogs">
            {{ pending ? '读取中' : logs ? '刷新日志' : '读取日志' }}
          </el-button>
          <el-button v-if="logs || error || pending" aria-label="清空窗口日志" @click="clearLogs">
            {{ pending ? '取消' : '清空' }}
          </el-button>
        </div>
      </div>

      <div class="filter-bar">
        <input v-model="keyword" type="search" class="keyword-input" aria-label="搜索窗口日志"
          placeholder="在已读取的日志中筛选关键词…" :disabled="!logs?.lines.length" />
        <label class="wrap-toggle">
          <input v-model="wrap" type="checkbox" />
          <span>自动换行</span>
        </label>
        <span v-if="logs" class="muted text-xs stat">
          显示 {{ filteredLines.length }} / {{ logs.lines.length }} 行
          <strong v-if="logs.truncated" class="truncated"> · 已截断</strong>
        </span>
      </div>

      <p v-if="error" class="error-banner" role="alert">{{ error }}</p>

      <div ref="viewport" class="console mono" :class="{ expanded, nowrap: !wrap }" tabindex="0" role="region"
        aria-label="Pod 日志输出">
        <p v-if="pending" class="console-hint" role="status">正在读取 {{ selectedPod }} / {{ selectedContainer }} 日志…</p>
        <p v-else-if="!logs" class="console-hint">
          选择 Pod 和容器后点击「读取日志」，或直接点击上方 Pod 列表右侧的「日志」按钮快速查看。
        </p>
        <p v-else-if="!logs.lines.length" class="console-hint" role="status">该容器实例暂无日志输出。</p>
        <p v-else-if="!filteredLines.length" class="console-hint">没有匹配「{{ keyword }}」的日志行。</p>
        <div v-else class="log-lines">
          <div v-for="(line, index) in filteredLines" :key="index" class="log-line">
            <span class="line-no" aria-hidden="true">{{ index + 1 }}</span>
            <span class="line-text">{{ line }}</span>
          </div>
        </div>
      </div>
    </template>
  </section>
</template>

<style scoped>
.log-window { overflow: hidden; }
.window-head { flex-wrap: wrap; gap: 10px; }
.title-group { display: flex; flex-wrap: wrap; align-items: baseline; gap: 6px 12px; }
.window-actions { display: flex; align-items: center; gap: 8px; }
.window-actions .el-button { margin: 0; }
.toolbar {
  display: grid;
  grid-template-columns: minmax(0, 1.8fr) minmax(0, 1.1fr) minmax(110px, .8fr) minmax(110px, .8fr) auto;
  gap: 12px;
  align-items: end;
  padding: 14px 18px 10px;
}
.field { display: grid; gap: 5px; min-width: 0; color: var(--muted); font-size: .78rem; }
.field select, .keyword-input {
  width: 100%;
  min-width: 0;
  min-height: 36px;
  padding: 6px 10px;
  border: 1px solid var(--line);
  border-radius: var(--control-radius);
  background: var(--soft);
  color: var(--ink);
  font-size: .85rem;
}
.toolbar-buttons { display: flex; align-items: center; gap: 8px; }
.toolbar-buttons .el-button { margin: 0; min-height: 36px; }
.filter-bar {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 10px 14px;
  padding: 0 18px 12px;
}
.keyword-input { flex: 1 1 240px; min-height: 34px; }
.wrap-toggle { display: inline-flex; align-items: center; gap: 6px; color: var(--muted); font-size: .8rem; cursor: pointer; user-select: none; }
.stat { margin-left: auto; font-variant-numeric: tabular-nums; }
.truncated { color: var(--warning); font-weight: 600; }
.error-banner {
  margin: 0 18px 12px;
  padding: 10px 12px;
  border-radius: var(--control-radius);
  background: var(--danger-soft, rgba(220, 38, 38, .08));
  color: var(--danger, #dc2626);
  font-size: .85rem;
}
.console {
  border-top: 1px solid var(--line);
  background: #0f172a;
  color: #e2e8f0;
  height: 320px;
  overflow: auto;
  padding: 12px 0;
  font-size: .8125rem;
  line-height: 1.65;
  overscroll-behavior: contain;
}
.console.expanded { height: min(68vh, 640px); }
.console-hint { padding: 36px 20px; text-align: center; color: #94a3b8; font-family: inherit; }
.log-lines { min-width: 100%; }
.log-line {
  display: grid;
  grid-template-columns: 44px minmax(0, 1fr);
  gap: 10px;
  padding: 1px 16px 1px 10px;
}
.log-line:hover { background: rgba(148, 163, 184, .12); }
.line-no { color: #64748b; text-align: right; user-select: none; font-variant-numeric: tabular-nums; }
.line-text { white-space: pre-wrap; overflow-wrap: anywhere; }
.console.nowrap .line-text { white-space: pre; overflow-wrap: normal; }
@media (max-width: 980px) {
  .toolbar { grid-template-columns: repeat(2, minmax(0, 1fr)); }
  .toolbar-buttons { grid-column: 1 / -1; }
}
@media (max-width: 600px) {
  .toolbar { grid-template-columns: minmax(0, 1fr); padding: 12px 14px 8px; }
  .filter-bar { padding: 0 14px 10px; }
  .stat { margin-left: 0; }
}
</style>
