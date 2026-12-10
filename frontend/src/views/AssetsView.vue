<script setup lang="ts">
import { onMounted, ref } from 'vue';
import { ElMessage } from 'element-plus';
import { api } from '../api/client';
import type { AlertWebhookRead, DatasourceRead, HostRead, K8sClusterRead, RegistryRead } from '../types/domain';

const activeTab = ref<'hosts' | 'registries' | 'k8s' | 'prom' | 'webhooks'>('hosts');
const hosts = ref<HostRead[]>([]);
const registries = ref<RegistryRead[]>([]);
const clusters = ref<K8sClusterRead[]>([]);
const datasources = ref<DatasourceRead[]>([]);
const alertWebhooks = ref<AlertWebhookRead[]>([]);

const tabs = [
  { id: 'hosts', label: 'SSH 主机' },
  { id: 'registries', label: '私有镜像仓库' },
  { id: 'k8s', label: 'Kubernetes 集群' },
  { id: 'prom', label: 'Prometheus 数据源' },
  { id: 'webhooks', label: '告警通知 Webhook' },
] as const;

const hostForm = ref({
  name: '',
  ip: '',
  port: 22,
  username: 'root',
  auth_type: 'private_key' as 'private_key' | 'password',
  secret_material: '',
  passphrase: '',
  use_sudo: true,
  env: 'prod',
});
const keyFileInput = ref<HTMLInputElement | null>(null);
const uploadedKeyFileName = ref('');

function triggerKeyFileSelect() {
  keyFileInput.value?.click();
}

function handleKeyFileChange(event: Event) {
  const input = event.target as HTMLInputElement;
  const file = input.files?.[0];
  if (!file) return;
  if (file.size > 64 * 1024) {
    ElMessage.error('私钥文件过大（超过 64KB），请检查是否选错文件');
    input.value = '';
    return;
  }
  const reader = new FileReader();
  reader.onload = () => {
    const content = typeof reader.result === 'string' ? reader.result : '';
    if (!content.trim()) {
      ElMessage.error('私钥文件内容为空');
      return;
    }
    hostForm.value.auth_type = 'private_key';
    hostForm.value.secret_material = content;
    uploadedKeyFileName.value = file.name;
    ElMessage.success(`已读取私钥文件：${file.name}`);
  };
  reader.onerror = () => {
    ElMessage.error('读取私钥文件失败');
  };
  reader.readAsText(file);
  input.value = '';
}

function clearUploadedKey() {
  hostForm.value.secret_material = '';
  uploadedKeyFileName.value = '';
}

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

