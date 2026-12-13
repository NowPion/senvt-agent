<script setup lang="ts">
import { computed, onMounted, ref, shallowRef, watch } from 'vue';
import { useRoute, useRouter } from 'vue-router';
import { api } from '../app/api';
import AppIcon from '../shared/AppIcon.vue';
import AppCreateDialog from '../features/applications/AppCreateDialog.vue';
import type { ApplicationRead } from '../features/applications/types';
import type { HostRead, K8sClusterRead, RegistryRead } from '../features/assets/types';
import AppReleasePanel from '../features/deployments/AppReleasePanel.vue';
import type { EnvironmentType } from '../shared/types';

const route = useRoute();
const router = useRouter();
const apps = ref<ApplicationRead[]>([]);
const hosts = shallowRef<HostRead[]>([]);
const clusters = shallowRef<K8sClusterRead[]>([]);
const registries = shallowRef<RegistryRead[]>([]);
const loading = ref(true);
const loadError = ref('');
const assetError = ref('');
const creating = ref(false);
const mutating = ref(false);
const appList = ref<HTMLElement>();
const search = ref('');
const environment = ref<EnvironmentType | ''>('');
const requestedId = computed(() => route.query.appId);
const selected = computed(() => requestedId.value === undefined
  ? apps.value[0]
  : apps.value.find((app) => app.id === requestedId.value));
const hostsById = computed(() => new Map(hosts.value.map((host) => [host.id, host])));
const clustersById = computed(() => new Map(clusters.value.map((cluster) => [cluster.id, cluster])));

function targetLabel(app: ApplicationRead) {
  if (app.target_type === 'docker_compose') {
    const host = app.host_id && hostsById.value.get(app.host_id);
    return host ? `${host.name} · ${host.ip}:${host.port} · ${host.env}` : `主机 ${app.host_id || '未绑定'}`;
  }
  const cluster = app.cluster_id && clustersById.value.get(app.cluster_id);
  return `${cluster ? `${cluster.name} · ${cluster.env}` : `集群 ${app.cluster_id || '未绑定'}`} / ${app.namespace}`;
}

const filtered = computed(() => {
  const query = search.value.trim().toLowerCase();
  if (!query && !environment.value) return apps.value;
  return apps.value.filter((app) => (!environment.value || app.env === environment.value)
    && (!query || `${app.name} ${app.slug} ${targetLabel(app)}`.toLowerCase().includes(query)));
});

function clearFilters() {
  search.value = '';
  environment.value = '';
}

watch(requestedId, () => {
  if (selected.value && !filtered.value.includes(selected.value)) clearFilters();
});

watch([requestedId, loading], () => {
  const list = appList.value;
  const current = list?.querySelector<HTMLElement>('[aria-pressed="true"]');
  if (!list || !current) return;
  const { top, bottom } = list.getBoundingClientRect();
  const row = current.getBoundingClientRect();
  if (row.top < top) list.scrollTop += row.top - top;
  else if (row.bottom > bottom) list.scrollTop += row.bottom - bottom;
}, { flush: 'post' });

async function refresh() {
  loading.value = true;
  loadError.value = '';
  assetError.value = '';
  const [list, hostList, clusterList, registryList] = await Promise.allSettled([
    api.listApps(), api.listHosts(), api.listK8sClusters(), api.listRegistries(),
  ]);
  if (list.status === 'fulfilled') apps.value = list.value;
  else loadError.value = list.reason instanceof Error ? list.reason.message : '无法加载应用列表';
  hosts.value = hostList.status === 'fulfilled' ? hostList.value : [];
  clusters.value = clusterList.status === 'fulfilled' ? clusterList.value : [];
  registries.value = registryList.status === 'fulfilled' ? registryList.value : [];
  const missing = [hostList, clusterList, registryList].flatMap((result, index) =>
    result.status === 'rejected' ? [['主机', '集群', '镜像仓库'][index]] : []);
  if (missing.length) assetError.value = `${missing.join('、')}加载失败，部分目标仅显示 ID。请刷新后重试。`;
  loading.value = false;
}

function onCreated(app: ApplicationRead) {
  creating.value = false;
  clearFilters();
  apps.value.unshift(app);
  void router.push({ query: { ...route.query, appId: app.id } });
}

function onActivated(version: number) {
  if (selected.value) selected.value.active_version = version;
}

function onConfigured(app: ApplicationRead) {
  const index = apps.value.findIndex(item => item.id === app.id);
  if (index !== -1) apps.value[index] = app;
}

function onDeleted(id: string) {
  apps.value = apps.value.filter((app) => app.id !== id);
  void router.replace({ query: { ...route.query, appId: undefined } });
}

onMounted(refresh);
</script>

