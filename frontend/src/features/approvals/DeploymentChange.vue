<script setup lang="ts">
import { computed, ref, watch } from 'vue';
import { ElMessage } from 'element-plus';
import type { K8sClusterRead } from '../assets/types';
import { api } from '../../app/api';
import type { DeploymentChangePreview, DeploymentOperation, DeploymentHistoryEntry } from './api';

const props = defineProps<{
  cluster: K8sClusterRead;
  namespace: string;
  deployment: string;
  desired: number | null;
}>();

const emit = defineEmits<{ submitted: [ticketId: string]; blocked: [reason: string] }>();
const operation = ref<DeploymentOperation>('scale');
const replicas = ref<number | null>(props.desired ?? 1);
const revision = ref<DeploymentHistoryEntry | null>(null);
const history = ref<DeploymentHistoryEntry[]>([]);
const preview = ref<DeploymentChangePreview | null>(null);
const loading = ref(false);
const issue = ref('');
const submitted = ref(false);

const blockedReason = computed(() => {
  if (!props.cluster.executor_configured) return '该集群仅配置诊断身份，不能提交 Deployment 变更。';
  if (props.cluster.name.trim().toLowerCase() === 'local-k3s') return 'local-k3s 仅支持诊断，不能执行变更。';
  if (!props.cluster.allowed_namespaces.includes(props.namespace)) return '该命名空间不在集群允许范围内。';
  if (!props.deployment || !/^[a-z0-9](?:[-a-z0-9]*[a-z0-9])?(?:\.[a-z0-9](?:[-a-z0-9]*[a-z0-9])?)*$/.test(props.deployment)) return 'Deployment 名称不符合 Kubernetes 资源名规则。';
  return '';
});
const canPreview = computed(() => !blockedReason.value && !loading.value && !submitted.value &&
  (operation.value !== 'scale' || (replicas.value !== null && Number.isInteger(replicas.value) && replicas.value >= 1 && replicas.value <= 100)) &&
  (operation.value !== 'rollback' || !!revision.value));
const selectedLabel = computed(() => operation.value === 'scale' ? `调整副本至 ${replicas.value ?? '—'}` : operation.value === 'restart' ? '滚动重启' : `回滚至版本 ${revision.value?.revision ?? '—'}`);

async function loadHistory() {
  if (blockedReason.value || operation.value !== 'rollback') return;
  loading.value = true; issue.value = '';
  try { history.value = await api.listDeploymentHistory(props.cluster.id, props.namespace, props.deployment); }
  catch (error) { issue.value = error instanceof Error ? error.message : '无法读取可回滚的历史 ReplicaSet'; }
  finally { loading.value = false; }
}
watch(operation, () => { preview.value = null; issue.value = ''; revision.value = null; void loadHistory(); });
watch([replicas, revision], () => { preview.value = null; issue.value = ''; });
watch(() => [props.cluster.id, props.namespace, props.deployment], () => {
  preview.value = null;
  revision.value = null;
  history.value = [];
  issue.value = '';
  submitted.value = false;
  replicas.value = props.desired ?? 1;
  if (operation.value === 'rollback') void loadHistory();
});

async function prepare() {
  if (!canPreview.value) { if (blockedReason.value) emit('blocked', blockedReason.value); return; }
  loading.value = true; issue.value = ''; preview.value = null;
  try {
    preview.value = await api.previewDeploymentChange(props.cluster.id, {
      namespace: props.namespace, deployment_name: props.deployment, operation: operation.value,
      ...(operation.value === 'scale' && replicas.value !== null ? { replicas: replicas.value } : {}),
      ...(operation.value === 'rollback' && revision.value ? { replicaset_name: revision.value.replicaset_name } : {}),
    });
  } catch (error) { issue.value = error instanceof Error ? error.message : '预览失败，请刷新集群状态'; }
  finally { loading.value = false; }
}
async function submit() {
  if (!preview.value || loading.value || submitted.value) return;
  loading.value = true; issue.value = '';
  try {
    const ticket = await api.submitDeploymentChange(props.cluster.id, {
      namespace: props.namespace, deployment_name: props.deployment, operation: operation.value,
      ...(operation.value === 'scale' && replicas.value !== null ? { replicas: replicas.value } : {}),
      ...(operation.value === 'rollback' && revision.value ? { replicaset_name: revision.value.replicaset_name } : {}),
      fingerprint: preview.value.fingerprint,
    });
    submitted.value = true; emit('submitted', ticket.ticket_id); ElMessage.success('已提交审批，请在审批与审计中处理');
  } catch (error) { issue.value = error instanceof Error ? error.message : '提交审批失败，请重新预览'; }
  finally { loading.value = false; }
}
</script>