const webhookForm = ref({
  name: '',
  provider: 'feishu' as 'feishu' | 'wecom' | 'dingtalk' | 'generic',
  url: '',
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
  try {
    alertWebhooks.value = await api.listAlertWebhooks();
  } catch {
    // Non-fatal in isolated tests
  }
}

async function addAlertWebhook() {
  try {
    await api.createAlertWebhook(webhookForm.value);
    ElMessage.success('告警通知通道已保存');
    webhookForm.value.name = '';
    webhookForm.value.url = '';
    await loadAssets();
  } catch (err) {
    ElMessage.error(err instanceof Error ? err.message : '保存通知通道失败');
  }
}

async function removeAlertWebhook(id: string) {
  try {
    await api.deleteAlertWebhook(id);
    ElMessage.success('已删除告警通知通道');
    await loadAssets();
  } catch (err) {
    ElMessage.error(err instanceof Error ? err.message : '删除失败');
  }
}

async function testAlertWebhook(id: string) {
  try {
    const res = await api.testAlertWebhook(id);
    if (res.ok) {
      ElMessage.success(`测试告警发送成功 (${res.detail})`);
    } else {
      ElMessage.error(`发送失败：${res.detail}`);
    }
  } catch (err) {
    ElMessage.error(err instanceof Error ? err.message : '测试发送失败');
  }
}

async function addHost() {
  try {
    await api.createHost({
      name: hostForm.value.name,
      ip: hostForm.value.ip,
      port: hostForm.value.port,
      username: hostForm.value.username,
      auth_type: hostForm.value.auth_type,
      secret_material: hostForm.value.secret_material,
      passphrase: hostForm.value.auth_type === 'private_key' && hostForm.value.passphrase ? hostForm.value.passphrase : null,
      use_sudo: hostForm.value.use_sudo,
      env: hostForm.value.env,
    });
    ElMessage.success('SSH 主机已加密纳管');
    hostForm.value.secret_material = '';
    hostForm.value.passphrase = '';
    uploadedKeyFileName.value = '';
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

async function removeHost(id: string) {
  try {
    await api.deleteHost(id);
    ElMessage.success('SSH 主机及其加密凭证已删除');
    await loadAssets();
  } catch (err) {
    ElMessage.error(err instanceof Error ? err.message : '删除主机失败');
  }
}

async function removeRegistry(id: string) {
  try {
    await api.deleteRegistry(id);
    ElMessage.success('镜像仓库凭证已删除');
    await loadAssets();
  } catch (err) {
    ElMessage.error(err instanceof Error ? err.message : '删除镜像仓库失败');
  }
}

async function removeCluster(id: string) {
  try {
    await api.deleteK8sCluster(id);
    ElMessage.success('K8s 集群及其凭证已删除');
    await loadAssets();
  } catch (err) {
    ElMessage.error(err instanceof Error ? err.message : '删除集群失败');
  }
}

async function removeDatasource(id: string) {
  try {
    await api.deleteDatasource(id);
    ElMessage.success('Prometheus 数据源已删除');
    await loadAssets();
  } catch (err) {
    ElMessage.error(err instanceof Error ? err.message : '删除数据源失败');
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
  <div class="space-y-6">
    <header>
      <h1 class="text-[28px] font-bold tracking-[-0.025em] text-[#1c1c1e] leading-tight">
        基础设施资产与凭证保险箱
      </h1>
      <p class="text-[14px] text-[#6e6e73] mt-1">
        所有 SSH 密钥、Kubeconfig 与仓库密码均采用 AES-256-GCM 加密存储，前端与模型上下文零明文泄漏
      </p>
    </header>

    <!-- Alertmanager Webhook Banner -->
    <div class="ios-card px-5 py-3.5 flex flex-wrap items-center justify-between gap-3">
      <div class="text-[13px] text-[#3a3a3c]">
        Alertmanager Webhook 接入地址：
        <code class="font-mono text-[#007aff] bg-[#007aff]/10 px-2 py-0.5 rounded-md">{{ webhookEndpoint }}</code>
      </div>
      <span class="text-[12px] text-[#6e6e73]">鉴权：Authorization: Bearer &lt;WEBHOOK_TOKEN&gt;</span>
    </div>

    <!-- iOS Segmented Control -->
    <div>
      <div class="ios-segmented">
        <button
          v-for="tab in tabs"
          :key="tab.id"
          type="button"
          class="ios-segmented-btn"
          :class="{ 'is-active': activeTab === tab.id }"
          @click="activeTab = tab.id"
        >
          {{ tab.label }}
        </button>
      </div>
    </div>

    <!-- Hosts -->
    <div v-if="activeTab === 'hosts'" class="grid grid-cols-1 lg:grid-cols-12 gap-5 items-start">
      <div class="lg:col-span-4 ios-card p-5 space-y-3">
        <div class="text-[15px] font-semibold text-[#1c1c1e]">纳管新主机</div>
        <el-input v-model="hostForm.name" placeholder="主机名 (e.g. prod-web-01)" />
        <div class="grid grid-cols-3 gap-2">
          <el-input v-model="hostForm.ip" placeholder="IP 地址" class="col-span-2" />
          <el-input-number v-model="hostForm.port" :min="1" :max="65535" controls-position="right" style="width: 100%" />
        </div>
        <div class="grid grid-cols-2 gap-2">
          <el-input v-model="hostForm.username" placeholder="SSH 用户名 (如 root / ubuntu)" />
          <el-select v-model="hostForm.env">
            <el-option label="PROD" value="prod" />
            <el-option label="STAGING" value="staging" />
            <el-option label="DEV" value="dev" />
          </el-select>
        </div>
        <div class="space-y-1.5">
          <div class="text-[12px] font-medium text-[#6e6e73]">认证方式</div>
          <div class="ios-segmented w-full">
            <button
              type="button"
              class="ios-segmented-btn flex-1"
              :class="{ 'is-active': hostForm.auth_type === 'private_key' }"
              @click="hostForm.auth_type = 'private_key'"
            >
              SSH 私钥
            </button>
            <button
              type="button"
              class="ios-segmented-btn flex-1"
              :class="{ 'is-active': hostForm.auth_type === 'password' }"
              @click="hostForm.auth_type = 'password'"
            >
              密码登录
            </button>
          </div>
        </div>

        <template v-if="hostForm.auth_type === 'private_key'">
          <input
            ref="keyFileInput"
            data-testid="ssh-key-file-input"
            type="file"
            accept=".pem,.key,.pub,.ppk,text/plain,*"
            class="hidden"
            @change="handleKeyFileChange"
          />
          <div class="ios-grouped-item p-3 space-y-2">
            <div class="flex items-center justify-between gap-2">
              <span class="text-[12px] text-[#3a3a3c] truncate">
                {{ uploadedKeyFileName ? `已载入：${uploadedKeyFileName}` : '支持上传 id_ed25519 / id_rsa / .pem 文件' }}
              </span>
              <div class="flex items-center gap-1.5 shrink-0">
                <el-button data-testid="btn-upload-ssh-key" size="small" type="primary" plain @click="triggerKeyFileSelect">
                  上传私钥文件
                </el-button>
                <el-button v-if="uploadedKeyFileName" size="small" text type="danger" @click="clearUploadedKey">
                  清除
                </el-button>
              </div>
            </div>
            <el-input
              v-model="hostForm.secret_material"
              type="textarea"
              :rows="3"
              placeholder="或直接粘贴 -----BEGIN OPENSSH PRIVATE KEY----- 内容"
            />
          </div>
          <el-input
            v-model="hostForm.passphrase"
            type="password"
            show-password
            placeholder="私钥口令 Passphrase（若私钥未加密可留空）"
          />
        </template>

        <el-input
          v-else
          v-model="hostForm.secret_material"
          type="password"
          show-password
          placeholder="SSH 登录密码"
        />

        <el-checkbox v-model="hostForm.use_sudo">允许受控 sudo 提权</el-checkbox>
        <el-button type="primary" class="w-full" @click="addHost">加密保存主机</el-button>
      </div>

      <div class="lg:col-span-8 ios-card p-4">
        <el-table :data="hosts" class="w-full">
          <el-table-column prop="name" label="名称" min-width="110" />
          <el-table-column prop="ip" label="IP" min-width="125" />
          <el-table-column prop="username" label="用户名" width="90" />
          <el-table-column prop="env" label="环境" width="80" />
          <el-table-column label="状态" width="90">
            <template #default="{ row }">
              <el-tag :type="row.host_key_fingerprint ? 'success' : 'info'" size="small">
                {{ row.host_key_fingerprint ? '已连通' : '待探测' }}
              </el-tag>
            </template>
          </el-table-column>
          <el-table-column label="操作" width="175">
            <template #default="{ row }">
              <div class="flex items-center gap-1.5">
                <el-button size="small" type="success" plain @click="probeHost(row.id)">连通探测</el-button>
                <el-popconfirm title="确认删除该主机及其加密凭证？" confirm-button-text="删除" cancel-button-text="取消" @confirm="removeHost(row.id)">
                  <template #reference>
                    <el-button size="small" type="danger" plain>删除</el-button>
                  </template>
                </el-popconfirm>
              </div>
            </template>
          </el-table-column>
        </el-table>
      </div>
    </div>

    <!-- Private Registries -->
    <div v-else-if="activeTab === 'registries'" class="grid grid-cols-1 lg:grid-cols-12 gap-5 items-start">
      <div class="lg:col-span-4 ios-card p-5 space-y-3">
        <div class="text-[15px] font-semibold text-[#1c1c1e]">纳管私有镜像仓库</div>
        <el-input v-model="registryForm.name" placeholder="仓库名称 (e.g. Harbor Prod)" />
        <el-input v-model="registryForm.url" placeholder="仓库域名 (e.g. harbor.corp.local)" />
        <el-input v-model="registryForm.username" placeholder="拉取账号" />
        <el-input v-model="registryForm.password" type="password" show-password placeholder="拉取密码 / Token" />
        <el-button type="primary" class="w-full" @click="addRegistry">加密保存镜像仓库</el-button>
      </div>
      <div class="lg:col-span-8 ios-card p-4">
        <el-table :data="registries" class="w-full">
          <el-table-column prop="name" label="名称" />
          <el-table-column prop="url" label="仓库地址" />
          <el-table-column prop="username" label="账号" width="140" />
          <el-table-column prop="secret_masked" label="凭证" width="90" />
          <el-table-column label="操作" width="95">
            <template #default="{ row }">
              <el-popconfirm title="确认删除该镜像仓库？" confirm-button-text="删除" cancel-button-text="取消" @confirm="removeRegistry(row.id)">
                <template #reference>
                  <el-button size="small" type="danger" plain>删除</el-button>
                </template>
              </el-popconfirm>
            </template>
          </el-table-column>
        </el-table>
      </div>
    </div>

    <!-- Kubernetes Clusters -->
    <div v-else-if="activeTab === 'k8s'" class="grid grid-cols-1 lg:grid-cols-12 gap-5 items-start">
      <div class="lg:col-span-5 ios-card p-5 space-y-3">
        <div class="text-[15px] font-semibold text-[#1c1c1e]">纳管 K8s 集群（读写双凭证分离）</div>
        <el-input v-model="clusterForm.name" placeholder="集群名称" />
        <el-input v-model="clusterForm.allowed_namespaces" placeholder="允许纳管的 Namespace（逗号分隔）" />
        <el-input v-model="clusterForm.diagnostic_kubeconfig" type="textarea" :rows="3" placeholder="只读 Diagnostic Kubeconfig (必填)" />
        <el-input v-model="clusterForm.executor_kubeconfig" type="textarea" :rows="3" placeholder="执行 Executor Kubeconfig (可选)" />
        <el-button type="primary" class="w-full" @click="addCluster">加密保存集群</el-button>
      </div>
      <div class="lg:col-span-7 ios-card p-4">
        <el-table :data="clusters" class="w-full">
          <el-table-column prop="name" label="集群名称" />
          <el-table-column prop="env" label="环境" width="90" />
          <el-table-column label="允许命名空间">
            <template #default="{ row }">{{ row.allowed_namespaces.join(', ') }}</template>
          </el-table-column>
          <el-table-column prop="secret_masked" label="凭证" width="90" />
          <el-table-column label="操作" width="95">
            <template #default="{ row }">
              <el-popconfirm title="确认删除该 K8s 集群及凭证？" confirm-button-text="删除" cancel-button-text="取消" @confirm="removeCluster(row.id)">
                <template #reference>
                  <el-button size="small" type="danger" plain>删除</el-button>
                </template>
              </el-popconfirm>
            </template>
          </el-table-column>
        </el-table>
      </div>
    </div>

    <!-- Prometheus Datasources -->
    <div v-else-if="activeTab === 'prom'" class="grid grid-cols-1 lg:grid-cols-12 gap-5 items-start">
      <div class="lg:col-span-4 ios-card p-5 space-y-3">
        <div class="text-[15px] font-semibold text-[#1c1c1e]">接入 Prometheus 数据源</div>
        <el-input v-model="datasourceForm.name" placeholder="数据源名称" />
        <el-input v-model="datasourceForm.url" placeholder="http://127.0.0.1:9090" />
        <el-select v-model="datasourceForm.host_id" clearable placeholder="绑定主机范围（可选）" class="w-full">
          <el-option v-for="h in hosts" :key="h.id" :label="`${h.name} (${h.ip})`" :value="h.id" />
        </el-select>
        <el-select v-model="datasourceForm.cluster_id" clearable placeholder="绑定 K8s 集群范围（可选）" class="w-full">
          <el-option v-for="c in clusters" :key="c.id" :label="c.name" :value="c.id" />
        </el-select>
        <el-input v-model="datasourceForm.bearer_token" type="password" placeholder="Bearer Token（可选）" />
        <el-button type="primary" class="w-full" @click="addDatasource">保存数据源</el-button>
      </div>
      <div class="lg:col-span-8 ios-card p-4">
        <el-table :data="datasources" class="w-full">
          <el-table-column prop="name" label="名称" />
          <el-table-column prop="url" label="Endpoint" />
          <el-table-column prop="secret_masked" label="凭证" width="90" />
          <el-table-column label="操作" width="95">
            <template #default="{ row }">
              <el-popconfirm title="确认删除该数据源？" confirm-button-text="删除" cancel-button-text="取消" @confirm="removeDatasource(row.id)">
                <template #reference>
                  <el-button size="small" type="danger" plain>删除</el-button>
                </template>
              </el-popconfirm>
            </template>
          </el-table-column>
        </el-table>
      </div>
    </div>

    <!-- Alert Notification Webhooks -->
    <div v-else class="grid grid-cols-1 lg:grid-cols-12 gap-5 items-start">
      <div class="lg:col-span-4 ios-card p-5 space-y-3">
        <div class="text-[15px] font-semibold text-[#1c1c1e]">配置告警通知通道</div>
        <p class="text-[12px] text-[#6e6e73]">容器或接口巡检失败时，自动推送告警卡片到飞书 / 企业微信 / 钉钉群</p>
        <el-input v-model="webhookForm.name" placeholder="通知名称 (e.g. 运维值班群)" />
        <el-select v-model="webhookForm.provider" class="w-full">
          <el-option label="飞书机器人 (Feishu)" value="feishu" />
          <el-option label="企业微信机器人 (WeCom)" value="wecom" />
          <el-option label="钉钉机器人 (DingTalk)" value="dingtalk" />
          <el-option label="通用 JSON Webhook" value="generic" />
        </el-select>
        <el-input v-model="webhookForm.url" placeholder="https://open.feishu.cn/open-apis/bot/v2/hook/..." />
        <el-button type="primary" class="w-full" @click="addAlertWebhook">保存告警通知通道</el-button>
      </div>
      <div class="lg:col-span-8 ios-card p-4">
        <el-table :data="alertWebhooks" class="w-full">
          <el-table-column prop="name" label="名称" />
          <el-table-column prop="provider" label="渠道" width="110" />
          <el-table-column prop="url" label="Webhook 地址" show-overflow-tooltip />
          <el-table-column label="操作" width="165">
            <template #default="{ row }">
              <div class="flex items-center gap-1.5">
                <el-button size="small" type="primary" plain @click="testAlertWebhook(row.id)">发测试</el-button>
                <el-popconfirm title="确认删除该通知通道？" confirm-button-text="删除" cancel-button-text="取消" @confirm="removeAlertWebhook(row.id)">
                  <template #reference>
                    <el-button size="small" type="danger" plain>删除</el-button>
                  </template>
                </el-popconfirm>
              </div>
            </template>
          </el-table-column>
        </el-table>
      </div>
    </div>
  </div>
</template>
