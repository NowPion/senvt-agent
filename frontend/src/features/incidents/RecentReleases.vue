<script setup lang="ts">
import type { IncidentDetailRead } from './types';
import { localTime } from './labels';

defineProps<{ incident: IncidentDetailRead; name?: string }>();
const labels = { succeeded: '已下发', failed: '发布失败', rolled_back: '已回滚' };
</script>

<template>
  <section class="panel">
    <div class="panel-head flex-wrap gap-2">
      <h2>故障关联发布</h2>
      <a v-if="incident.app_id" :href="`/apps?appId=${encodeURIComponent(incident.app_id)}`" class="text-[var(--accent)] underline underline-offset-2">查看 {{ name || incident.app_id }} 发布记录</a>
    </div>
    <p class="muted p-4 text-sm">故障前两小时至{{ incident.resolved_at ? '故障结束' : '当前' }}，最多显示最近 10 条。{{ !incident.snapshot ? '旧记录没有保存当时版本。' : '' }}</p>
    <p v-if="!incident.related_releases?.length" class="muted px-4 pb-4" role="status">此时间段暂无发布记录</p>
    <div v-for="release in incident.related_releases" :key="release.version" class="flex flex-wrap items-baseline gap-x-4 gap-y-1 border-t border-[var(--line)] px-4 py-3 text-sm">
      <strong class="mono">v{{ release.version }}</strong>
      <strong v-if="release.version === incident.snapshot?.version" class="text-[var(--accent)]">故障发生时版本</strong>
      <span v-else-if="Date.parse(release.created_at) > Date.parse(incident.created_at)">故障后发布</span>
      <span :class="{ 'text-[var(--danger)]': release.status === 'failed' }">{{ labels[release.status] }}</span>
      <span :class="{ 'text-[var(--danger)]': release.healthy === false }">
        {{ release.healthy === true ? '复检通过' : release.healthy === false ? '复检异常' : '未验证' }}
      </span>
      <time class="muted">{{ localTime(release.created_at) }}</time>
      <span class="muted">{{ release.note }}</span>
    </div>
  </section>
</template>
