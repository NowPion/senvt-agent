<script setup lang="ts">
import { computed, ref, shallowRef, watch } from 'vue';
import { api } from '../../app/api';
import type { ContainerLogsResponse } from './types';

const props = defineProps<{ hostId: string; hostName: string; container: string }>();
defineEmits<{ close: [] }>();
const visible = ref(true);
const tail = ref(150);
const filter = ref('');
const revision = ref(0);
const result = shallowRef<ContainerLogsResponse>();
const errorText = ref('');
const loading = ref(false);
const output = computed(() => {
  const text = result.value?.logs ?? '';
  const keyword = filter.value.trim().toLowerCase();
  if (!keyword) return text;
  return text.split('\n').filter((line) => line.toLowerCase().includes(keyword)).join('\n');
});

watch([tail, revision], async ([lines], _, onCleanup) => {
  let current = true;
  onCleanup(() => { current = false; });
  result.value = undefined;
  errorText.value = '';
  loading.value = true;
  try {
    const response = await api.getContainerLogs(props.hostId, props.container, lines);
    if (current) result.value = response;
  } catch (error) {
    if (current) errorText.value = error instanceof Error ? error.message : '日志加载失败';
  } finally {
    if (current) loading.value = false;
  }
}, { immediate: true });
</script>

<template>
  <el-drawer v-model="visible" title="容器日志" size="min(820px, 100%)" @closed="$emit('close')">
    <div class="space-y-4">
      <div class="flex flex-wrap justify-between gap-2 break-all">
        <strong>{{ hostName }} / {{ container }}</strong>
        <span v-if="result" class="muted text-xs">采集于 {{ new Date(result.collected_at).toLocaleString('zh-CN') }}</span>
      </div>
      <div class="flex flex-wrap items-center gap-2">
        <el-input v-model="filter" aria-label="日志关键词" placeholder="过滤日志关键词" clearable style="flex: 1 1 200px" />
        <el-select v-model="tail" aria-label="日志行数" style="width: 142px">
          <el-option v-for="n in [100, 150, 300, 500]" :key="n" :value="n" :label="`最近 ${n} 行`" />
        </el-select>
        <el-button :loading="loading" type="primary" @click="revision++">刷新日志</el-button>
        <RouterLink class="text-[var(--accent)] font-medium" :to="{ path: '/logs', query: { hostId, container } }">在日志中心跟踪</RouterLink>
      </div>
      <el-alert v-if="errorText" :title="errorText" type="error" :closable="false" />
      <div v-else-if="loading" class="empty-state" role="status">正在读取日志…</div>
      <pre v-else-if="output" class="code-panel whitespace-pre-wrap break-all">{{ output }}</pre>
      <div v-else class="empty-state">{{ result?.logs ? '未找到匹配的日志行' : '容器暂无日志输出' }}</div>
    </div>
  </el-drawer>
</template>
