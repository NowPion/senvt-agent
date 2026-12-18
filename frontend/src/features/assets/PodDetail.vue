<script setup lang="ts">
import { onBeforeUnmount, ref, shallowRef, watch } from 'vue';
import { api } from '../../app/api';
import { ApiError } from '../../shared/api/http';
import type { ClusterOverview, PodLog } from './types';

const props = defineProps<{ clusterId: string; namespace: string; pod: ClusterOverview['pods']['items'][number] }>();
const container = ref('');
const instance = ref('current');
const logs = shallowRef<PodLog>();
const pending = shallowRef<AbortController>();
const error = ref('');
function reset() {
  pending.value?.abort();
  pending.value = undefined;
  logs.value = undefined;
  error.value = '';
}
watch([container, instance], reset, { flush: 'sync' });
onBeforeUnmount(reset);
async function readLogs() {
  if (!container.value || pending.value) return;
  reset();
  const request = new AbortController();
  pending.value = request;
  try {
    const result = await api.readPodLogs(props.clusterId, {
      namespace: props.namespace, pod: props.pod.name, container: container.value, previous: instance.value === 'previous', tail: 60,
    }, request.signal);
    if (!request.signal.aborted) logs.value = result;
  } catch (reason) {
    if (!request.signal.aborted) error.value = reason instanceof ApiError ? reason.message : '未取得容器日志';
  } finally {
    if (pending.value === request) pending.value = undefined;
  }
}
</script>

<template>
  <div class="pod-detail">
    <p v-if="!pod.containers?.length" class="muted">暂无容器明细，请重新读取总览。</p>
    <template v-else>
      <div v-for="item in pod.containers" :key="item.name" class="state">
        <strong>{{ item.name }}</strong><span v-if="item.init">初始化</span>
        <span>{{ item.ready === null ? '就绪未确认' : item.ready ? '就绪' : '未就绪' }}</span>
        <span>重启 {{ item.restarts ?? '—' }}</span>
        <span v-if="item.reason" class="reason">{{ item.reason }}</span>
        <span v-if="item.previous_reason">上次终止：{{ item.previous_reason }}</span>
        <span v-if="item.exit_code != null">退出码 {{ item.exit_code }}</span>
      </div>
      <div class="controls">
        <select v-model="container" aria-label="日志容器">
          <option value="" disabled>选择容器</option>
          <option v-for="item in pod.containers" :key="item.name" :value="item.name">{{ item.name }}</option>
        </select>
        <select v-model="instance" aria-label="日志实例">
          <option value="current">当前实例</option><option value="previous">上一次实例</option>
        </select>
        <el-button :loading="!!pending" :disabled="!container || !!pending" aria-label="读取容器日志" @click="readLogs">读取日志</el-button>
        <el-button v-if="logs || error || pending" @click="reset">{{ pending ? '取消' : '清空' }}</el-button>
      </div>
      <p class="muted text-xs">最近 60 行，最多 64 KiB。仅此页查看，不发送给助手。</p>
      <p v-if="error" role="alert">{{ error }}</p>
      <template v-if="logs">
        <p v-if="logs.truncated" class="reason">日志已截断</p>
        <pre v-if="logs.lines.length" class="code-panel">{{ logs.lines.join('\n') }}</pre>
        <p v-else role="status">该实例暂无日志</p>
      </template>
    </template>
  </div>
</template>

<style scoped>
.pod-detail { text-align: left; display: grid; grid-template-columns: minmax(0, 1fr); gap: 10px; white-space: normal; }
.state, .controls { display: flex; flex-wrap: wrap; gap: 6px 12px; align-items: center; overflow-wrap: anywhere; }
.state strong { font-family: monospace; }
select { max-width: 100%; padding: 6px 8px; background: var(--soft); border: 1px solid var(--line); border-radius: var(--control-radius); color: inherit; }
.controls .el-button { margin: 0; }
.reason, [role="alert"] { color: var(--warning); }
pre { max-height: 260px; overflow: auto; white-space: pre-wrap; overflow-wrap: anywhere; }
</style>
