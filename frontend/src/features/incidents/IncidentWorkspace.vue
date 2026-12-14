<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from 'vue';
import { useIncidentStore } from './store';
import { useAppTarget, useTargets } from './useTargets';
import IncidentQueue from './IncidentQueue.vue';
import IncidentDetail from './IncidentDetail.vue';

const props = defineProps<{ incidentId: string; appId: string; initialHost: string; prompt: string; start?: boolean }>();
const emit = defineEmits<{ select: [id: string] }>();
const store = useIncidentStore();
const { apps, hosts, clusters, errors, loading, load } = useTargets(true);
const { appId, app, hostId, clusterId, host, cluster, chooseApp } = useAppTarget(apps);
const query = ref('');
const submitting = ref(false);
const submitError = ref('');
const showForm = ref(false);
let revision = 0;

const missingHost = computed(() => !!hostId.value && !hosts.value.some(item => item.id === hostId.value));
const invalidTarget = computed(() => (!!appId.value && !app.value) || missingHost.value);

watch([() => props.incidentId, () => props.appId, () => props.start, () => props.initialHost, () => props.prompt],
  ([incidentId, prefill, start, initialHost, prompt]) => {
    ++revision;
    submitting.value = false;
    submitError.value = '';
    query.value = start && !incidentId ? prompt.slice(0, 4000) : '';
    chooseApp(prefill);
    if (start && !incidentId && !prefill && initialHost) hostId.value = initialHost;
    showForm.value = !!prefill || !!start;
    const id = incidentId || (!showForm.value && store.activeIncident?.id);
    if (id) void store.selectIncident(id);
    else store.clearSelection();
  }, { immediate: true });

void store.loadIncidents();
function refreshQueue() {
  if (!document.hidden && !store.loading && !store.deciding) void store.loadIncidents();
}
const timer = window.setInterval(refreshQueue, 15000);
document.addEventListener('visibilitychange', refreshQueue);
onBeforeUnmount(() => {
  window.clearInterval(timer);
  document.removeEventListener('visibilitychange', refreshQueue);
  ++revision;
  store.stopStream();
});

function refresh() {
  void store.loadIncidents();
  if (store.selectedId) void store.selectIncident(store.selectedId);
}

function onEnter(event: KeyboardEvent) {
  if (event.isComposing) return;
  event.preventDefault();
  void investigate();
}

async function investigate() {
  if (!query.value.trim() || submitting.value || invalidTarget.value) return;
  const current = revision;
  submitting.value = true;
  submitError.value = '';
  try {
    const id = await store.triggerManualInvestigation({
      query: query.value.trim(), app_id: appId.value, host_id: host.value || null, cluster_id: cluster.value || null,
    });
    if (current === revision) emit('select', id);
  } catch (err) {
    if (current === revision) submitError.value = err instanceof Error ? err.message : String(err);
  } finally {
    if (current === revision) submitting.value = false;
  }
}
</script>

<template>
  <div class="space-y-4">
    <section class="panel">
      <div class="flex flex-wrap items-center justify-between gap-2 p-4">
        <h2 class="font-semibold">手动排障</h2>
        <el-button :aria-expanded="showForm" :type="showForm ? 'default' : 'primary'" @click="showForm = !showForm">
          {{ showForm ? '收起表单' : '发起诊断' }}
        </el-button>
      </div>
      <form v-if="showForm" class="space-y-3 px-4 pb-4" @submit.prevent="investigate">
        <div class="grid gap-3 sm:grid-cols-3">
          <label>关联应用
            <el-select :model-value="appId" filterable clearable :disabled="submitting" placeholder="不关联应用" @change="chooseApp">
              <el-option v-for="item in apps" :key="item.id" :value="item.id" :label="`${item.name} (${item.env})`" />
            </el-select>
          </label>
          <label>目标主机
            <el-select :model-value="host" filterable clearable :disabled="!!appId || submitting" placeholder="未指定" @change="hostId = $event || null">
              <el-option v-for="item in hosts" :key="item.id" :value="item.id" :label="`${item.name} (${item.ip})`" />
            </el-select>
          </label>
          <label>目标集群
            <el-select :model-value="cluster" filterable clearable :disabled="!!appId || submitting" placeholder="未指定" @change="clusterId = $event || null">
              <el-option v-for="item in clusters" :key="item.id" :value="item.id" :label="`${item.name} (${item.env})`" />
            </el-select>
          </label>
        </div>
        <p v-if="appId && !loading && !app" role="alert" class="text-[var(--danger)]">应用不可用，请重新选择或清除应用。</p>
        <p v-else-if="appId" class="muted text-sm">目标跟随应用绑定，清除应用后可单独指定主机或集群。</p>
        <p v-else-if="missingHost && !loading" role="alert" class="text-[var(--danger)]">主机不可用，请重新选择或清除主机。</p>
        <div class="flex flex-wrap gap-2">
          <el-input v-model="query" :maxlength="4000" data-testid="investigation-input" class="flex-1 min-w-40" aria-label="故障描述" aria-describedby="investigation-hint" placeholder="描述故障现象" :disabled="submitting" @keydown.enter="onEnter" />
          <el-button data-testid="investigate" type="primary" :loading="submitting" :disabled="!query.trim() || invalidTarget" @click="investigate()">开始诊断</el-button>
        </div>
        <p id="investigation-hint" class="muted text-sm">请说明发生时间和影响范围，例如“14:30 发布后，订单接口持续返回 502”。</p>
        <p v-if="submitError" role="alert" class="text-[var(--danger)]">诊断提交失败：{{ submitError }}</p>
      </form>
    </section>
    <div v-if="errors.length" class="flex flex-wrap items-center gap-2" role="alert">
      <span class="text-[var(--danger)]">{{ errors.join('；') }}</span>
      <el-button @click="load" :loading="loading">重新加载目标</el-button>
    </div>
    <div class="grid items-start gap-4 lg:grid-cols-[minmax(15rem,26%)_minmax(0,1fr)]">
      <IncidentQueue @refresh="refresh" @select="(id) => id === props.incidentId ? store.selectIncident(id) : emit('select', id)" />
      <div class="min-w-0 space-y-4">
        <div v-if="store.errorMessage" role="alert" class="panel flex flex-wrap items-center justify-between gap-2 p-4">
          <span class="text-[var(--danger)]">事件详情加载失败：{{ store.errorMessage }}</span>
          <el-button @click="store.selectIncident(store.selectedId)">重试</el-button>
        </div>
        <el-alert v-if="store.actionError" type="error" :closable="false" :title="`操作未确认，请核对最新审批状态。${store.actionError}`" />
        <IncidentDetail v-if="store.activeIncident" :key="store.activeIncident.id" :incident="store.activeIncident"
          :app-name="apps.find(item => item.id === store.activeIncident?.app_id)?.name"
          :host-name="hosts.find(item => item.id === store.activeIncident?.host_id)?.name"
          :cluster-name="clusters.find(item => item.id === store.activeIncident?.cluster_id)?.name" />
        <div v-else-if="!store.errorMessage" class="panel empty-state" role="status">
          {{ store.loadingDetail ? '正在加载事件详情…' : '从队列选择事件查看诊断和处置记录，或发起新的手动排障。' }}
        </div>
      </div>
    </div>
  </div>
</template>
