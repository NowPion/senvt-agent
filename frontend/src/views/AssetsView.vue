<script setup lang="ts">
import { onMounted, ref } from 'vue';
import { ElMessage } from 'element-plus';
import { api } from '../api/client';
import type { DatasourceRead, HostRead, K8sClusterRead, RegistryRead } from '../types/domain';

const activeTab = ref('hosts');
const hosts = ref<HostRead[]>([]);
const registries = ref<RegistryRead[]>([]);
const clusters = ref<K8sClusterRead[]>([]);
const datasources = ref<DatasourceRead[]>([]);

const hostForm = ref({
  name: '',
  ip: '',
  port: 22,
  username: 'ops',
  auth_type: 'private_key',
  secret_material: '',
  use_sudo: true,
  env: 'prod',
});

const registryForm = ref({
  name: '',
  url: '',
  username: '',
  password: '',
});

const clusterForm = ref({
  name: '',
  env: 'prod',
  allowed_namespaces: 'default',
  diagnostic_kubeconfig: '',
  executor_kubeconfig: '',
});

const datasourceForm = ref({
  name: 'Local Prometheus',
  url: 'http://127.0.0.1:9090',
  host_id: '' as string | null,
  cluster_id: '' as string | null,
  bearer_token: '',
});

const webhookEndpoint = `${window.location.origin}/api/v1/webhooks/alertmanager`;

async function loadAssets() {
  const [h, r, c, d] = await Promise.all([
    api.listHosts(),
    api.listRegistries(),
    api.listK8sClusters(),
    api.listDatasources(),
  ]);
  hosts.value = h;
  registries.value = r;
  clusters.value = c;
  datasources.value = d;
}

async function addHost() {
  try {
    await api.createHost(hostForm.value);
    ElMessage.success('SSH 主机已加密纳管');
    hostForm.value.secret_material = '';
    await loadAssets();
  } catch (err) {
    ElMessage.error(err instanceof Error ? err.message : '添加失败');
  }
}

async function probeHost(id: string) {
  try {
    const caps = await api.probeHost(id);
    ElMessage.success(`探测成功：Docker=${caps.has_docker}, CPU=${caps.cpu_cores}核`);
    await loadAssets();
  } catch (err) {
    ElMessage.error(err instanceof Error ? err.message : 'SSH 探测失败');
  }
}

async function addRegistry() {
  try {
    await api.createRegistry(registryForm.value);
    ElMessage.success('私有镜像仓库凭证已加密保存');
    registryForm.value.password = '';
    await loadAssets();
  } catch (err) {
    ElMessage.error(err instanceof Error ? err.message : '保存镜像仓库失败');
  }
}

async function addCluster() {
  try {
    await api.createK8sCluster({
      name: clusterForm.value.name,
      env: clusterForm.value.env,
      allowed_namespaces: clusterForm.value.allowed_namespaces.split(',').map((s) => s.trim()).filter(Boolean),
      diagnostic_kubeconfig: clusterForm.value.diagnostic_kubeconfig,
      executor_kubeconfig: clusterForm.value.executor_kubeconfig || null,
    });
    ElMessage.success('K8s 集群已加密纳管');
    clusterForm.value.diagnostic_kubeconfig = '';
    clusterForm.value.executor_kubeconfig = '';
    await loadAssets();
  } catch (err) {
    ElMessage.error(err instanceof Error ? err.message : '添加集群失败');
  }
}

async function addDatasource() {
  try {
    await api.createDatasource({
      name: datasourceForm.value.name,
      url: datasourceForm.value.url,
      host_id: datasourceForm.value.host_id || null,
      cluster_id: datasourceForm.value.cluster_id || null,
      bearer_token: datasourceForm.value.bearer_token || null,
    });
    ElMessage.success('Prometheus 数据源已接入');
    datasourceForm.value.bearer_token = '';
    await loadAssets();
  } catch (err) {
    ElMessage.error(err instanceof Error ? err.message : '接入失败');
  }
}

onMounted(loadAssets);
</script>

