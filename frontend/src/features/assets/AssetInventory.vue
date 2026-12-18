<script setup lang="ts">
import { computed, onBeforeUnmount, ref, shallowRef } from 'vue';
import { api } from '../../app/api';
import { categories, type AssetKind, type useAssets } from './useAssets';
import ClusterProbe from './ClusterProbe.vue';
import DiagnosticTokenDialog from './DiagnosticTokenDialog.vue';
import type { HostRead, RegistryRead, K8sClusterRead, DatasourceRead, AlertWebhookRead } from './types';

type Asset = HostRead | RegistryRead | K8sClusterRead | DatasourceRead | AlertWebhookRead;
const props = defineProps<{ kind: AssetKind; collection: ReturnType<typeof useAssets>['assets'][AssetKind] }>();
const emit = defineEmits<{ refresh: [] }>();
const title = computed(() => categories.find((item) => item.id === props.kind)?.label);
const state = computed(() => props.collection.state);
const search = ref('');
const revealedWebhook = ref('');
const rows = computed<Asset[]>(() => {
  const term = search.value.trim().toLowerCase();
  if (!term) return state.value.rows;
  return state.value.rows.filter((row) => {
    const address = 'ip' in row ? row.ip : 'url' in row && !('provider' in row) ? row.url : '';
    return row.name.toLowerCase().includes(term) || address.toLowerCase().includes(term);
  });
});
const actionNames = { probe: '连通探测', test: '发送测试通知', remove: '删除' };
type Action = keyof typeof actionNames;
const pending = shallowRef<{ row: Asset; action: Action }>();
const checking = shallowRef<K8sClusterRead>();
const updating = shallowRef<{ cluster: K8sClusterRead; role: 'diagnostic' | 'executor' }>();
function tokenSaved() {
  failed.value = false;
  const kindLabel = updating.value?.role === 'executor' ? '执行令牌' : '诊断令牌';
  result.value = `${updating.value?.cluster.name} 已更新${kindLabel}`;
  updating.value = undefined;
}
const working = ref(false);
const result = ref('');
const failed = ref(false);
let active = true;
onBeforeUnmount(() => { active = false; });

function webhookOrigin(url: string) {
  try {
    return new URL(url).origin;
  } catch {
    return '地址已隐藏';
  }
}

async function apply() {
  if (!pending.value || working.value) return;
  const { action, row } = pending.value;
  working.value = true;
  result.value = '';
  failed.value = false;
  try {
    if (action === 'probe') {
      const caps = await api.probeHost(row.id);
      result.value = `${row.name} 探测成功，${caps.cpu_cores} 核，${caps.has_docker ? '检测到 Docker' : '未检测到 Docker'}`;
    } else if (action === 'test') {
      const { ok, detail } = await api.testAlertWebhook(row.id);
      failed.value = !ok;
      result.value = `${row.name} 测试通知发送${ok ? '成功' : '失败'} · ${detail}`;
    } else {
      await props.collection.remove(row.id);
      result.value = `已删除${title.value}「${row.name}」`;
    }
    if (active && action !== 'test') emit('refresh');
  } catch (error) {
    failed.value = true;
    result.value = `${row.name} ${actionNames[action]}失败${error instanceof Error ? ` · ${error.message}` : ''}`;
  } finally {
    working.value = false;
    pending.value = undefined;
  }
}
</script>

