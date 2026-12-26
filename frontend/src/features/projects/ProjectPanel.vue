<script setup lang="ts">
import { computed, onBeforeUnmount, ref, shallowRef } from 'vue';
import { api } from '../../app/api';
import type { HostRead } from '../assets/types';
import type { ApplicationRead } from '../applications/types';
import ReleaseHistory from '../deployments/ReleaseHistory.vue';
import type { ProjectStatus } from './api';
import ProjectFiles from './ProjectFiles.vue';

const props = defineProps<{ app: ApplicationRead; host: HostRead }>();
const emit = defineEmits<{ writing: [state: boolean]; dirty: [state: boolean] }>();
const current = ref(props.app.active_version);
const stale = computed(() => current.value !== props.app.active_version);
const historyOpen = ref(false);
const status = shallowRef<ProjectStatus>();
const issue = ref('');
const reading = ref(false);
const request = new AbortController();
const target = computed(() => ({ host_id: props.host.id, fingerprint: props.host.host_key_fingerprint || '', version: props.app.active_version }));
onBeforeUnmount(() => { request.abort(); emit('writing', false); });
function activated(version: number) {
  // History can discover another console's deployment. Never rebase an open editor implicitly.
  current.value = version;
  request.abort();
  status.value = undefined;
  issue.value = '';
}
async function loadStatus() {
  if (stale.value || reading.value || !target.value.fingerprint) return;
  reading.value = true;
  issue.value = '';
  status.value = undefined;
  try {
    const result = await api.projectStatus(props.app.id, target.value, request.signal);
    if (!request.signal.aborted) status.value = result;
  } catch (e) {
    if (!request.signal.aborted) issue.value = e instanceof Error ? e.message : '无法取得服务状态';
  } finally { reading.value = false; }
}
</script>

<template>
  <section class="panel [overflow-wrap:anywhere]">
    <header class="panel-head">
      <h2>{{ app.name }} · {{ current ? `v${current}` : '尚未发布' }}</h2>
      <RouterLink :to="{ path: '/apps', query: { appId: app.id } }">编辑与发布</RouterLink>
    </header>
    <div class="p-4 space-y-3">
      <p v-if="!target.fingerprint" class="text-[var(--warning)]">要读取远端数据，请到 <RouterLink to="/assets">基础设施</RouterLink> 核对主机指纹。</p>
      <div v-else class="flex items-center justify-between flex-wrap gap-3">
        <p class="muted text-sm">{{ host.name }} · {{ host.ip }}:{{ host.port }}<br>{{ target.fingerprint }}</p>
        <el-button :loading="reading" :disabled="stale" @click="loadStatus">读取服务状态</el-button>
      </div>
      <p v-if="stale" role="alert" class="text-[var(--warning)]">项目版本已变更，请点击「刷新项目」后再操作。如有草稿，请先复制内容并放弃修改。</p>
      <p v-if="issue" class="text-[var(--danger)]" role="alert">{{ issue }}</p>
      <template v-if="status">
        <p v-if="!status.containers.length" class="muted">未找到带此项目标签的容器。</p>
        <div v-for="row in status.containers" :key="row.name" class="flex items-center justify-between flex-wrap gap-2 border-t border-[var(--line)] py-2">
          <div><strong>{{ row.service }} · {{ row.name }}</strong><p class="muted text-sm">{{ row.image }} · {{ row.state }} · {{ row.status }}</p></div>
          <RouterLink :to="{ path: '/logs', query: { hostId: host.id, container: row.name } }">查看日志</RouterLink>
        </div>
        <p v-if="status.more" class="muted">仅展示前 200 个容器。</p>
      </template>
      <details @toggle="historyOpen = ($event.currentTarget as HTMLDetailsElement).open">
        <summary>发布记录与脱敏差异</summary>
        <ReleaseHistory v-if="historyOpen" :app-id="app.id" :active-version="current" @activated="activated" />
      </details>
    </div>
  </section>
  <ProjectFiles v-if="target.fingerprint" :app="app" :target="target" :host="host" :stale="stale"
    @writing="emit('writing', $event)" @dirty="emit('dirty', $event)" />
</template>

<style scoped>
a, summary { color:var(--accent); font-size:.875rem; cursor:pointer }
summary { padding-block:6px }
</style>
