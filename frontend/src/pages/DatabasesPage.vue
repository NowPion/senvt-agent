<script setup lang="ts">
import { computed, ref, shallowRef, onBeforeUnmount, onMounted, watch } from 'vue';
import { useRoute, useRouter } from 'vue-router';
import { api } from '../app/api';
import { ApiError } from '../shared/api/http';
import type { HostRead } from '../features/assets/types';
import {
  connectionLabel, engines, matchesTlsPreview, type DatabaseProfile, type DatabaseSnapshot, type DatabaseTlsPreview,
} from '../features/databases/api';
import DatabaseTlsDialog from '../features/databases/DatabaseTlsDialog.vue';
import DatabaseEditor from '../features/databases/DatabaseEditor.vue';
import DatabaseReport from '../features/databases/DatabaseReport.vue';
import QueryWorkbench from '../features/databases/QueryWorkbench.vue';

const route = useRoute();
const router = useRouter();
const profiles = ref<DatabaseProfile[]>([]);
const hosts = shallowRef<HostRead[]>([]);
const hostState = ref<'idle' | 'loading' | 'ready' | 'failed'>('idle');
const selected = ref('');
const active = computed(() => profiles.value.find((row) => row.id === selected.value));
const filter = ref('');
const visible = computed(() => {
  const needle = filter.value.trim().toLowerCase();
  return profiles.value.filter((row) => [row.name, row.host, row.engine, row.database, row.username]
    .some((field) => field.toLowerCase().includes(needle)));
});
const mode = ref<'new' | 'edit' | 'delete' | 'view'>('view');
const loading = ref(true);
const loadError = ref('');
const saving = ref(false);
type Inspection = 'test' | 'status' | 'sync';
const pending = ref<Inspection | ''>('');
const progress = ref('');
const review = shallowRef<{ certificate: DatabaseTlsPreview; resolve: (trust: boolean) => void }>();
const message = ref('');
const error = ref('');
const snapshot = shallowRef<DatabaseSnapshot>();
const querying = ref(false);
let request: AbortController | undefined;
let disposed = false;

