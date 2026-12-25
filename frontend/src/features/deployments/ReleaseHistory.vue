<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, shallowRef } from 'vue';
import { api } from '../../app/api';
import type { ReleasePage, ReleaseRead, ReleaseSummary } from './types';
import HealthResult from './HealthResult.vue';

const props = defineProps<{ appId: string; activeVersion: number; allowRollback?: boolean; disabled?: boolean }>();
const emit = defineEmits<{ rollback: [release: ReleaseSummary]; activated: [version: number] }>();
const statusLabels = { succeeded: '已下发', failed: '发布失败', rolled_back: '已回滚' };
const page = shallowRef<ReleasePage>();
const list = ref<HTMLOListElement>();
const loading = ref(true);
const error = ref('');
const ready = computed(() => !loading.value && !error.value);
const cursors = ref<number[]>([]);
const stableVersion = ref<number>();
const expandedId = ref('');
const detail = shallowRef<ReleaseRead>();
const detailError = ref('');
let historyRequest: AbortController | undefined;
let detailRequest: AbortController | undefined;

function collapse() {
  detailRequest?.abort();
  expandedId.value = '';
  detail.value = undefined;
  detailError.value = '';
}

async function expand(release: ReleaseSummary) {
  collapse();
  const active = new AbortController();
  detailRequest = active;
  expandedId.value = release.id;
  try {
    const data = await api.getRelease(props.appId, release.version, active.signal);
    if (active.signal.aborted) return;
    if (data.id !== release.id || data.app_id !== props.appId) throw new Error('版本记录已变化，请刷新发布历史');
    detail.value = data;
  } catch (reason) {
    if (!active.signal.aborted) detailError.value = reason instanceof Error ? reason.message : '加载版本详情失败';
  }
}

async function loadHistory(direction: 'latest' | 'older' | 'previous' = 'latest') {
  // Move the pane before replacing a long page with a much shorter one.
  if (direction !== 'latest') list.value?.scrollIntoView?.({ block: 'start' });
  historyRequest?.abort();
  collapse();
  const active = new AbortController();
  historyRequest = active;
  loading.value = true;
  error.value = '';
  const before = direction === 'older' ? page.value?.items.at(-1)?.version
    : direction === 'previous' ? cursors.value.at(-2) : undefined;
  try {
    const data = await api.listReleases(props.appId, active.signal, before);
    if (active.signal.aborted) return;
    if (direction === 'older' && before) cursors.value.push(before);
    else if (direction === 'previous') cursors.value.pop();
    else cursors.value.length = 0;
    if (!before) stableVersion.value = undefined;
    stableVersion.value ??= data.items.find(item => item.status === 'succeeded' && item.health?.healthy === true)?.version;
    page.value = data;
    if (data.active_version !== props.activeVersion) emit('activated', data.active_version);
  } catch (reason) {
    if (!active.signal.aborted) error.value = reason instanceof Error ? reason.message : '加载版本记录失败';
  } finally {
    if (!active.signal.aborted) loading.value = false;
  }
}

onMounted(loadHistory);
onBeforeUnmount(() => {
  historyRequest?.abort();
  detailRequest?.abort();
});
defineExpose({ loadHistory, loading, ready });
</script>

<template>
  <div v-if="allowRollback" class="panel-head">
    <h2>发布历史</h2>
    <span v-if="ready && page" class="muted text-[13px]">第 {{ cursors.length + 1 }} 页 · {{ page.items.length }} 个版本</span>
  </div>
  <div v-if="loading" class="empty-state" role="status">正在加载版本记录…</div>
  <div v-else-if="error" class="empty-state" role="alert">
    <p class="mb-2">发布历史加载失败 · {{ error }}</p>
    <el-button @click="loadHistory()">重试</el-button>
  </div>
  <div v-else-if="!page?.items.length" class="empty-state">还没有发布记录。{{ allowRollback ? '点击「发布新版本」编辑首份清单。' : '' }}</div>
  <ol v-else ref="list" class="history">
    <li v-for="release in page.items" :key="release.id" class="space-y-2 px-4 py-4 sm:px-5">
      <div class="flex flex-wrap items-center justify-between gap-2">
        <div class="flex flex-wrap items-center gap-2">
          <strong class="mono text-base">v{{ release.version }}</strong>
          <el-tag v-if="release.version === activeVersion" size="small">当前</el-tag>
          <el-tag v-if="release.version === stableVersion" size="small" type="success">最近验证健康</el-tag>
          <span :class="{ failed: release.status === 'failed' }">{{ statusLabels[release.status] }}</span>
          <span v-if="release.rollback_from_version" class="muted">恢复自 v{{ release.rollback_from_version }}</span>
        </div>
        <el-button
          v-if="allowRollback && release.status === 'succeeded' && release.version !== activeVersion"
          :disabled="disabled || release.health?.healthy === false" @click="$emit('rollback', release)"
        >回滚到 v{{ release.version }}</el-button>
      </div>
      <p v-if="release.note" class="whitespace-pre-wrap">{{ release.note }}</p>
      <p class="muted flex flex-wrap gap-x-3 text-[13px]">
        <span>操作人 {{ release.operator }}</span>
        <time :datetime="release.created_at">{{ new Date(release.created_at).toLocaleString('zh-CN') }}</time>
      </p>
      <HealthResult label="发布后检查" :check="release.health" />
      <div v-if="Object.keys(release.secret_change_flags).length" class="muted flex flex-wrap gap-2 text-xs">
        <span>密钥变更</span>
        <span v-for="(flag, key) in release.secret_change_flags" :key="key" class="mono">
          {{ key }} {{ flag === '<SECRET_CHANGED>' ? '已变更' : flag === '<SECRET_UNCHANGED>' ? '未变更' : flag }}
        </span>
      </div>
      <button
        type="button" class="show-diff" :aria-expanded="expandedId === release.id"
        @click="expandedId === release.id ? collapse() : expand(release)"
      >{{ expandedId === release.id ? '收起' : '查看' }}脱敏差异与清单</button>
      <div v-if="expandedId === release.id">
        <p v-if="detailError" role="alert" class="text-[var(--danger)]">
          {{ detailError }} <el-button @click="expand(release)">重试</el-button>
        </p>
        <p v-else-if="!detail" role="status" class="muted">正在加载版本详情…</p>
        <template v-else>
          <pre v-if="detail.artifact_unified_diff" class="code-panel">{{ detail.artifact_unified_diff }}</pre>
          <p v-else class="muted py-2">与上个成功版本相比，清单无差异。</p>
          <p class="muted my-2">v{{ release.version }} 脱敏清单</p>
          <pre class="code-panel">{{ detail.masked_artifact }}</pre>
        </template>
      </div>
    </li>
  </ol>
  <nav v-if="ready && (cursors.length || page?.has_more)" aria-label="发布历史翻页" class="flex flex-wrap justify-end gap-2 p-4">
    <el-button v-if="cursors.length" :disabled="disabled" @click="loadHistory('previous')">上一页</el-button>
    <el-button v-if="page?.has_more" :disabled="disabled" @click="loadHistory('older')">更早版本</el-button>
  </nav>
</template>

<style scoped>
.history { font-size: 14px; overflow-wrap: anywhere; }
.history > li + li { border-top: 1px solid var(--line); }
.failed { color: var(--danger); }
.show-diff { cursor: pointer; color: var(--accent); font-size: 13px; line-height: 28px; }
.show-diff:hover { text-decoration: underline; }
pre { max-height: 24rem; overflow: auto; white-space: pre; }
</style>
