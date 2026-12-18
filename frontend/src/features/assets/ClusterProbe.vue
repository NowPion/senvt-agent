<script setup lang="ts">
import { computed, onBeforeUnmount, ref, shallowRef, watch } from 'vue';
import { api } from '../../app/api';
import { ApiError } from '../../shared/api/http';
import type { ClusterAccessCheck, ClusterProbeReport, K8sClusterRead } from './types';

const props = defineProps<{ cluster: K8sClusterRead }>();
const emit = defineEmits<{ close: [] }>();
const namespace = ref(props.cluster.allowed_namespaces[0]);
const pending = shallowRef<AbortController>();
const report = shallowRef<ClusterProbeReport>();
const failure = ref('');
const operations: Record<string, string> = {
  'list pods': '列出 Pod', 'get pods/log': '查看 Pod 日志', 'list events': '查看事件', 'list deployments': '列出 Deployment',
  'delete pods': '删除 Pod', 'create pods/exec': '进入容器执行命令', 'patch deployments': '修改 Deployment',
  'patch deployments/scale': '调整副本数',
};

function reading(check: ClusterAccessCheck) {
  return check.verb === 'list' || check.verb === 'get';
}
function status(check: ClusterAccessCheck) {
  if (check.allowed == null) return { text: '未确认', type: 'info' } as const;
  if (reading(check)) return check.allowed ? { text: '允许读取', type: 'success' } as const : { text: '缺少权限', type: 'warning' } as const;
  return check.allowed ? { text: '允许变更', type: 'danger' } as const : { text: '已禁止', type: 'info' } as const;
}
const summary = computed(() => {
  const checks = report.value?.checks ?? [];
  if (checks.some(c => !reading(c) && c.allowed)) return '诊断权限过宽，请收紧 RBAC 授权';
  if (checks.some(c => reading(c) && c.allowed === false)) return '缺少部分诊断权限';
  if (checks.some(c => c.allowed == null)) return '部分权限未确认';
  return '所查权限符合预期';
});
function reset() {
  pending.value?.abort();
  pending.value = undefined;
  report.value = undefined;
  failure.value = '';
}
watch(namespace, reset);
onBeforeUnmount(reset);

async function check() {
  if (pending.value || !namespace.value) return;
  reset();
  const controller = new AbortController();
  pending.value = controller;
  try {
    const result = await api.probeK8sCluster(props.cluster.id, namespace.value, controller.signal);
    if (controller.signal.aborted) return;
    if (result.namespace !== namespace.value || !result.checks.length) throw new Error();
    report.value = result;
  } catch (error) {
    if (!controller.signal.aborted) failure.value = error instanceof ApiError ? error.message : '未取得检查结果，请核对控制台连接后重试';
  } finally {
    if (pending.value === controller) pending.value = undefined;
  }
}
</script>

<template>
  <el-dialog :model-value="true" title="检查连接与权限" width="min(530px, 94vw)" top="7vh" @close="emit('close')">
    <div class="space-y-3">
      <p class="break-all font-semibold">{{ cluster.name }} · {{ cluster.env.toUpperCase() }}</p>
      <el-select v-model="namespace" aria-label="检查命名空间" :disabled="!!pending" class="w-full">
        <el-option v-for="ns in cluster.allowed_namespaces" :key="ns" :value="ns" :label="`命名空间：${ns}`" />
      </el-select>
      <p class="muted text-xs leading-relaxed">仅用诊断凭据向 Kubernetes API 自查权限，不读取业务内容，不修改集群。结果只适用于所选命名空间，不代表完整的只读认证。</p>
      <p v-if="pending" role="status">正在检查诊断身份的权限…</p>
      <el-alert v-else-if="failure" type="error" :title="failure" :closable="false" show-icon />
      <div v-else-if="report" aria-live="polite">
        <p class="font-semibold mb-2">已连通 · {{ summary }}</p>
        <ul class="checks">
          <li v-for="item in report.checks" :key="`${item.verb} ${item.resource}`" class="flex items-center justify-between gap-3 py-2">
            <span>{{ operations[`${item.verb} ${item.resource}`] }}</span>
            <el-tag :type="status(item).type" size="small">{{ status(item).text }}</el-tag>
          </li>
        </ul>
      </div>
    </div>
    <template #footer>
      <el-button @click="emit('close')">关闭</el-button>
      <el-button type="primary" :loading="!!pending" :disabled="!namespace || !!pending" @click="check">
        {{ pending ? '检查中' : failure || report ? '重新检查' : '开始检查' }}
      </el-button>
    </template>
  </el-dialog>
</template>

<style scoped>
.checks { max-height: 41vh; overflow-y: auto; }
.checks li + li { border-top: 1px solid var(--line); }
</style>
