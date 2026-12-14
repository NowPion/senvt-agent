<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, shallowRef, watch } from 'vue';
import { useRoute, useRouter } from 'vue-router';
import { api } from '../app/api';
import type { HostRead } from '../features/assets/types';
import type { HostLiveSnapshot } from '../features/host-ops/types';
import HostMetrics from '../features/host-ops/HostMetrics.vue';
import ContainerList from '../features/host-ops/ContainerList.vue';
import HostDiagnostics from '../features/host-ops/HostDiagnostics.vue';

const hostTools = [
  { path: '/terminal', label: 'SSH 终端' }, { path: '/logs', label: '实时日志' }, { path: '/monitor', label: '监控大盘' },
  { path: '/projects', label: 'Compose 与文件' },
];
const route = useRoute();
const router = useRouter();
const hosts = shallowRef<HostRead[]>([]);
const loadingHosts = ref(true);
const hostsError = ref('');
const automatic = ref(false);
const snapshot = shallowRef<HostLiveSnapshot>();
const collecting = ref(false);
const collectionError = ref('');
const revision = ref(0);
let active = true;
onBeforeUnmount(() => { active = false; });

const selected = computed(() => {
  const id = route.query.hostId;
  if (id !== undefined) return hosts.value.find((host) => host.id === id);
  return hosts.value.find((host) => host.host_key_fingerprint) ?? hosts.value[0];
});

async function loadHosts() {
  loadingHosts.value = true;
  hostsError.value = '';
  try {
    const result = await api.listHosts();
    if (!active) return;
    hosts.value = result;
    if (route.path === '/hosts' && route.query.hostId === undefined && selected.value) {
      void router.replace({ query: { ...route.query, hostId: selected.value.id } });
    }
  } catch (error) {
    hostsError.value = error instanceof Error ? error.message : '无法加载主机列表';
  } finally {
    loadingHosts.value = false;
  }
}

function selectHost(hostId: string) {
  void router.push({ path: '/hosts', query: { ...route.query, hostId } });
}

function refresh() {
  revision.value++;
}

watch([() => selected.value?.id, revision], async ([hostId], previous, onCleanup) => {
  if (hostId !== previous[0]) snapshot.value = undefined;
  collectionError.value = '';
  collecting.value = !!hostId;
  if (!hostId) return;
  let current = true;
  onCleanup(() => { current = false; });
  try {
    const result = await api.getHostLive(hostId);
    if (result.host_id !== hostId) throw new Error('采集结果与目标主机不一致，请重新采集');
    if (current) snapshot.value = result;
  } catch (error) {
    if (!current) return;
    snapshot.value = undefined;
    collectionError.value = error instanceof Error ? error.message : '无法采集主机状态';
  } finally {
    if (current) collecting.value = false;
  }
});

watch([automatic, () => selected.value?.id], ([enabled, id], _, onCleanup) => {
  if (!enabled || !id) return;
  const timer = window.setInterval(() => {
    if (!collecting.value && !document.hidden) refresh();
  }, 15000);
  onCleanup(() => window.clearInterval(timer));
});

function askCopilot(prompt: string) {
  if (!selected.value) return;
  void router.push({ path: '/workbench', query: { mode: 'copilot', hostId: selected.value.id, prompt } });
}

onMounted(loadHosts);
</script>

<template>
  <div class="space-y-4">
    <header class="page-head">
      <div>
        <h1>主机运维</h1>
        <p>选择主机，查看资源、容器和进程的最近一次采集结果。</p>
      </div>
      <el-button @click="router.push('/assets')">管理主机资产</el-button>
    </header>

    <section v-if="loadingHosts" class="panel empty-state" role="status">正在加载主机列表…</section>
    <section v-else-if="hostsError" class="panel empty-state space-y-3">
      <p role="alert">主机列表加载失败 · {{ hostsError }}</p>
      <el-button @click="loadHosts">重试</el-button>
    </section>
    <section v-else-if="!hosts.length" class="panel empty-state space-y-3">
      <h2 class="font-semibold text-base">尚未接入 SSH 主机</h2>
      <p>在资产页保存主机信息并完成连通探测后，回到这里查看采集结果。</p>
      <el-button type="primary" @click="router.push('/assets')">前往接入主机</el-button>
    </section>
    <template v-else>
      <section class="panel flex flex-wrap items-center gap-3 p-4">
        <el-select :model-value="selected?.id" filterable aria-label="选择目标主机" placeholder="选择目标主机"
          style="flex: 1 1 280px; min-width: 0" @change="selectHost">
          <el-option v-for="host in hosts" :key="host.id" :value="host.id"
            :label="`${host.name} · ${host.ip}:${host.port} · ${host.env.toUpperCase()}`" />
        </el-select>
        <el-checkbox v-model="automatic" :disabled="!selected">每 15 秒刷新</el-checkbox>
        <div v-if="selected" class="flex flex-wrap items-center gap-x-4 text-sm font-medium text-[var(--accent)]">
          <RouterLink v-for="tool in hostTools"
            :key="tool.path" class="inline-flex min-h-11 items-center hover:underline" :to="{ path: tool.path, query: { hostId: selected.id } }">{{ tool.label }}</RouterLink>
        </div>
        <div class="flex flex-wrap gap-2">
          <el-button :loading="collecting" :disabled="!selected" @click="refresh">刷新数据</el-button>
          <el-button type="primary" :disabled="!selected" @click="askCopilot('全面巡检这台服务器的负载、内存、磁盘、Docker 容器和业务端口是否健康')">AI 巡检</el-button>
        </div>
      </section>
      <el-alert v-if="!selected" title="未找到链接中的主机，请重新选择目标主机。" type="warning" show-icon :closable="false" />
      <section v-else-if="collectionError" class="panel empty-state space-y-3">
        <p role="alert">{{ selected.name }} 采集失败 · {{ collectionError }}</p>
        <p>可前往资产页检查主机配置和连通性。</p>
        <el-button @click="refresh">重新采集</el-button>
      </section>
      <section v-else-if="!snapshot" role="status" class="panel empty-state">正在采集 {{ selected.name }} 的状态…</section>
      <template v-else :key="snapshot.host_id">
        <HostMetrics :snapshot="snapshot" />
        <ContainerList :snapshot="snapshot" @refresh="refresh" @ask="askCopilot" />
        <HostDiagnostics :snapshot="snapshot" />
      </template>
    </template>
  </div>
</template>