<template>
  <div class="space-y-5">
    <header>
      <h1 class="text-xl font-semibold text-white">基础设施资产与凭证保险箱</h1>
      <p class="text-sm text-slate-400">零客户端侵入纳管 · AES-256-GCM 信封加密 · 前端与大模型上下文零明文泄漏</p>
    </header>

    <div class="rounded-lg border border-emerald-500/30 bg-emerald-950/20 px-4 py-3 text-xs text-emerald-200 flex items-center justify-between">
      <span>Alertmanager Webhook 接入地址：<code class="font-mono text-emerald-300">{{ webhookEndpoint }}</code></span>
      <span class="text-slate-400">鉴权：Authorization: Bearer &lt;WEBHOOK_TOKEN&gt;</span>
    </div>

    <el-tabs v-model="activeTab">
      <el-tab-pane label="SSH 主机" name="hosts">
        <div class="grid grid-cols-1 lg:grid-cols-12 gap-5">
          <div class="lg:col-span-4 rounded-xl border border-slate-800 bg-slate-900/70 p-4 space-y-3">
            <div class="text-sm font-medium text-white">纳管新主机</div>
            <el-input v-model="hostForm.name" placeholder="主机名 (e.g. prod-web-01)" />
            <div class="grid grid-cols-3 gap-2">
              <el-input v-model="hostForm.ip" placeholder="IP 地址" class="col-span-2" />
              <el-input-number v-model="hostForm.port" :min="1" :max="65535" class="w-full" />
            </div>
            <div class="grid grid-cols-2 gap-2">
              <el-input v-model="hostForm.username" placeholder="SSH 用户名" />
              <el-select v-model="hostForm.env">
                <el-option label="PROD" value="prod" />
                <el-option label="STAGING" value="staging" />
                <el-option label="DEV" value="dev" />
              </el-select>
            </div>
            <el-input v-model="hostForm.secret_material" type="textarea" :rows="3" placeholder="SSH 私钥或密码" />
            <el-checkbox v-model="hostForm.use_sudo">允许受控 sudo 提权</el-checkbox>
            <el-button type="primary" class="w-full" @click="addHost">加密保存主机</el-button>
          </div>

          <div class="lg:col-span-8">
            <el-table :data="hosts" border class="w-full">
              <el-table-column prop="name" label="名称" />
              <el-table-column prop="ip" label="IP" />
              <el-table-column prop="env" label="环境" width="90" />
              <el-table-column prop="secret_masked" label="凭证" width="90" />
              <el-table-column label="操作" width="130">
                <template #default="{ row }">
                  <el-button size="small" type="success" plain @click="probeHost(row.id)">连通探测</el-button>
                </template>
              </el-table-column>
            </el-table>
          </div>
        </div>
      </el-tab-pane>

      <el-tab-pane label="私有镜像仓库" name="registries">
        <div class="grid grid-cols-1 lg:grid-cols-12 gap-5">
          <div class="lg:col-span-4 rounded-xl border border-slate-800 bg-slate-900/70 p-4 space-y-3">
            <div class="text-sm font-medium text-white">纳管私有镜像仓库</div>
            <el-input v-model="registryForm.name" placeholder="仓库名称 (e.g. Harbor Prod)" />
            <el-input v-model="registryForm.url" placeholder="仓库域名 (e.g. harbor.corp.local)" />
            <el-input v-model="registryForm.username" placeholder="拉取账号" />
            <el-input v-model="registryForm.password" type="password" show-password placeholder="拉取密码 / Token" />
            <el-button type="primary" class="w-full" @click="addRegistry">加密保存镜像仓库</el-button>
          </div>
          <div class="lg:col-span-8">
            <el-table :data="registries" border>
              <el-table-column prop="name" label="名称" />
              <el-table-column prop="url" label="仓库地址" />
              <el-table-column prop="username" label="账号" width="140" />
              <el-table-column prop="secret_masked" label="凭证" width="90" />
            </el-table>
          </div>
        </div>
      </el-tab-pane>

      <el-tab-pane label="Kubernetes 集群" name="k8s">
        <div class="grid grid-cols-1 lg:grid-cols-12 gap-5">
          <div class="lg:col-span-5 rounded-xl border border-slate-800 bg-slate-900/70 p-4 space-y-3">
            <div class="text-sm font-medium text-white">纳管 K8s 集群（支持读写双凭证分离）</div>
            <el-input v-model="clusterForm.name" placeholder="集群名称" />
            <el-input v-model="clusterForm.allowed_namespaces" placeholder="允许纳管的 Namespace（逗号分隔）" />
            <el-input v-model="clusterForm.diagnostic_kubeconfig" type="textarea" :rows="3" placeholder="只读 Diagnostic Kubeconfig (必填)" />
            <el-input v-model="clusterForm.executor_kubeconfig" type="textarea" :rows="3" placeholder="执行 Executor Kubeconfig (可选)" />
            <el-button type="primary" class="w-full" @click="addCluster">加密保存集群</el-button>
          </div>
          <div class="lg:col-span-7">
            <el-table :data="clusters" border>
              <el-table-column prop="name" label="集群名称" />
              <el-table-column prop="env" label="环境" width="90" />
              <el-table-column label="允许命名空间">
                <template #default="{ row }">{{ row.allowed_namespaces.join(', ') }}</template>
              </el-table-column>
              <el-table-column prop="secret_masked" label="凭证" width="90" />
            </el-table>
          </div>
        </div>
      </el-tab-pane>

      <el-tab-pane label="Prometheus 数据源" name="prom">
        <div class="grid grid-cols-1 lg:grid-cols-12 gap-5">
          <div class="lg:col-span-4 rounded-xl border border-slate-800 bg-slate-900/70 p-4 space-y-3">
            <el-input v-model="datasourceForm.name" placeholder="数据源名称" />
            <el-input v-model="datasourceForm.url" placeholder="http://127.0.0.1:9090" />
            <el-select v-model="datasourceForm.host_id" clearable placeholder="绑定主机范围 (可选)" class="w-full">
              <el-option v-for="h in hosts" :key="h.id" :label="`${h.name} (${h.ip})`" :value="h.id" />
            </el-select>
            <el-select v-model="datasourceForm.cluster_id" clearable placeholder="绑定 K8s 集群范围 (可选)" class="w-full">
              <el-option v-for="c in clusters" :key="c.id" :label="c.name" :value="c.id" />
            </el-select>
            <el-input v-model="datasourceForm.bearer_token" type="password" placeholder="Bearer Token (可选)" />
            <el-button type="primary" class="w-full" @click="addDatasource">保存数据源</el-button>
          </div>
          <div class="lg:col-span-8">
            <el-table :data="datasources" border>
              <el-table-column prop="name" label="名称" />
              <el-table-column prop="url" label="Endpoint" />
              <el-table-column prop="secret_masked" label="凭证" width="90" />
            </el-table>
          </div>
        </div>
      </el-tab-pane>
    </el-tabs>
  </div>
</template>
