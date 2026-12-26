<script setup lang="ts">
import { computed, onMounted, ref, shallowRef } from 'vue';
import { useRoute, useRouter } from 'vue-router';
import { api } from '../app/api';
import type { HostRead } from '../features/assets/types';
import type { ApplicationRead } from '../features/applications/types';
import ProjectPanel from '../features/projects/ProjectPanel.vue';

const route = useRoute();
const router = useRouter();
const hosts = shallowRef<HostRead[]>([]);
const apps = shallowRef<ApplicationRead[]>([]);
const loading = ref(true);
const error = ref('');
const requested = computed(() => apps.value.find(app => app.id === route.query.appId));
const host = computed(() => {
  const id = route.query.hostId ?? requested.value?.host_id;
  if (id !== undefined) return hosts.value.find(item => item.id === id);
  return hosts.value.find(item => item.id === apps.value[0]?.host_id) ?? hosts.value[0];
});
const options = computed(() => apps.value.filter(app => app.host_id === host.value?.id));
const selected = computed(() => route.query.appId === undefined ? options.value[0] : options.value.find(app => app.id === route.query.appId));
const writing = ref(false);
const dirty = ref(false);

async function refresh() {
  loading.value = true;
  error.value = '';
  try {
    const [nodes, projects] = await Promise.all([api.listHosts(), api.listApps()]);
    hosts.value = nodes;
    apps.value = projects.filter(item => item.target_type === 'docker_compose');
  } catch (e) {
    error.value = e instanceof Error ? e.message : '读取项目清单失败';
  } finally { loading.value = false; }
}
onMounted(refresh);
function selectHost(event: Event) {
  void router.push({ path: '/projects', query: { hostId: (event.target as HTMLSelectElement).value } });
}
function selectApp(event: Event) {
  void router.push({ path: '/projects', query: { hostId: host.value?.id, appId: (event.target as HTMLSelectElement).value } });
}
</script>

<template>
  <div class="space-y-4">
    <header class="page-head">
      <div><h1>Compose 与文件</h1><p>查看已纳管的项目和共享配置。读取服务状态或文件时才连接主机。</p></div>
      <el-button :loading="loading" :disabled="writing || dirty" @click="refresh">刷新项目</el-button>
    </header>
    <p v-if="error" role="alert" class="panel p-4 text-[var(--danger)]">{{ error }}</p>
    <p v-else-if="loading" role="status" class="panel empty-state">读取项目清单…</p>
    <p v-else-if="!hosts.length" class="panel empty-state">暂无主机，请先到 <RouterLink to="/assets">基础设施</RouterLink> 添加并探测主机。</p>
    <template v-else>
      <section class="panel picker p-4">
        <label>目标主机<select aria-label="目标主机" :value="host?.id ?? ''" :disabled="writing || dirty" @change="selectHost">
          <option value="" disabled>请选择主机</option>
          <option v-for="item in hosts" :key="item.id" :value="item.id">{{ item.name }} · {{ item.username }}@{{ item.ip }}:{{ item.port }}</option>
        </select></label>
        <label>Compose 项目<select aria-label="Compose 项目" :disabled="writing || dirty || !options.length" :value="selected?.id ?? ''" @change="selectApp">
          <option value="" disabled>请选择项目</option>
          <option v-for="app in options" :key="app.id" :value="app.id">{{ app.name }} · {{ app.slug }} · {{ app.env }}</option>
        </select></label>
      </section>
      <p v-if="!host || (!selected && route.query.appId !== undefined)" class="panel empty-state" role="alert">主机或项目不可用，请重新选择。</p>
      <p v-else-if="!selected" class="panel empty-state">此主机还没有 Compose 项目。<RouterLink to="/apps">前往应用与发布</RouterLink></p>
      <ProjectPanel v-else :key="selected.id" :app="selected" :host="host" @writing="writing = $event" @dirty="dirty = $event" />
    </template>
  </div>
</template>

<style scoped>
.picker { display:grid; grid-template-columns:repeat(auto-fit,minmax(min(250px,100%),1fr)); gap:14px }
label { min-width:0; font-size:.875rem; color:var(--muted) }
select { display:block; width:100%; margin-top:5px; min-height:44px; padding:8px 12px; border-radius:var(--control-radius); background:var(--soft); color:var(--ink) }
a { color:var(--accent) }
</style>
