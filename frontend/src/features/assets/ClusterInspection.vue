<script setup lang="ts">
import { onBeforeUnmount, onMounted, ref, shallowRef } from 'vue';
import { localTime } from '../incidents/labels';
import { ApiError } from '../../shared/api/http';
import { clusterInspection, type InspectionHistory, type InspectionSample } from './clusterInspection';

const props = defineProps<{ clusterId: string; name: string; namespace: string }>();
const api = clusterInspection(props.clusterId, props.namespace);
const history = shallowRef<InspectionHistory>();
const action = ref<'history' | 'sample' | 'switch'>();
const error = ref('');
const confirming = ref(false);
const controller = new AbortController();
const statuses: Record<string, string> = {
  forbidden: '未授权', timeout: '超时', unauthenticated: '认证失败', tls_failed: '证书校验失败',
  failed: '读取失败', truncated: '已截断', unconfirmed: '未确认',
};
function gaps(row: InspectionSample) {
  if (row.error) return row.error;
  const sections = [['Pod', row.pods_status], ['Deployment', row.deployments_status],
    ['节点', row.nodes_status], ['事件', row.events_status]];
  return sections.filter(([, status]) => status !== 'ok').map(([label, status]) => `${label}${statuses[status] ?? '未确认'}`).join('、');
}
async function perform(kind: 'history' | 'sample' | 'switch') {
  if (action.value) return;
  const current = history.value;
  if (!current && kind !== 'history') return;
  action.value = kind;
  confirming.value = false;
  error.value = '';
  try {
    const signal = controller.signal;
    let next: InspectionHistory;
    if (kind === 'sample' && current) {
      const sample = await api.sample(signal);
      if (sample.cluster_id !== props.clusterId || sample.namespace !== props.namespace) throw new Error();
      next = { ...current, samples: [...current.samples, sample].slice(-50) };
    } else if (kind === 'switch' && current) {
      next = { ...await api.configure(!current.enabled, signal), samples: current.samples };
    } else {
      next = await api.history(signal);
    }
    if (next.cluster_id !== props.clusterId || next.namespace !== props.namespace) throw new Error();
    if (!signal.aborted) history.value = next;
  } catch (reason) {
    if (!controller.signal.aborted) {
      error.value = reason instanceof ApiError ? reason.message : '没有取得当前目标的巡检结果，请刷新记录。';
      if (kind !== 'sample') history.value = undefined;
    }
  } finally {
    action.value = undefined;
  }
}
onMounted(() => perform('history'));
onBeforeUnmount(() => controller.abort());
</script>

<template>
  <section class="panel inspection" aria-label="集群巡检面板">
    <header class="panel-head flex-wrap gap-2">
      <h2>集群巡检 <span class="muted text-sm">{{ name }} / {{ namespace }}</span></h2>
      <div class="buttons">
        <el-button :disabled="!!action" :loading="action === 'history'" @click="perform('history')">刷新记录</el-button>
        <template v-if="history">
          <el-button :disabled="!!action" :loading="action === 'switch'" :aria-label="history.enabled ? '停用定时巡检' : '启用定时巡检'"
            @click="confirming = true">{{ history.enabled ? '停用' : '启用' }}定时巡检</el-button>
          <el-button type="primary" plain aria-label="立即巡检" :disabled="!!action || history.running" :loading="action === 'sample'"
            @click="perform('sample')">立即巡检</el-button>
        </template>
      </div>
    </header>
    <p v-if="error" class="notice" role="alert">{{ error }}</p>
    <template v-if="history">
      <div class="description">
        <strong>{{ history.enabled ? `每 ${history.interval_seconds} 秒巡检` : '定时巡检未启用' }}</strong>
        <span v-if="history.running">正在采集，请稍后刷新记录。</span>
        <span v-else-if="history.enabled && history.next_due">下次 {{ localTime(history.next_due) }}</span>
        <span class="muted">连续两次定时异常触发告警，连续两次正常恢复。手动巡检不计入告警。</span>
      </div>
      <div v-if="confirming" class="notice" role="group" aria-label="确认定时巡检设置">
        <span>{{ history.enabled ? '停止后不再采样，不会将未恢复的告警标记为正常。' : `将每 ${history.interval_seconds} 秒用诊断身份读取该目标，异常可能触发已配置的告警通知。` }}</span>
        <div class="buttons">
          <el-button @click="confirming = false">取消</el-button>
          <el-button type="primary" :aria-label="history.enabled ? '确认停用' : '确认启用'" @click="perform('switch')">确认{{ history.enabled ? '停用' : '启用' }}</el-button>
        </div>
      </div>
      <div v-if="history.samples.length" class="record-scroll" tabindex="0">
        <table aria-label="巡检记录">
          <thead><tr><th>时间 / 方式</th><th>异常 Pod</th><th>重启增长</th><th>副本不足</th><th>节点未就绪</th><th>采集结果</th></tr></thead>
          <tbody><tr v-for="row in [...history.samples].reverse()" :key="row.sampled_at">
            <td>{{ localTime(row.sampled_at) }} · {{ row.manual ? '手动' : '定时' }}</td>
            <td v-for="key in (['pod_anomaly', 'pod_restart_growth', 'deployment_replicas', 'node_not_ready'] as const)" :key="key"
              :class="{ warning: row.snapshot[key] }">{{ row.snapshot[key] ?? '—' }}</td>
            <td :class="{ warning: row.status !== 'ok' }">{{ gaps(row) || (row.status === 'ok' ? '已采集' : '未完整采集') }}</td>
          </tr></tbody>
        </table>
      </div>
      <p v-else class="empty-state">近 24 小时暂无记录。点击「立即巡检」进行一次只读检查。</p>
      <p class="muted text-xs foot">最近 24 小时最多 50 次。数值为异常资源数；— 表示缺测、截断或暂无比较基线。</p>
    </template>
  </section>
</template>

<style scoped>
.inspection { margin-bottom: 16px; overflow: hidden; }
.buttons, .description, .notice { display: flex; flex-wrap: wrap; gap: 8px 12px; align-items: center; }
.buttons .el-button { margin: 0; }
.description, .notice, .foot { padding: 12px 18px; }
.description, .notice, table { font-size: .8125rem; }
.notice { background: var(--warning-soft); justify-content: space-between; }
.notice, .warning { color: var(--warning); }
.record-scroll { overflow: auto; max-height: 340px; }
table { width: 100%; text-align: left; }
th, td { padding: 10px 14px; white-space: nowrap; border-bottom: 1px solid var(--line); }
th { background: var(--soft); position: sticky; top: 0; color: var(--muted); font-weight: 500; }
</style>