<template>
  <div class="space-y-4">
    <header class="page-head">
      <div>
        <h1>应用部署</h1>
        <p>核对部署目标，发布 Docker Compose 或 Kubernetes 清单，查看版本与健康检查结果。</p>
      </div>
      <div class="flex">
        <el-button :loading="loading" :disabled="mutating" @click="refresh">刷新</el-button>
        <el-button type="primary" :disabled="loading || !!loadError || mutating" @click="creating = true"><AppIcon name="plus" />新建应用</el-button>
      </div>
    </header>
    <div v-if="loading" role="status" class="panel empty-state">正在加载应用与部署目标…</div>
    <div v-else-if="loadError" class="panel empty-state" role="alert">
      <p class="mb-3">应用列表加载失败 · {{ loadError }}</p>
      <el-button @click="refresh">重新加载</el-button>
    </div>
    <template v-else>
      <el-alert v-if="assetError" type="warning" :closable="false" :title="assetError" />
      <div v-if="!apps.length" class="panel empty-state space-y-3">
        <AppIcon name="apps" class="empty-apps" />
        <h2 class="font-semibold text-[var(--ink)]">尚未纳管应用</h2>
        <p>新建应用时，请绑定已接入的主机或 Kubernetes 集群。</p>
        <router-link to="/assets" class="text-[var(--accent)] underline">管理资产</router-link>
      </div>
      <div v-else class="grid items-start gap-4 lg:grid-cols-[minmax(300px,31%)_minmax(0,1fr)]">
        <section class="panel min-w-0 overflow-hidden">
          <div class="panel-head">
            <h2>应用列表</h2>
            <span class="muted text-[13px]">{{ filtered.length }} / {{ apps.length }}</span>
          </div>
          <div class="grid grid-cols-[minmax(0,1fr)_106px] gap-2 p-3">
            <el-input v-model="search" aria-label="搜索应用或目标" placeholder="应用、标识或目标" clearable :disabled="mutating" />
            <el-select v-model="environment" aria-label="筛选环境" placeholder="全部环境" :disabled="mutating">
              <el-option label="全部环境" value="" />
              <el-option label="生产" value="prod" />
              <el-option label="预发" value="staging" />
              <el-option label="开发" value="dev" />
            </el-select>
          </div>
          <div v-if="!filtered.length" class="empty-state">
            <p>没有匹配的应用</p>
            <el-button text type="primary" @click="clearFilters">清空筛选</el-button>
          </div>
          <div v-else ref="appList" class="app-list">
            <button
              v-for="app in filtered" :key="app.id" type="button" class="app-choice"
              :aria-pressed="selected?.id === app.id" :disabled="mutating"
              @click="router.push({ query: { ...route.query, appId: app.id } })"
            >
              <span class="flex items-baseline justify-between gap-2">
                <strong class="text-[15px]">{{ app.name }}</strong>
                <span class="mono shrink-0 font-semibold">{{ app.active_version ? `v${app.active_version}` : '未发布' }}</span>
              </span>
              <span class="muted mt-1 flex flex-wrap items-baseline gap-x-2 text-xs">
                <strong>{{ app.env.toUpperCase() }}</strong><span class="mono">{{ app.slug }}</span>
                <span>{{ app.target_type === 'docker_compose' ? 'Compose' : 'Kubernetes' }}</span>
              </span>
            </button>
          </div>
        </section>
        <AppReleasePanel
          v-if="selected && filtered.includes(selected)" :key="selected.id" :app="selected" :target="targetLabel(selected)"
          :registry="registries.find((r) => r.id === selected?.registry_id)?.name"
          @deleted="onDeleted" @busy="mutating = $event" @activated="onActivated" @configured="onConfigured"
        />
        <div v-else class="panel empty-state">
          <p v-if="!selected">未找到链接指定的应用，请从列表中选择其他应用。</p>
          <template v-else>
            <p>当前应用不在筛选结果中，请选择应用或清空筛选。</p>
            <el-button text type="primary" @click="clearFilters">清空筛选</el-button>
          </template>
        </div>
      </div>
    </template>
    <AppCreateDialog
      v-if="creating" :hosts="hosts" :clusters="clusters" :registries="registries"
      @close="creating = false" @created="onCreated"
    />
  </div>
</template>

<style scoped>
.empty-apps { margin:0 auto 16px; color:var(--accent); font-size:2.75rem; stroke-width:1.5 }
.app-list { max-height:min(58vh,46rem); overflow:auto; padding:0 8px 8px }
.app-choice {
  display: block;
  width: 100%;
  padding: 14px 16px;
  text-align: left;
  overflow-wrap: anywhere;
  border-radius: var(--control-radius);
  cursor: pointer;
}
.app-choice:hover { background: var(--soft); }
.app-choice:focus-visible { outline: 2px solid var(--accent); outline-offset: -3px; }
.app-choice[aria-pressed=true] { background:var(--selection); color:var(--accent) }
.app-choice:disabled { cursor: wait; }
@media (max-width: 1023px) { .app-list { max-height: 13rem; } }
</style>
