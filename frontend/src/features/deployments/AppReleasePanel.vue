<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, shallowRef } from 'vue';
import { onBeforeRouteLeave, onBeforeRouteUpdate } from 'vue-router';
import { ElMessage } from 'element-plus';
import { api } from '../../app/api';
import type { ApplicationRead, AppProbeResult } from '../applications/types';
import type { ReleaseRead } from './types';
import HealthHistory from '../applications/HealthHistory.vue';
import ProbeSettings from '../applications/ProbeSettings.vue';
import HealthResult from './HealthResult.vue';
import ReleaseHistory from './ReleaseHistory.vue';
import DeployDrawer from './DeployDrawer.vue';

const props = defineProps<{ app: ApplicationRead; target: string; registry?: string }>();
const emit = defineEmits<{
  deleted: [id: string]; activated: [version: number]; busy: [value: boolean]; configured: [app: ApplicationRead];
}>();
const releases = shallowRef<ReleaseRead[]>([]);
const loading = ref(true);
const historyError = ref('');
const probe = shallowRef<AppProbeResult>();
const probeError = ref('');
const probing = ref(false);
const probeRevision = ref(0);
const configuring = ref(false);
const drawerOpen = ref(false);
const action = shallowRef<ReleaseRead | 'delete'>();
const confirmation = ref('');
const confirmUnverified = ref(false);
const targetUnverified = computed(() => action.value && action.value !== 'delete' && action.value.health?.healthy == null);
const operationError = ref('');
const busy = ref(false);
const canChange = computed(() => !busy.value && !probing.value && !configuring.value && !loading.value && !historyError.value);
let disposed = false;

// The parent keys this panel by application. Never apply work from its previous instance.
onBeforeUnmount(() => { disposed = true; });
onBeforeRouteUpdate(() => !busy.value);
onBeforeRouteLeave(() => !busy.value);

function setBusy(value: boolean) {
  busy.value = value;
  emit('busy', value);
}

async function loadHistory() {
  loading.value = true;
  historyError.value = '';
  try {
    const history = await api.listReleases(props.app.id);
    if (disposed) return;
    releases.value = history;
    const latest = history.find((item) => item.status === 'succeeded');
    if (latest && latest.version !== props.app.active_version) activate(latest.version);
  } catch (reason) {
    historyError.value = reason instanceof Error ? reason.message : '加载版本记录失败';
  } finally {
    loading.value = false;
  }
}

async function probeNow() {
  probing.value = true;
  probe.value = undefined;
  probeError.value = '';
  try {
    const result = await api.probeAppNow(props.app.id);
    if (disposed || result.app_id !== props.app.id) return;
    probe.value = result;
    probeRevision.value++;
  } catch (reason) {
    probeError.value = reason instanceof Error ? reason.message : '巡检请求失败';
  } finally {
    probing.value = false;
  }
}

function activate(version: number) {
  emit('activated', version);
  probe.value = undefined;
  probeError.value = '';
}

function configured(current: ApplicationRead) {
  if (disposed || current.id !== props.app.id) return;
  configuring.value = false;
  probe.value = undefined;
  probeError.value = '';
  emit('configured', current);
  probeRevision.value++;
  ElMessage.success(current.healthcheck_url ? '已保存探针，可立即巡检' : '已停用探针');
}

async function openDrawer() {
  await loadHistory();
  if (!disposed && canChange.value) drawerOpen.value = true;
}

function recordRelease(release: ReleaseRead) {
  releases.value = [release, ...releases.value];
  if (release.status === 'succeeded') activate(release.version);
}