<template>
  <section class="change-panel" aria-labelledby="deployment-change-title">
    <div class="panel-head"><div><h3 id="deployment-change-title">Deployment 变更</h3><p class="muted">{{ cluster.name }} · {{ namespace }} · {{ deployment }}</p></div><span class="approval-mark">需审批</span></div>
    <el-alert v-if="blockedReason" type="warning" :closable="false" :title="blockedReason" />
    <template v-else>
      <div class="controls">
        <label>动作 <select v-model="operation" aria-label="变更动作"><option value="scale">扩缩容</option><option value="restart">滚动重启</option><option value="rollback">回滚历史版本</option></select></label>
        <label v-if="operation === 'scale'">目标副本 <input v-model.number="replicas" type="number" min="1" max="100" step="1" aria-label="目标副本" /></label>
        <label v-if="operation === 'rollback'">历史 ReplicaSet <select v-model="revision" aria-label="历史 ReplicaSet" :disabled="loading"><option :value="null">选择已归属版本</option><option v-for="entry in history" :key="entry.replicaset_name" :value="entry">v{{ entry.revision }} · {{ entry.replicaset_name }}</option></select></label>
      </div>
      <p v-if="operation === 'rollback' && !history.length && !loading" class="muted">没有可安全回滚的历史版本。</p>
      <el-alert v-if="issue" type="error" :closable="false" :title="issue" />
      <div v-if="preview" class="preview" aria-live="polite"><strong>变更预览</strong><p>{{ preview.display_command }}</p><p>{{ preview.impact }}</p><p class="muted">{{ preview.rollback_hint }}</p><small>目标 UID {{ preview.resource_uid }} · 版本 {{ preview.resource_version }} · 当前副本 {{ preview.current_replicas }}</small></div>
      <div class="actions"><el-button :loading="loading" :disabled="!canPreview" @click="prepare">预览 {{ selectedLabel }}</el-button><el-button v-if="preview" type="primary" :loading="loading" :disabled="submitted" @click="submit">提交审批</el-button></div>
      <p v-if="submitted" role="status" class="muted">已提交审批单，请前往「审批与审计」处理。</p>
      <p class="muted footnote">执行前会重新检查 UID、resourceVersion、当前副本和命名空间；执行后只读复检，未确认时不会自动重试。</p>
    </template>
  </section>
</template>

<style scoped>
.change-panel { display:grid; gap:14px; padding:18px; border:1px solid var(--line); border-radius:var(--panel-radius); background:var(--surface) }
.panel-head { display:flex; align-items:flex-start; justify-content:space-between; gap:12px }
.panel-head h3 { margin:0 0 4px; font-size:1.05rem }
.panel-head p { margin:0; font-size:.8rem }
.approval-mark { padding:4px 8px; border-radius:8px; color:var(--warning); background:var(--warning-soft); font-size:.75rem; font-weight:650; white-space:nowrap }
.controls { display:flex; flex-wrap:wrap; gap:12px }
.controls label { display:grid; gap:6px; min-width:170px; color:var(--muted); font-size:.8rem }
.controls input, .controls select { min-height:36px; border:1px solid var(--line); border-radius:var(--control-radius); padding:6px 10px; color:var(--ink); background:var(--canvas) }
.preview { padding:12px; border-radius:var(--control-radius); background:var(--canvas); font-size:.87rem }
.preview p { margin:5px 0 }
.preview small { color:var(--muted); overflow-wrap:anywhere }
.actions { display:flex; gap:8px; flex-wrap:wrap }
.footnote { margin:0; font-size:.78rem }
</style>
