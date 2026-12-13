<script setup lang="ts">
import { computed, onBeforeUnmount, reactive, ref, watch } from 'vue';
import { ElMessage } from 'element-plus';
import { api } from '../../app/api';
import type { HostRead, K8sClusterRead, RegistryRead } from '../assets/types';
import type { EnvironmentType } from '../../shared/types';
import type { ApplicationRead, DeployTargetType } from './types';

const props = defineProps<{ hosts: HostRead[]; clusters: K8sClusterRead[]; registries: RegistryRead[] }>();
const emit = defineEmits<{ created: [app: ApplicationRead]; close: [] }>();
const form = reactive({
  name: '', slug: '', env: 'dev' as EnvironmentType, target_type: 'docker_compose' as DeployTargetType,
  host_id: '', cluster_id: '', namespace: '', registry_id: '', healthcheck_url: '',
});
const compose = computed(() => form.target_type === 'docker_compose');
const invalidProbe = computed(() => !compose.value && form.healthcheck_url.startsWith('docker://'));
const cluster = computed(() => props.clusters.find((item) => item.id === form.cluster_id));
const target = computed(() => compose.value ? props.hosts.find((item) => item.id === form.host_id) : cluster.value);
const validSlug = computed(() => /^[a-z0-9](?:[-a-z0-9]{0,61}[a-z0-9])?$/.test(form.slug));
const saving = ref(false);
const error = ref('');
let disposed = false;
onBeforeUnmount(() => { disposed = true; });
watch(target, (asset) => { if (asset) form.env = asset.env; });
watch(cluster, (asset) => { form.namespace = asset?.allowed_namespaces[0] ?? ''; });

async function submit() {
  if (saving.value) return;
  saving.value = true;
  error.value = '';
  try {
    const app = await api.createApp({
      ...form,
      host_id: compose.value ? form.host_id : null,
      cluster_id: compose.value ? null : form.cluster_id,
      namespace: compose.value ? 'default' : form.namespace,
      registry_id: form.registry_id || null,
      healthcheck_url: form.healthcheck_url || null,
    });
    if (disposed) return;
    ElMessage.success(`已创建应用 ${app.name}`);
    emit('created', app);
  } catch (reason) {
    error.value = reason instanceof Error ? reason.message : '创建应用失败';
  } finally {
    saving.value = false;
  }
}
</script>

<template>
  <el-dialog
    :model-value="true" title="新建应用" width="min(540px, 94vw)" top="6vh"
    :close-on-click-modal="false" :close-on-press-escape="!saving" :show-close="!saving" @close="emit('close')"
  >
    <el-form label-position="top" :disabled="saving" @submit.prevent>
      <el-form-item label="应用名称" required><el-input v-model.trim="form.name" /></el-form-item>
      <el-form-item label="应用标识（Slug）" required>
        <el-input v-model.trim="form.slug" maxlength="63" />
        <span class="text-xs leading-5" :class="form.slug && !validSlug ? 'text-[var(--danger)]' : 'muted'">
          使用小写字母、数字和短横线，首尾为字母或数字。
        </span>
      </el-form-item>
      <el-form-item label="部署方式" required>
        <el-select v-model="form.target_type">
          <el-option label="Docker Compose（SSH）" value="docker_compose" />
          <el-option label="Kubernetes YAML" value="k8s_manifest" />
        </el-select>
      </el-form-item>
      <el-form-item v-if="compose" label="目标主机" required>
        <el-select v-model="form.host_id" filterable placeholder="选择主机">
          <el-option v-for="host in hosts" :key="host.id" :value="host.id" :label="`${host.name} · ${host.ip} · ${host.env}`" />
        </el-select>
      </el-form-item>
      <template v-else>
        <el-form-item label="目标集群" required>
          <el-select v-model="form.cluster_id" filterable placeholder="选择集群">
            <el-option v-for="item in clusters" :key="item.id" :value="item.id" :label="`${item.name} · ${item.env}`" />
          </el-select>
        </el-form-item>
        <el-form-item label="命名空间" required>
          <el-select v-model="form.namespace" :disabled="!cluster" placeholder="选择集群允许的命名空间">
            <el-option v-for="ns in cluster?.allowed_namespaces" :key="ns" :value="ns" :label="ns" />
          </el-select>
        </el-form-item>
      </template>
      <p v-if="!(compose ? hosts : clusters).length" class="mb-3 muted">
        暂无可用目标，请先到 <router-link to="/assets" class="underline">资产管理</router-link> 接入{{ compose ? '主机' : '集群' }}。
      </p>
      <el-form-item label="应用环境" required>
        <el-select v-model="form.env">
          <el-option label="开发 · DEV" value="dev" />
          <el-option label="预发 · STAGING" value="staging" />
          <el-option label="生产 · PROD" value="prod" />
        </el-select>
        <span v-if="target && form.env !== target.env" class="text-[var(--danger)]">与目标环境 {{ target.env }} 不一致，请核对。</span>
      </el-form-item>
      <el-form-item label="私有镜像仓库（可选）">
        <el-select v-model="form.registry_id" clearable filterable placeholder="选择镜像仓库">
          <el-option v-for="repo in registries" :key="repo.id" :value="repo.id" :label="`${repo.name} · ${repo.url}`" />
        </el-select>
      </el-form-item>
      <el-form-item label="健康检查探针 URL（可选）">
        <el-input v-model.trim="form.healthcheck_url" placeholder="http://service:8080/healthz" />
        <span v-if="invalidProbe" class="text-[var(--danger)]" role="alert">集群应用不能使用 docker:// 容器检查，请填写服务地址。</span>
        <span v-else class="muted text-xs leading-5">支持 HTTP、HTTPS、TCP{{ compose ? ' 和 docker://容器名' : '' }}。</span>
      </el-form-item>
      <el-alert v-if="error" type="error" :title="error" :closable="false" />
    </el-form>
    <template #footer>
      <el-button :disabled="saving" @click="emit('close')">取消</el-button>
      <el-button
        type="primary" :loading="saving" :disabled="!form.name || !validSlug || !target || invalidProbe || (!compose && !form.namespace)"
        @click="submit"
      >创建应用</el-button>
    </template>
  </el-dialog>
</template>
