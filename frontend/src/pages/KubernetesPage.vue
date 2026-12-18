<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, shallowRef, watch } from 'vue';
import { useRoute, useRouter } from 'vue-router';
import { api } from '../app/api';
import ClusterSection from '../features/assets/ClusterSection.vue';
import ClusterNetwork from '../features/assets/ClusterNetwork.vue';
import ClusterInspection from '../features/assets/ClusterInspection.vue';
import ClusterLogWindow from '../features/assets/ClusterLogWindow.vue';
import PodDetail from '../features/assets/PodDetail.vue';
import DiagnosticTokenDialog from '../features/assets/DiagnosticTokenDialog.vue';
import DeploymentChange from '../features/approvals/DeploymentChange.vue';
import type { ClusterOverview, K8sClusterRead } from '../features/assets/types';
import { ApiError } from '../shared/api/http';

const route = useRoute();
const router = useRouter();
const clusters = shallowRef<K8sClusterRead[]>([]);
const loading = ref(true);
const listError = ref(false);
const snapshot = shallowRef<ClusterOverview>();
const pending = shallowRef<AbortController>();
const error = ref('');
const updating = ref(false);
const updated = ref(false);
const selected = computed(() => {
  const { clusterId, namespace } = route.query;
  if (clusterId === undefined && namespace === undefined) return clusters.value[0];
  return clusters.value.find(c => c.id === clusterId);
});
const namespace = computed(() => {
  const value = route.query.namespace;
  const options = selected.value?.allowed_namespaces ?? [];
  if (value === undefined) return options[0] ?? '';
  return typeof value === 'string' && options.includes(value) ? value : '';
});
const authenticationFailed = computed(() => {
  const s = snapshot.value;
  return s && [s.pods, s.deployments, s.events, s.nodes].some(section => section.status === 'unauthenticated');
});

const inspect = computed(() => route.query.panel === 'monitor' && !!route.query.clusterId && !!route.query.namespace);
function toggleInspection() {
  if (!selected.value || !namespace.value) return;
  void router.replace({ name: 'k8s', query: { clusterId: selected.value.id, namespace: namespace.value,
    panel: inspect.value ? undefined : 'monitor' } });
}
const openPod = ref('');
const openDeployment = ref('');
const logWindow = ref<InstanceType<typeof ClusterLogWindow>>();
function openPodLogWindow(podName: string) {
  void logWindow.value?.openForPod(podName);
}
function clear() {
  openPod.value = '';
  openDeployment.value = '';
  pending.value?.abort();
  pending.value = undefined;
  snapshot.value = undefined;
  error.value = '';
  updated.value = false;
  updating.value = false;
}
watch([selected, namespace], clear, { flush: 'sync' });
onBeforeUnmount(clear);

async function load() {
  loading.value = true;
  listError.value = false;
  try {
    clusters.value = await api.listK8sClusters();
  } catch {
    listError.value = true;
  } finally {
    loading.value = false;
  }
}
onMounted(load);

function select(id: string, ns?: string) {
  const target = clusters.value.find(c => c.id === id);
  if (!target || (ns && !target.allowed_namespaces.includes(ns))) return;
  void router.replace({ name: 'k8s', query: { clusterId: target.id, namespace: ns ?? target.allowed_namespaces[0] } });
}
async function read() {
  if (!selected.value || !namespace.value || pending.value) return;
  clear();
  const controller = new AbortController();
  pending.value = controller;
  try {
    const result = await api.readClusterOverview(selected.value.id, namespace.value, controller.signal);
    if (controller.signal.aborted) return;
    if (result.cluster_id !== selected.value.id || result.namespace !== namespace.value) throw new Error();
    snapshot.value = result;
  } catch (reason) {
    if (!controller.signal.aborted) error.value = reason instanceof ApiError ? reason.message : '没有取得当前目标的总览，请重新读取。';
  } finally {
    if (pending.value === controller) pending.value = undefined;
  }
}
function readyLabel(ready: boolean | null) {
  return ready === true ? '就绪' : ready === false ? '未就绪' : '未确认';
}
function readiness(rows: { ready: boolean | null }[]) {
  const unknown = rows.filter(row => row.ready === null).length;
  const known = rows.filter(row => row.ready === true).length;
  return `就绪 ${known} / ${rows.length}` + (unknown ? `，${unknown} 未确认` : '');
}
</script>