<template>
  <section class="panel min-w-0">
    <div class="panel-head flex-wrap gap-3">
      <h2>{{ title }} <span v-if="state.loaded && !state.loading" class="muted text-sm font-normal">{{ state.rows.length }}</span></h2>
      <div class="flex flex-wrap items-center gap-3">
        <a href="#connect-asset" class="text-[var(--accent)] lg:hidden">新增资产</a>
        <el-button :loading="state.loading" :disabled="working" @click="$emit('refresh')">刷新列表</el-button>
      </div>
    </div>
    <div v-if="result" class="px-4 pt-4">
      <el-alert :title="result" :type="failed ? 'error' : 'success'" show-icon @close="result = ''" />
    </div>
    <div v-if="state.loading" role="status" class="empty-state">正在加载{{ title }}…</div>
    <div v-else-if="state.error" role="alert" class="empty-state space-y-3">
      <p class="break-words">{{ title }}加载失败 · {{ state.error }}</p>
      <el-button @click="$emit('refresh')">重新加载</el-button>
    </div>
    <div v-else-if="!state.rows.length" class="empty-state space-y-2">
      <p class="font-semibold text-[var(--ink)]">尚未添加{{ title }}</p>
      <p v-if="kind === 'hosts'">保存主机后，先探测连通性，再进入主机运维查看资源和容器。</p>
      <a href="#connect-asset" class="inline-block text-[var(--accent)]">添加{{ title }}</a>
    </div>
    <template v-else>
      <div class="p-4 pb-1"><el-input v-model="search" clearable aria-label="筛选资产" :placeholder="kind === 'hosts' ? '筛选名称或 IP' : '筛选资产名称'" /></div>
      <div v-if="!rows.length" class="empty-state">未找到匹配的资产，请调整筛选条件。</div>
      <article v-for="row in rows" :key="row.id" class="asset-row">
        <div class="min-w-0 space-y-1 break-all">
          <div class="flex flex-wrap items-center gap-2">
            <h3 class="text-sm font-semibold">{{ row.name }}</h3>
            <el-tag v-if="'env' in row" size="small" type="info">{{ row.env.toUpperCase() }}</el-tag>
            <el-tag v-if="'ip' in row" size="small" effect="plain" type="info">{{ row.host_key_fingerprint ? '已记录指纹' : '待探测' }}</el-tag>
            <el-tag v-if="'allowed_namespaces' in row" size="small" effect="plain" type="info">
              {{ row.executor_configured ? '已配执行凭据' : '仅诊断' }}
            </el-tag>
            <el-tag v-if="'provider' in row" size="small" effect="plain" type="info">{{ row.enabled ? '已启用' : '未启用' }}</el-tag>
          </div>
          <p v-if="'ip' in row" class="muted mono text-xs">{{ row.username }}@{{ row.ip }}:{{ row.port }}</p>
          <p v-else-if="'allowed_namespaces' in row" class="muted text-xs">命名空间 {{ row.allowed_namespaces.join(', ') }} · 凭证 {{ row.secret_masked }}</p>
          <div v-else-if="'provider' in row" class="muted text-xs">
            {{ row.provider }} · {{ revealedWebhook === row.id ? row.url : webhookOrigin(row.url) }}
            <el-button link type="primary" :aria-pressed="revealedWebhook === row.id" @click="revealedWebhook = revealedWebhook === row.id ? '' : row.id">
              {{ revealedWebhook === row.id ? '隐藏地址' : '查看地址' }}
            </el-button>
          </div>
          <p v-else class="muted text-xs"><span class="mono">{{ row.url }}</span><span v-if="'username' in row"> · {{ row.username }}</span> · 凭证 {{ row.secret_masked }}</p>
        </div>
        <div class="flex flex-wrap gap-2 items-center actions">
          <template v-if="'ip' in row">
            <a class="text-[var(--accent)] mr-1" :href="`/hosts?hostId=${encodeURIComponent(row.id)}`">主机运维</a>
            <el-button :disabled="working" @click="pending = { action: 'probe', row }">连通探测</el-button>
          </template>
          <a v-if="'allowed_namespaces' in row" class="text-[var(--accent)] mr-1" :href="`/k8s?clusterId=${encodeURIComponent(row.id)}`">查看总览</a>
          <el-button v-if="'allowed_namespaces' in row" :disabled="working" aria-haspopup="dialog" @click="checking = row">检查连接与权限</el-button>
          <el-button v-if="'allowed_namespaces' in row && row.can_update_token" :disabled="working" aria-haspopup="dialog"
            @click="updating = { cluster: row, role: 'diagnostic' }; result = ''">更新诊断令牌</el-button>
          <el-button v-if="'allowed_namespaces' in row && row.can_update_executor_token" :disabled="working" aria-haspopup="dialog"
            @click="updating = { cluster: row, role: 'executor' }; result = ''">更新执行令牌</el-button>
          <el-button v-if="'provider' in row" :disabled="working" @click="pending = { action: 'test', row }">发送测试</el-button>
          <el-button text type="danger" :disabled="working" @click="pending = { action: 'remove', row }">删除</el-button>
        </div>
      </article>
    </template>
    <DiagnosticTokenDialog v-if="updating" :key="`${updating.cluster.id}:${updating.role}`" :cluster="updating.cluster" :role="updating.role" @close="updating = undefined" @saved="tokenSaved" />
    <ClusterProbe v-if="checking" :key="checking.id" :cluster="checking" @close="checking = undefined" />
    <el-dialog v-if="pending" :model-value="true" :title="`确认${actionNames[pending.action]}`" width="min(440px, 94vw)"
      :show-close="!working" :close-on-click-modal="false" :close-on-press-escape="!working" @close="pending = undefined">
      <p class="mb-2 break-all">{{ title }} · <strong>{{ pending.row.name }}</strong>
        <span v-if="'ip' in pending.row"> ({{ pending.row.ip }}:{{ pending.row.port }} · {{ pending.row.env }})</span>
      </p>
      <p v-if="pending.action === 'remove'">删除后将移除该配置和相关凭证，依赖它的任务可能受影响。此操作无法撤销。</p>
      <p v-else-if="pending.action === 'test'">将向该通道发送一条真实测试通知。</p>
      <p v-else>将连接目标主机并更新主机指纹与能力信息。</p>
      <template #footer>
        <el-button :disabled="working" @click="pending = undefined">取消</el-button>
        <el-button :loading="working" :type="pending.action === 'remove' ? 'danger' : 'primary'" @click="apply">确认{{ actionNames[pending.action] }}</el-button>
      </template>
    </el-dialog>
  </section>
</template>

<style scoped>
.asset-row { display: flex; flex-wrap: wrap; gap: 12px; align-items: center; justify-content: space-between; padding: 16px; }
.asset-row + .asset-row { border-top: 1px solid var(--line); }
.asset-row > :first-child { flex: 1 1 210px; }
.actions .el-button { margin: 0; padding-inline: 10px; }
</style>