function decideTrust(trust: boolean) {
  review.value?.resolve(trust);
  review.value = undefined;
}
function reset() {
  request?.abort();
  decideTrust(false);
  request = undefined;
  pending.value = '';
  progress.value = '';
  message.value = '';
  error.value = '';
  snapshot.value = undefined;
  querying.value = false;
}
function select(id: string) {
  if (saving.value || (mode.value === 'view' && id === selected.value)) return;
  reset();
  selected.value = id;
  mode.value = 'view';
  if (route.query.connectionId !== (id || undefined)) {
    void router.replace({ query: { ...route.query, connectionId: id || undefined }, hash: route.hash });
  }
}
function applyRoute() {
  const target = route.query.connectionId;
  if (target === undefined) {
    select(profiles.value[0]?.id ?? '');
    return;
  }
  if (target === selected.value && active.value) return;
  reset();
  selected.value = typeof target === 'string' ? target : '';
  mode.value = 'view';
  filter.value = '';
}
watch(() => route.query.connectionId, () => {
  if (!loading.value) {
    saving.value = false;
    applyRoute();
  }
});
function start(action: 'new' | 'edit' | 'delete') {
  reset();
  mode.value = action;
}
let hostRequest: Promise<void> | undefined;
function loadHosts() {
  if (hostState.value === 'loading') return;
  hostRequest = fetchHosts();
}
async function fetchHosts() {
  hostState.value = 'loading';
  try {
    hosts.value = (await api.listHosts()).filter(host => host.host_key_fingerprint?.trim());
    hostState.value = 'ready';
  } catch {
    hosts.value = [];
    hostState.value = 'failed';
  }
}
async function load() {
  loading.value = true;
  loadError.value = '';
  try {
    profiles.value = await api.listDatabases();
    if (disposed) return;
    applyRoute();
    if (profiles.value.some(row => row.ssh)) void loadHosts();
  } catch (cause) {
    loadError.value = cause instanceof Error ? cause.message : '无法读取已保存的连接';
  } finally {
    loading.value = false;
  }
}
function saved(row: DatabaseProfile) {
  const index = profiles.value.findIndex((item) => item.id === row.id);
  if (index < 0) profiles.value.push(row);
  else profiles.value[index] = row;
  saving.value = false;
  filter.value = '';
  select(row.id);
  message.value = '连接已保存';
}
async function remove() {
  if (!active.value || saving.value) return;
  const id = active.value.id;
  saving.value = true;
  error.value = '';
  try {
    await api.deleteDatabase(id);
    profiles.value = profiles.value.filter((item) => item.id !== id);
    if (disposed || selected.value !== id) return;
    saving.value = false;
    select(visible.value[0]?.id ?? profiles.value[0]?.id ?? '');
  } catch (cause) {
    error.value = cause instanceof Error ? cause.message : '删除连接失败';
  } finally {
    saving.value = false;
  }
}
async function verifyCertificate(profile: DatabaseProfile, signal: AbortSignal) {
  progress.value = '正在读取数据库证书…';
  const [certificate] = await Promise.all([api.previewDatabaseTls(profile.id, signal), hostRequest]);
  if (signal.aborted) return false;
  if (!matchesTlsPreview(certificate, profile, hosts.value)) {
    throw new Error('证书信息有误或连接目标已变更，请检查连接后重新测试。');
  }
  progress.value = '请核实数据库证书指纹';
  const accepted = await new Promise<boolean>(resolve => { review.value = { certificate, resolve }; });
  if (!accepted || signal.aborted) return false;
  progress.value = '正在保存证书指纹…';
  try {
    await api.trustDatabaseTls(profile.id, certificate, signal);
  } catch (cause) {
    const detail = cause instanceof Error ? `（${cause.message}）` : '';
    throw new Error(`信任证书失败${detail}，请重新测试连接。`);
  }
  return !signal.aborted;
}
async function runInspection(action: Inspection, id: string, signal: AbortSignal) {
  if (action === 'test') {
    const result = await api.testDatabase(id, signal);
    if (!signal.aborted) message.value = `连接成功，用时 ${result.latency_ms} ms`;
  } else if (action === 'sync') {
    const result = await api.syncDatabaseNames(id, signal);
    if (signal.aborted) return;
    const index = profiles.value.findIndex(item => item.id === id);
    if (index < 0 || result.id !== id) throw new Error('连接已变更，请刷新后重新同步');
    profiles.value[index] = result;
    message.value += `${message.value ? '，' : ''}已同步 ${result.available_databases?.length ?? 0} 个业务库`;
  } else {
    const result = await api.databaseStatus(id, signal);
    if (!signal.aborted) snapshot.value = result;
  }
}
async function inspect(action: Inspection) {
  const profile = active.value;
  if (!profile || pending.value) return;
  request = new AbortController();
  const { signal } = request;
  pending.value = action;
  progress.value = '正在连接数据库…';
  querying.value = false;
  message.value = error.value = '';
  try {
    try {
      await runInspection(action, profile.id, signal);
      return;
    } catch (cause) {
      if (signal.aborted || !profile.tls || profile.ssh?.target !== 'container' ||
          !(cause instanceof ApiError && cause.databaseTlsVerifyFailed)) throw cause;
    }
    if (!await verifyCertificate(profile, signal) || signal.aborted) return;
    progress.value = '已信任证书，正在重试…';
    await runInspection(action, profile.id, signal);
    if (!signal.aborted && action === 'test' && profile.engine !== 'redis') {
      progress.value = `${message.value}，正在同步库名…`;
      await runInspection('sync', profile.id, signal);
    }
  } catch (cause) {
    if (!signal.aborted) {
      const detail = cause instanceof Error ? cause.message : '请求失败，请检查网络和账号权限';
      error.value = message.value ? `同步库名失败：${detail}` : detail;
      if (snapshot.value) error.value += '。下方保留上次采集的结果。';
    }
  } finally {
    if (!signal.aborted) {
      pending.value = '';
      progress.value = '';
      request = undefined;
    }
  }
}
onMounted(load);
onBeforeUnmount(() => {
  disposed = true;
  reset();
});
</script>

