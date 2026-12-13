<script setup lang="ts">
import { onBeforeUnmount, ref, watch } from 'vue';
import { api } from '../../app/api';
import type { ReleaseRead } from '../deployments/types';
import type { IncidentState } from './types';
import { localTime } from './labels';

const props = defineProps<{ appId: string; name?: string; state: IncidentState }>();
const labels = { succeeded: '已下发', failed: '发布失败', rolled_back: '已回滚' };
const releases = ref<ReleaseRead[]>([]);
const loading = ref(false);
const error = ref('');
let revision = 0;
async function load() {
  const current = ++revision;
  error.value = '';
  loading.value = true;
  try {
    const list = await api.listReleases(props.appId);
    if (current === revision) releases.value = list.slice(0, 3);
  } catch (err) {
    if (current === revision) error.value = err instanceof Error ? err.message : String(err);
  } finally {
    if (current === revision) loading.value = false;
  }
}
watch(() => props.appId, () => {
  releases.value = [];
  void load();
}, { immediate: true });
watch(() => props.state, (state) => {
  if (state === 'Resolved' || state === 'Escalated') void load();
});
onBeforeUnmount(() => { ++revision; });
</script>

<template>
  <section class="panel">
    <div class="panel-head flex-wrap gap-2">
      <h2>关联应用 · 近期发布</h2>
      <a :href="`/apps?appId=${encodeURIComponent(appId)}`" class="text-[var(--accent)] underline underline-offset-2">查看 {{ name || appId }} 发布记录</a>
    </div>
    <p v-if="error" role="alert" class="p-4 text-[var(--danger)]">发布记录加载失败：{{ error }} <el-button @click="load">重试</el-button></p>
    <div v-else-if="!releases.length" class="muted p-4" role="status">{{ loading ? '正在加载发布记录…' : '此应用暂无发布记录' }}</div>
    <div v-for="release in releases" :key="release.id" class="flex flex-wrap items-baseline gap-x-4 gap-y-1 border-b border-[var(--line)] px-4 py-3 text-sm last:border-b-0">
      <strong class="mono">v{{ release.version }}</strong>
      <span :class="{ 'text-[var(--danger)]': release.status === 'failed' }">{{ labels[release.status] }}</span>
      <span v-if="release.health" :class="{ 'text-[var(--danger)]': release.health.healthy === false }">
        {{ release.health.healthy === true ? '复检通过' : release.health.healthy === false ? '复检异常' : '未验证' }}
      </span>
      <time class="muted">{{ localTime(release.created_at) }}</time>
      <span>{{ release.operator }}</span><span class="muted">{{ release.note }}</span>
    </div>
  </section>
</template>