async function confirmAction() {
  const pending = action.value;
  if (!pending || busy.value) return;
  if (pending === 'delete' && confirmation.value !== props.app.slug) return;
  if (pending !== 'delete' && (pending.health?.healthy === false || (targetUnverified.value && !confirmUnverified.value))) return;
  setBusy(true);
  operationError.value = '';
  try {
    if (pending === 'delete') {
      await api.deleteApp(props.app.id);
      if (disposed) return;
      ElMessage.success(`已删除应用 ${props.app.name}`);
      emit('deleted', props.app.id);
    } else {
      const release = await api.rollbackRelease(props.app.id, pending.version, props.app.active_version, confirmUnverified.value);
      if (!disposed) recordRelease(release);
    }
  } catch (reason) {
    operationError.value = reason instanceof Error ? reason.message : '操作失败';
    if (!disposed && pending !== 'delete') void loadHistory();
  } finally {
    action.value = undefined;
    confirmation.value = '';
    confirmUnverified.value = false;
    setBusy(false);
  }
}

onMounted(loadHistory);
</script>

<template>
  <div class="min-w-0 space-y-4 [overflow-wrap:anywhere]">
    <section class="panel">
      <div class="panel-head flex-wrap gap-3">
        <div class="flex flex-wrap items-center gap-2">
          <h2>{{ app.name }}</h2>
          <el-tag effect="plain">{{ app.env.toUpperCase() }}</el-tag>
          <span class="muted mono text-[13px]">{{ app.slug }}</span>
        </div>
        <el-button type="primary" :disabled="!canChange" @click="openDrawer">发布新版本</el-button>
      </div>
      <div class="space-y-4 p-4 text-sm sm:p-5">
        <dl class="target-summary">
          <div>
            <dt>当前版本</dt>
            <dd class="mono text-lg font-semibold text-[var(--accent)]">{{ app.active_version ? `v${app.active_version}` : '未发布' }}</dd>
          </div>
          <div>
            <dt>{{ app.target_type === 'docker_compose' ? 'Docker Compose · 主机' : 'Kubernetes · 集群 / 命名空间' }}</dt>
            <dd class="mono font-semibold">{{ target }}</dd>
          </div>
          <div v-if="app.registry_id">
            <dt>镜像仓库</dt><dd>{{ registry || app.registry_id }}</dd>
          </div>
        </dl>
        <div class="flex flex-wrap items-center justify-between gap-2">
          <div class="min-w-0 space-y-1">
            <p v-if="app.healthcheck_url" class="mono text-[13px]">{{ app.healthcheck_url }}</p>
            <p v-else class="muted">未配置探针，服务健康状态未知。</p>
            <p v-if="probing" class="muted" role="status">正在巡检…</p>
            <p v-else-if="probeError" class="text-[var(--danger)]" role="alert">巡检失败，状态未知 · {{ probeError }}</p>
            <HealthResult v-else-if="probe" role="status" label="本次巡检" :check="probe" />
          </div>
          <div class="flex items-center flex-wrap gap-2">
            <el-button v-if="!configuring" :disabled="busy || probing || loading" @click="configuring = true">配置探针</el-button>
            <el-button :loading="probing" :disabled="!app.healthcheck_url || busy || loading || configuring" @click="probeNow">立即巡检</el-button>
          </div>
        </div>
        <ProbeSettings v-if="configuring" :app="app" @busy="setBusy" @saved="configured" @cancel="configuring = false" />
        <div class="action-row flex flex-wrap items-center gap-x-4 gap-y-2 pt-3">
          <router-link :to="{ path: '/workbench', query: { mode: 'incidents', appId: app.id } }">发起排查</router-link>
          <router-link v-if="app.host_id" :to="{ path: '/hosts', query: { hostId: app.host_id } }">查看主机</router-link>
          <router-link v-if="app.host_id && app.target_type === 'docker_compose' && app.healthcheck_url?.startsWith('docker://')"
            :to="{ path: '/logs', query: { appId: app.id } }">实时日志</router-link>
          <router-link v-else-if="app.host_id" :to="{ path: '/logs', query: { hostId: app.host_id } }">主机日志</router-link>
          <router-link v-if="app.host_id" :to="{ path: '/monitor', query: { hostId: app.host_id } }">资源趋势</router-link>
          <router-link v-if="app.target_type === 'docker_compose'" :to="{ path: '/projects', query: { appId: app.id } }">Compose 与文件</router-link>
          <el-button class="ml-auto" text type="danger" :disabled="busy || probing || loading || configuring" @click="action = 'delete'">删除应用</el-button>
        </div>
        <el-alert v-if="operationError" type="error" :title="operationError" @close="operationError = ''" />
      </div>
    </section>
    <HealthHistory
      :disabled="!app.healthcheck_url" :app-id="app.id" :active-version="app.active_version" :refresh-key="probeRevision"
    />
    <section class="panel">
      <div class="panel-head">
        <h2>发布历史</h2>
        <span v-if="!loading && !historyError" class="muted text-[13px]">{{ releases.length }} 个版本</span>
      </div>
      <div v-if="loading" class="empty-state" role="status">正在加载版本记录…</div>
      <div v-else-if="historyError" class="empty-state" role="alert">
        <p class="mb-2">发布历史加载失败 · {{ historyError }}</p>
        <el-button @click="loadHistory">重试</el-button>
      </div>
      <div v-else-if="!releases.length" class="empty-state">还没有发布记录。点击「发布新版本」编辑首份清单。</div>
      <ReleaseHistory
        v-else :releases="releases" :active-version="app.active_version" :disabled="!canChange"
        @rollback="action = $event"
      />
    </section>
    <el-dialog
      v-if="action" :model-value="true" :title="action === 'delete' ? '删除应用' : `确认回滚到 v${action.version}`"
      width="min(460px, 94vw)" :close-on-click-modal="false" :close-on-press-escape="!busy" :show-close="!busy"
      @close="action = undefined; confirmation = ''; confirmUnverified = false"
    >
      <div class="space-y-3 leading-6">
        <strong>{{ app.name }} · {{ app.env.toUpperCase() }} · {{ target }}</strong>
        <template v-if="action === 'delete'">
          <p>应用、探针样本和全部版本记录将永久删除。已部署的服务仍会运行，历史批量巡检报告保留。请输入应用标识 <b class="mono">{{ app.slug }}</b> 确认。</p>
          <el-input v-model="confirmation" aria-label="确认应用标识" :disabled="busy" />
        </template>
        <template v-else>
          <p>将用 v{{ action?.version }} 的清单、环境变量和密钥替换当前版本 v{{ app.active_version }}，并生成新版本。</p>
          <p v-if="targetUnverified" class="text-[var(--warning)]">
            此版本没有通过健康验证的记录。回滚后请核实服务状态。
          </p>
          <HealthResult label="该版本发布后检查" :check="action?.health" />
          <el-checkbox v-if="targetUnverified" v-model="confirmUnverified">我已知该版本服务健康未经验证，仍要继续回滚</el-checkbox>
        </template>
      </div>
      <template #footer>
        <el-button :disabled="busy" @click="action = undefined; confirmation = ''; confirmUnverified = false">取消</el-button>
        <el-button
          :type="action === 'delete' ? 'danger' : 'primary'" :loading="busy"
          :disabled="action === 'delete' ? confirmation !== app.slug : targetUnverified && !confirmUnverified"
          @click="confirmAction"
        >{{ action === 'delete' ? '永久删除' : '确认回滚' }}</el-button>
      </template>
    </el-dialog>
    <DeployDrawer
      v-if="drawerOpen" :app="app" :target="target" :releases="releases" @close="drawerOpen = false"
      @busy="setBusy" @released="recordRelease" @failed="loadHistory"
    />
  </div>
</template>

<style scoped>
.target-summary { display: flex; flex-wrap: wrap; gap: 12px 28px; background: var(--canvas); border-radius: 8px; padding: 14px; }
.target-summary dt { color: var(--muted); font-size: 13px; margin-bottom: 4px; }
.target-summary dd { line-height: 28px; }
.action-row { border-top: 1px solid var(--line); }
.action-row a { color: var(--accent); font-weight: 600; line-height: 32px; }
.action-row a:hover { text-decoration: underline; }
</style>