<template>
  <div class="cluster-page">
    <header class="page-head">
      <div>
        <h1>Kubernetes 总览</h1>
        <p>用诊断身份按需读取一次，不自动刷新。</p>
      </div>
      <div class="actions">
        <RouterLink v-if="selected && namespace" class="manage" aria-label="在运维助手中排查"
          :to="{ path: '/workbench', query: { mode: 'copilot', new: '1', clusterId: selected.id, namespace } }">在运维助手中排查</RouterLink>
        <RouterLink class="manage" to="/assets?tab=k8s">管理集群</RouterLink>
      </div>
    </header>
    <div v-if="loading" class="panel empty-state" role="status">正在加载集群列表…</div>
    <div v-else-if="listError" class="panel empty-state space-y-3" role="alert">
      <p>集群列表加载失败</p><el-button @click="load">重新加载</el-button>
    </div>
    <div v-else-if="!clusters.length" class="panel empty-state space-y-2">
      <h2>尚未接入 Kubernetes 集群</h2>
      <RouterLink class="manage" to="/assets?tab=k8s">前往基础设施接入集群</RouterLink>
    </div>
    <template v-else>
      <div class="panel controls">
        <label>集群
          <el-select :model-value="selected?.id" aria-label="集群" placeholder="选择集群" @change="select($event)">
            <el-option v-for="c in clusters" :key="c.id" :value="c.id" :label="`${c.name} · ${c.env.toUpperCase()}`" />
          </el-select>
        </label>
        <label>命名空间
          <el-select :model-value="namespace" aria-label="命名空间" :disabled="!selected" placeholder="选择命名空间"
            @change="selected && select(selected.id, $event)">
            <el-option v-for="ns in selected?.allowed_namespaces" :key="ns" :value="ns" :label="ns" />
          </el-select>
        </label>
        <div class="control-actions">
          <el-button type="primary" aria-label="读取总览" :disabled="!selected || !namespace || !!pending" :loading="!!pending" @click="read">
            {{ pending ? '读取中' : snapshot || error ? '重新读取' : '读取总览' }}
          </el-button>
          <el-button aria-label="集群巡检" :aria-expanded="inspect" :disabled="!selected || !namespace" @click="toggleInspection">
            {{ inspect ? '收起巡检' : '集群巡检' }}
          </el-button>
        </div>
      </div>
      <ClusterInspection v-if="inspect && selected && namespace" :key="`${selected.id}/${namespace}`"
        :cluster-id="selected.id" :name="selected.name" :namespace="namespace" />
      <p v-if="!selected || !namespace" class="panel empty-state" role="alert">链接中的集群或命名空间不可用，请重新选择。</p>
      <p v-else-if="pending" class="panel empty-state" role="status">正在读取 {{ selected.name }} 的 {{ namespace }} 命名空间…</p>
      <p v-else-if="error" class="panel empty-state" role="alert">{{ error }}</p>
      <div v-else-if="snapshot" class="space-y-4">
        <div class="stamp">
          <span>采集时间 <time :datetime="snapshot.checked_at">{{ new Date(snapshot.checked_at).toLocaleString('zh-CN', { hour12: false }) }}</time></span>
          <span>仅诊断 · {{ namespace }}</span>
        </div>
        <div v-if="authenticationFailed" class="notice" role="alert">
          <span>诊断身份认证失败，请核对凭据及有效期。</span>
          <el-button v-if="selected.can_update_token" @click="updating = true">更新诊断令牌</el-button>
        </div>
        <div class="overview-top">
          <ClusterSection data-section="nodes" title="集群节点" :status="snapshot.nodes.status" :empty="!snapshot.nodes.items.length"
            :summary="readiness(snapshot.nodes.items)" scope="需要集群级 list nodes 权限，命名空间授权不包含此项">
            <table aria-label="节点状态">
              <thead><tr><th>名称</th><th>Ready</th></tr></thead>
              <tbody><tr v-for="row in snapshot.nodes.items" :key="row.name">
                <td>{{ row.name }}</td><td :data-ready="row.ready">{{ readyLabel(row.ready) }}</td>
              </tr></tbody>
            </table>
          </ClusterSection>
          <ClusterSection data-section="events" :namespace="namespace" title="事件" :status="snapshot.events.status" :empty="snapshot.events.total === 0"
            :summary="`共 ${snapshot.events.total ?? '—'} 条`">
            <div class="events"><strong :class="{ warning: snapshot.events.warnings }">{{ snapshot.events.warnings ?? '—' }}</strong>
              <div>Warning 事件<p class="muted text-xs">按事件条目统计，不累加重复次数。</p></div>
            </div>
          </ClusterSection>
        </div>
        <div class="workloads-stack">
          <ClusterSection data-section="pods" :namespace="namespace" title="Pod" :status="snapshot.pods.status" :empty="!snapshot.pods.items.length"
            :summary="readiness(snapshot.pods.items)">
            <table aria-label="Pod 状态">
              <thead><tr><th>名称</th><th>阶段</th><th>就绪</th><th>重启</th><th>操作</th></tr></thead>
              <tbody><template v-for="pod in snapshot.pods.items" :key="pod.name">
                <tr>
                  <td><button class="resource-link" :aria-label="`查看 Pod ${pod.name}`" :aria-expanded="openPod === pod.name"
                    @click="openPod = openPod === pod.name ? '' : pod.name">{{ pod.name }}</button></td>
                  <td>{{ pod.phase }}</td>
                  <td :data-ready="pod.ready">{{ readyLabel(pod.ready) }}</td>
                  <td>{{ pod.restarts ?? '—' }}</td>
                  <td>
                    <button type="button" class="log-jump" :aria-label="`在日志窗口查看 ${pod.name}`"
                      @click="openPodLogWindow(pod.name)">日志</button>
                  </td>
                </tr>
                <tr v-if="openPod === pod.name"><td colspan="5" class="detail">
                  <PodDetail :cluster-id="snapshot.cluster_id" :namespace="snapshot.namespace" :pod="pod" />
                </td></tr>
              </template></tbody>
            </table>
          </ClusterSection>
          <ClusterSection data-section="deployments" :namespace="namespace" title="Deployment" :status="snapshot.deployments.status"
            :empty="!snapshot.deployments.items.length" :summary="`${snapshot.deployments.items.length} 个工作负载`">
            <table aria-label="Deployment 副本">
              <thead><tr><th>名称</th><th>就绪 / 期望副本</th></tr></thead>
              <tbody><template v-for="row in snapshot.deployments.items" :key="row.name">
                <tr>
                  <td><button class="resource-link" :aria-label="`查看 Deployment ${row.name}`" :aria-expanded="openDeployment === row.name"
                    @click="openDeployment = openDeployment === row.name ? '' : row.name">{{ row.name }}</button></td>
                  <td :data-ready="row.ready == null || row.desired == null ? null : row.ready === row.desired">
                    {{ row.ready ?? '—' }} / {{ row.desired ?? '—' }}
                  </td>
                </tr>
                <tr v-if="openDeployment === row.name"><td colspan="2" class="detail">
                  <p>已更新 {{ row.updated ?? '—' }} · 可用 {{ row.available ?? '—' }}</p>
                  <p class="muted">{{ row.observed == null ? '版本观测未确认' : row.observed ? '已观测最新版本' : '尚未观测最新版本' }}</p>
                  <DeploymentChange :cluster="selected" :namespace="snapshot.namespace" :deployment="row.name" :desired="row.desired" />
                </td></tr>
              </template></tbody>
            </table>
          </ClusterSection>
          <ClusterLogWindow ref="logWindow" :cluster-id="snapshot.cluster_id" :namespace="snapshot.namespace"
            :pods="snapshot.pods.items" />
        </div>
        <ClusterNetwork :cluster-id="snapshot.cluster_id" :namespace="snapshot.namespace" />
      </div>
      <div v-else class="panel empty-state" role="status">
        <h2>{{ updated ? '已更新诊断令牌' : '尚未读取集群数据' }}</h2>
        <p class="mt-2">点击「读取总览」查看 Pod、Deployment、事件和可见的集群节点。</p>
      </div>
      <p class="mt-4 muted text-sm">
        节点属于整个集群，Pod、Deployment 和事件仅统计所选命名空间。集群外的服务请前往
        <RouterLink class="manage" to="/hosts">主机与容器</RouterLink> 或
        <RouterLink class="manage" to="/databases">数据库管理</RouterLink> 查看。
      </p>
      <DiagnosticTokenDialog v-if="updating && selected" :cluster="selected" @close="updating = false" @saved="clear(); updated = true" />
    </template>
  </div>
