<script setup lang="ts">
import { computed, reactive, ref } from 'vue';
import { api } from '../../app/api';
import type { EnvironmentType } from '../../shared/types';
import type { AlertWebhookRead, HostRead, K8sClusterRead } from './types';
import type { AssetKind } from './useAssets';
import AssetForm from './AssetForm.vue';

type ServiceKind = Exclude<AssetKind, 'hosts'>;
type Options<T> = { rows: T[]; loading: boolean; error: string };
const props = defineProps<{ kind: ServiceKind; hosts: Options<HostRead>; clusters: Options<K8sClusterRead> }>();
defineEmits<{ saved: [kind: ServiceKind]; retry: [kind: 'hosts' | 'k8s'] }>();
const titles = {
  registries: '接入私有镜像仓库', k8s: '接入 Kubernetes 集群',
  prom: '接入 Prometheus 数据源', webhooks: '添加告警通知通道',
};
const providers = { feishu: '飞书机器人', wecom: '企业微信机器人', dingtalk: '钉钉机器人', generic: '通用 JSON Webhook' };
const name = ref(props.kind === 'prom' ? 'Local Prometheus' : '');
const registry = reactive({ url: '', username: '', password: '' });
const cluster = reactive({ env: 'prod' as EnvironmentType, namespaces: 'default', diagnostic: '', executor: '' });
const source = reactive({ url: 'http://127.0.0.1:9090', host_id: '', cluster_id: '', bearer_token: '' });
const webhook = reactive({ provider: 'feishu' as AlertWebhookRead['provider'], url: '' });
const namespaces = computed(() => cluster.namespaces.split(/[,，]/).map((item) => item.trim()).filter(Boolean));
const valid = computed(() => {
  if (!name.value.trim()) return false;
  switch (props.kind) {
    case 'registries': return Boolean(registry.url.trim() && registry.username.trim() && registry.password);
    case 'k8s': return namespaces.value.length > 0 && !!cluster.diagnostic.trim();
    case 'prom': return !!source.url.trim();
    case 'webhooks': return !!webhook.url.trim();
  }
});
const summary = computed(() => {
  switch (props.kind) {
    case 'registries': return `${name.value} · ${registry.url} · ${registry.username}`;
    case 'k8s': return `${name.value} · ${cluster.env.toUpperCase()} · ${namespaces.value.join(', ')} · ${cluster.executor.trim() ? '含执行凭据' : '仅诊断'}`;
    case 'prom': return `${name.value} · ${source.url}`;
    case 'webhooks': return `${name.value} · ${providers[webhook.provider]}`;
  }
});

async function save() {
  const label = name.value.trim();
  switch (props.kind) {
    case 'registries':
      await api.createRegistry({ name: label, url: registry.url.trim(), username: registry.username.trim(), password: registry.password });
      registry.password = '';
      break;
    case 'k8s':
      await api.createK8sCluster({
        name: label, env: cluster.env, allowed_namespaces: namespaces.value,
        diagnostic_kubeconfig: cluster.diagnostic, executor_kubeconfig: cluster.executor.trim() ? cluster.executor : null,
      });
      cluster.diagnostic = '';
      cluster.executor = '';
      break;
    case 'prom':
      await api.createDatasource({
        name: label, url: source.url.trim(), host_id: source.host_id || null,
        cluster_id: source.cluster_id || null, bearer_token: source.bearer_token || null,
      });
      source.bearer_token = '';
      break;
    case 'webhooks':
      await api.createAlertWebhook({ name: label, provider: webhook.provider, url: webhook.url.trim() });
      webhook.url = '';
      break;
  }
  name.value = '';
}
</script>

<template>
  <AssetForm :title="titles[kind]" :summary="summary" :valid="valid" :save="save" @saved="$emit('saved', kind)">
    <el-form-item label="名称" required><el-input v-model="name" /></el-form-item>
    <template v-if="kind === 'registries'">
      <el-form-item label="仓库域名" required><el-input v-model="registry.url" placeholder="harbor.example.org" /></el-form-item>
      <el-form-item label="拉取账号" required><el-input v-model="registry.username" /></el-form-item>
      <el-form-item label="拉取密码或令牌" required>
        <el-input v-model="registry.password" type="password" autocomplete="new-password" show-password />
      </el-form-item>
    </template>
    <template v-else-if="kind === 'k8s'">
      <el-form-item label="环境" required>
        <el-select v-model="cluster.env"><el-option v-for="env in ['prod', 'staging', 'dev']" :key="env" :label="env.toUpperCase()" :value="env" /></el-select>
      </el-form-item>
      <el-form-item label="允许的命名空间" required><el-input v-model="cluster.namespaces" placeholder="用逗号分隔多个名称" /></el-form-item>
      <el-form-item label="只读诊断 Kubeconfig" required>
        <el-input v-model="cluster.diagnostic" type="textarea" :rows="4" :spellcheck="false" autocomplete="off" />
      </el-form-item>
      <p class="muted text-xs mb-3">请用 RBAC 限制诊断账号的权限，不要使用 K3s 管理员配置。填写后端可达、证书匹配的 HTTPS 地址，使用内嵌 CA 和令牌或客户端证书。</p>
      <el-form-item label="执行 Kubeconfig（可选）">
        <el-input v-model="cluster.executor" type="textarea" :rows="4" :spellcheck="false" autocomplete="off" />
      </el-form-item>
      <p class="muted text-xs mb-4">留空时禁止发布和执行变更。保存不会自动连接，请在列表中检查连接与权限。</p>
    </template>
    <template v-else-if="kind === 'prom'">
      <el-form-item label="数据源地址" required><el-input v-model="source.url" /></el-form-item>
      <el-form-item label="绑定主机（可选）">
        <el-select v-model="source.host_id" clearable filterable :loading="hosts.loading" placeholder="不限主机">
          <el-option v-for="row in hosts.rows" :key="row.id" :label="`${row.name} (${row.ip})`" :value="row.id" />
        </el-select>
        <el-button v-if="hosts.error" link type="danger" @click="$emit('retry', 'hosts')">主机列表加载失败，重试</el-button>
      </el-form-item>
      <el-form-item label="绑定集群（可选）">
        <el-select v-model="source.cluster_id" clearable filterable :loading="clusters.loading" placeholder="不限集群">
          <el-option v-for="row in clusters.rows" :key="row.id" :label="row.name" :value="row.id" />
        </el-select>
        <el-button v-if="clusters.error" link type="danger" @click="$emit('retry', 'k8s')">集群列表加载失败，重试</el-button>
      </el-form-item>
      <el-form-item label="Bearer Token（可选）"><el-input v-model="source.bearer_token" type="password" autocomplete="new-password" /></el-form-item>
    </template>
    <template v-else>
      <el-form-item label="通知渠道" required>
        <el-select v-model="webhook.provider"><el-option v-for="(label, id) in providers" :key="id" :label="label" :value="id" /></el-select>
      </el-form-item>
      <el-form-item label="Webhook 地址" required>
        <el-input v-model="webhook.url" type="password" autocomplete="new-password" show-password />
      </el-form-item>
      <p class="muted text-xs mb-4">保存后可向该通道发送一条测试通知，确认值班人员能收到告警。</p>
    </template>
  </AssetForm>
</template>
