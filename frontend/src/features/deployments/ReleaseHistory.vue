<script setup lang="ts">
import { computed, ref } from 'vue';
import type { ReleaseRead } from './types';
import HealthResult from './HealthResult.vue';

const props = defineProps<{
  releases: ReleaseRead[];
  activeVersion: number;
  disabled: boolean;
}>();
defineEmits<{ rollback: [release: ReleaseRead] }>();

const statusLabels = { succeeded: '已下发', failed: '发布失败', rolled_back: '已回滚' };
const expandedId = ref('');
const stableVersion = computed(() => props.releases.find((release) =>
  release.status === 'succeeded' && release.health?.healthy === true,
)?.version);
</script>

<template>
  <ol class="history">
    <li v-for="release in releases" :key="release.id" class="space-y-2 px-4 py-4 sm:px-5">
      <div class="flex flex-wrap items-center justify-between gap-2">
        <div class="flex flex-wrap items-center gap-2">
          <strong class="mono text-base">v{{ release.version }}</strong>
          <el-tag v-if="release.version === activeVersion" size="small">当前</el-tag>
          <el-tag v-if="release.version === stableVersion" size="small" type="success">最近验证健康</el-tag>
          <span :class="{ failed: release.status === 'failed' }">{{ statusLabels[release.status] }}</span>
          <span v-if="release.rollback_from_version" class="muted">恢复自 v{{ release.rollback_from_version }}</span>
        </div>
        <el-button
          v-if="release.status === 'succeeded' && release.version !== activeVersion"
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
        @click="expandedId = expandedId === release.id ? '' : release.id"
      >{{ expandedId === release.id ? '收起' : '查看' }}脱敏差异与清单</button>
      <div v-if="expandedId === release.id">
        <pre v-if="release.artifact_unified_diff" class="code-panel">{{ release.artifact_unified_diff }}</pre>
        <p v-else class="muted py-2">与上个成功版本相比，清单无差异。</p>
        <p class="muted my-2">v{{ release.version }} 脱敏清单</p>
        <pre class="code-panel">{{ release.masked_artifact }}</pre>
      </div>
    </li>
  </ol>
</template>

<style scoped>
.history { font-size: 14px; overflow-wrap: anywhere; }
.history > li + li { border-top: 1px solid var(--line); }
.failed { color: var(--danger); }
.show-diff { cursor: pointer; color: var(--accent); font-size: 13px; line-height: 28px; }
.show-diff:hover { text-decoration: underline; }
pre { max-height: 24rem; overflow: auto; white-space: pre; }
</style>