</template>

<style scoped>
.actions, .control-actions { display: flex; flex-wrap: wrap; align-items: center; gap: 8px 16px; }
.control-actions .el-button { margin: 0; flex: 1; }
.manage { color: var(--accent); font-weight: 550; font-size: .875rem; }
.controls, .overview-top, .workloads-stack { display: grid; gap: 16px; }
.controls { padding: 18px 20px; margin-bottom: 16px; grid-template-columns: minmax(0, 1fr) minmax(0, 1fr) auto; align-items: end; }
.controls label { min-width: 0; display: grid; gap: 6px; color: var(--muted); font-size: .8125rem; }
.controls .el-select { min-width: 0; }
.controls .el-button { min-height: 38px; }
.stamp, .notice { display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 10px; }
.stamp { color: var(--muted); padding-inline: 4px; font-size: .8125rem; overflow-wrap: anywhere; }
.notice { border-radius: var(--control-radius); padding: 12px 16px; background: var(--warning-soft); color: var(--warning); }
.overview-top { grid-template-columns: minmax(0, 1.45fr) minmax(0, 1fr); align-items: stretch; }
.workloads-stack { grid-template-columns: minmax(0, 1fr); }
table { width: 100%; font-size: .875rem; text-align: left; }
th, td { padding: 12px 10px; white-space: nowrap; }
th { font-size: .8125rem; font-weight: 500; background: var(--soft); color: var(--muted); position: sticky; top: 0; }
th:first-child, td:first-child { padding-left: 18px; width: 100%; overflow-wrap: anywhere; white-space: normal; }
th:last-child, td:last-child { padding-right: 18px; text-align: right; }
tr + tr { border-top: 1px solid var(--line); }
.resource-link { color: var(--accent); cursor: pointer; text-align: left; overflow-wrap: anywhere; font-weight: 550; }
.resource-link:hover, .resource-link[aria-expanded=true] { text-decoration: underline; }
.log-jump {
  padding: 3px 10px;
  border: 1px solid var(--line);
  border-radius: var(--control-radius);
  background: var(--soft);
  color: var(--accent);
  font-size: .8rem;
  font-weight: 550;
  cursor: pointer;
}
.log-jump:hover { border-color: var(--accent); }
td.detail:last-child { background: var(--soft); text-align: left; white-space: normal; }
.detail > p { line-height: 1.8; }
[data-ready="true"] { color: var(--success); }
[data-ready="false"], .warning { color: var(--warning); }
.events { display: flex; align-items: center; gap: 16px; padding: 20px 22px; height: 100%; }
.events strong { font-size: 2.25rem; }
@media (max-width: 960px) { .overview-top { grid-template-columns: minmax(0, 1fr); } }
@media (max-width: 660px) {
  .controls { grid-template-columns: minmax(0, 1fr); padding: 16px; gap: 12px; }
  table { font-size: .8125rem; }
  th, td { padding-inline: 5px; }
  th:first-child, td:first-child { padding-left: 12px; }
  th:last-child, td:last-child { padding-right: 12px; }
}
</style>