<template>
  <div>
    <header class="page-head">
      <div><h1>数据库管理</h1><p>按需查看 MySQL、PostgreSQL 和 Redis 的运行状态与慢查询。</p></div>
      <el-button type="primary" :disabled="loading || !!loadError || mode !== 'view'" @click="start('new')">新建连接</el-button>
    </header>
    <p v-if="loading" class="panel empty-state" role="status">正在读取连接列表…</p>
    <section v-else-if="loadError" class="panel empty-state" role="alert">
      <p class="mb-3">{{ loadError }}</p><el-button @click="load">重试</el-button>
    </section>
    <div v-else class="workspace">
      <aside class="panel inventory" aria-label="数据库连接">
        <div class="p-4"><h2 class="font-semibold mb-3">已存连接 · {{ profiles.length }}</h2>
          <el-input v-model="filter" type="search" clearable aria-label="筛选连接" placeholder="名称、地址或类型" />
          <p v-if="mode === 'view' && hostState === 'failed'" role="alert" class="error mt-2">
            SSH 主机名称加载失败 <el-button text @click="loadHosts">重试</el-button>
          </p>
        </div>
        <div v-if="visible.length" class="connections">
          <button v-for="row in visible" :key="row.id" type="button" :aria-pressed="selected === row.id && mode !== 'new'"
            :aria-label="`选择${row.name}`" :aria-describedby="`route-${row.id}`" :disabled="mode !== 'view'" @click="select(row.id)">
            <strong>{{ row.name }}</strong><span>{{ engines[row.engine] }}</span>
            <small :id="`route-${row.id}`">{{ connectionLabel(row.ssh, hosts) }}</small>
            <small>{{ row.host }}:{{ row.port }}{{ row.database ? ` / ${row.database}` : '' }}</small>
          </button>
        </div>
        <p v-else class="empty-state">{{ profiles.length ? '没有匹配的连接' : '还没有保存连接' }}</p>
      </aside>
      <DatabaseEditor v-if="mode === 'edit' || mode === 'new'" :key="mode" :profile="mode === 'edit' ? active : undefined"
        :hosts="hosts" :host-state="hostState" @load-hosts="loadHosts"
        @busy="saving = $event" @saved="saved" @cancel="mode = 'view'" />
      <section v-else-if="!active && route.query.connectionId !== undefined" class="panel empty-state" role="alert">
        <h2 class="font-semibold mb-2">链接中的连接无效或已删除</h2>
        <p>请选择已保存的连接，或新建连接。</p>
      </section>
      <section v-else-if="!active" class="panel empty-state">
        <h2 class="font-semibold mb-2">添加第一个只读连接</h2>
        <p>点击“新建连接”，填写主机、端口和只读账号。密码由本机密钥加密保存。</p>
        <p>测试连接、同步库名、刷新状态或打开只读查询时才会访问实例。</p>
      </section>
      <section v-else-if="mode === 'delete'" class="panel p-5 space-y-3 break-all">
        <h2 class="font-semibold">删除连接“{{ active.name }}”？</h2>
        <p class="muted">将从本机移除连接配置和加密密码。远端数据库和数据不受影响。</p>
        <p v-if="error" role="alert" class="error">{{ error }}</p>
        <div class="flex gap-2 flex-wrap">
          <el-button :disabled="saving" @click="select(active.id)">取消</el-button>
          <el-button type="danger" :loading="saving" @click="remove">确认删除</el-button>
        </div>
      </section>
      <section v-else class="panel">
        <header class="panel-head">
          <h2>{{ active.name }}</h2>
          <div class="flex gap-2">
            <el-button text @click="start('edit')">编辑</el-button>
            <el-button text type="danger" @click="start('delete')">删除</el-button>
          </div>
        </header>
        <div class="p-4 space-y-3">
          <div class="details">
            <p class="break-all">{{ engines[active.engine] }} · {{ connectionLabel(active.ssh, hosts) }}</p>
            <p class="break-all">{{ active.host }}:{{ active.port }}{{ active.database ? ` / ${active.database}` : '' }}</p>
            <p class="muted text-sm break-all">{{ active.username || '默认账号' }} · {{ active.has_password ? '密码已加密' : '未保存密码' }} · {{ active.tls ? 'TLS 证书校验' : '未启用 TLS' }}</p>
          </div>
          <div class="flex gap-2 flex-wrap">
            <el-button :loading="pending === 'test'" :disabled="!!pending" @click="inspect('test')">测试连接</el-button>
            <el-button type="primary" :loading="pending === 'status'" :disabled="!!pending" @click="inspect('status')">刷新状态</el-button>
            <el-button v-if="active.engine !== 'redis'" :loading="pending === 'sync'" :disabled="!!pending" @click="inspect('sync')">同步库名</el-button>
            <el-button v-if="active.engine !== 'redis'" :disabled="!!pending || !active.database" :aria-expanded="querying"
              @click="querying = !querying; error = message = ''">{{ querying ? '关闭查询' : '只读查询' }}</el-button>
          </div>
          <p v-if="pending || message" class="feedback" role="status">{{ pending ? progress : message }}</p>
          <DatabaseTlsDialog v-if="review" :certificate="review.certificate" @decide="decideTrust" />
          <p v-if="error" role="alert" class="error">{{ error }}</p>
          <template v-if="active.engine !== 'redis'">
            <p v-if="active.available_databases" class="muted text-sm break-words">运维助手可选库 · {{ active.available_databases.join('、') || '未发现可用业务库，请检查账号权限' }}</p>
            <p v-else class="muted text-sm">点击“同步库名”，即可在运维助手中分别选择此账号可见的业务库。</p>
            <p v-if="!active.database" class="muted text-sm">如需在本页使用只读查询，请编辑连接并指定默认库。</p>
          </template>
          <p v-if="!querying && !snapshot && !pending" class="muted text-sm">点击“刷新状态”读取一次运行指标、{{ active.engine === 'redis' ? '键空间' : '库表容量' }}、活动连接和慢查询。完成后自动断开。</p>
        </div>
        <QueryWorkbench v-if="querying" :key="active.id" :id="active.id" />
        <DatabaseReport v-else-if="snapshot" :report="snapshot" :engine="active.engine" />
      </section>
    </div>
  </div>
</template>

<style scoped>
.workspace { display:grid; grid-template-columns:minmax(0,1fr); align-items:start; gap:16px }
.inventory { min-width:0 }
.connections { display:grid; padding:0 10px 10px; max-height:240px; overflow:auto; gap:4px }
.connections button { border-radius:var(--control-radius); display:grid; align-items:center; gap:4px 8px; grid-template-columns:minmax(0,1fr) auto; text-align:left; padding:12px; overflow-wrap:anywhere }
.connections button:hover { background:var(--soft) }
.connections button[aria-pressed=true] { background:var(--selection); color:var(--accent) }
.connections small { grid-column:1/-1; color:var(--muted); font-size:.8125rem }
.connections span { font-size:.75rem; font-weight:550 }
.error { color:var(--danger); font-size:.875rem }
.feedback { color:var(--success); font-size:.875rem }
@media(min-width:1024px) { .workspace { grid-template-columns:minmax(224px,26%) minmax(0,1fr) } .connections { max-height:62vh } }
</style>
