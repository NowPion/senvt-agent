<script setup lang="ts">
import { computed } from 'vue';
import type { IncidentDetailRead } from './types';
import { localTime, stateNames, ticketNames, toolLabel } from './labels';
import IncidentApproval from './IncidentApproval.vue';
import IncidentDuty from './IncidentDuty.vue';
import RecoveryActions from './RecoveryActions.vue';
import RecentReleases from './RecentReleases.vue';
import EvidenceTimeline from './EvidenceTimeline.vue';
import { useIncidentStore } from './store';
import { sourceNames } from '../alerts/api';

const props = defineProps<{ incident: IncidentDetailRead; appName?: string; hostName?: string; clusterName?: string }>();
const store = useIncidentStore();
const opening = computed(() => props.incident.snapshot);
const logs = computed(() => {
  const incident = props.incident;
  const at = Date.parse(incident.created_at);
  const params = new URLSearchParams({ hostId: incident.host_id ?? '', kind: 'journal',
    from: new Date(at - 600000).toISOString(), to: new Date(at + 600000).toISOString() });
  if (opening.value?.container && incident.app_id) {
    params.set('kind', 'docker');
    params.set('container', opening.value.container);
    params.set('appId', incident.app_id);
  }
  return `/logs?${params}`;
});
const percent = (n: number | null) => n === null ? '缺测' : `${n}%`;
const outcomes = computed(() => props.incident.traces.filter((trace) =>
  ['execute_approved_action', 'verify_recovery', 'manual_resolution'].includes(trace.tool_name)));
const history = computed(() => props.incident.tickets.filter((ticket) => ticket.id !== props.incident.pending_ticket?.id));
</script>

<template>
  <div class="space-y-4 [overflow-wrap:anywhere]">
    <article class="panel">
      <header class="panel-head flex-wrap gap-2">
        <h2>{{ incident.title }}</h2>
        <strong role="status" class="state" :class="incident.state">
          {{ stateNames[incident.state] }}
        </strong>
      </header>
      <div class="space-y-3 p-4">
        <div class="muted flex flex-wrap gap-x-4 gap-y-1 text-sm">
          <strong>{{ incident.env.toUpperCase() }}</strong>
          <span v-if="incident.owner">负责人 {{ incident.owner }}</span>
          <span v-else-if="incident.state !== 'Resolved'" class="text-[var(--warning)]">待认领</span>
          <span>{{ incident.source.startsWith('manual') ? '手动排障' : sourceNames[incident.source] ?? incident.source }} · {{ incident.alert_count }} 条告警</span>
          <time>开始于 {{ localTime(incident.created_at) }}</time>
          <a v-if="incident.host_id" :href="`/hosts?hostId=${encodeURIComponent(incident.host_id)}`">主机 {{ hostName || incident.host_id }}</a>
          <span v-if="incident.cluster_id">集群 {{ clusterName || incident.cluster_id }}</span>
          <a :href="`/automation?incidentId=${encodeURIComponent(incident.id)}`">AI 故障复盘</a>
          <span v-if="store.loadingDetail">正在同步详情…</span>
        </div>
        <p v-if="incident.user_query && incident.user_query !== incident.title">排障描述：{{ incident.user_query }}</p>
        <div v-if="incident.rca" class="space-y-2 border-l-[3px] border-[var(--accent)] pl-3">
          <div class="flex flex-wrap items-baseline gap-x-4 gap-y-1">
            <h3 class="font-semibold">根因分析</h3>
            <span class="muted text-sm">置信度 {{ Math.round(incident.rca.confidence * 100) }}%</span>
            <strong v-if="incident.rca.caused_by_recent_deploy" class="text-sm text-[var(--warning)]">疑似与近期发布有关</strong>
          </div>
          <p class="font-medium">{{ incident.rca.summary }}</p>
          <p v-if="incident.rca.root_cause !== incident.rca.summary">{{ incident.rca.root_cause }}</p>
          <ul v-if="incident.rca.key_evidence.length" class="muted list-disc space-y-1 pl-5 text-sm">
            <li v-for="(item, index) in incident.rca.key_evidence" :key="index">{{ item }}</li>
          </ul>
        </div>
        <p v-else class="muted">{{ ['Escalated', 'Resolved'].includes(incident.state) ? '未记录根因结论。' : '等待诊断结论，可在下方查看采集进度。' }}</p>
        <section class="space-y-2 rounded-lg bg-[var(--canvas)] p-3">
          <h3 class="font-semibold">处置与恢复</h3>
          <p v-if="incident.state === 'Escalated'" class="text-[var(--danger)]">需人工处理，尚未确认恢复。请核查诊断和执行记录。</p>
          <p v-else-if="incident.state === 'Executing'">审批已通过，等待执行结果。</p>
          <p v-else-if="incident.state === 'Verifying'">正在复检，尚未确认恢复。</p>
          <p v-else-if="incident.state === 'AwaitingApproval' && !incident.pending_ticket">正在同步审批结果，请勿重复提交。</p>
          <p v-else-if="!outcomes.length" class="muted">暂无执行或恢复复检记录。</p>
          <div v-for="trace in outcomes" :key="trace.id" class="space-y-1 text-sm">
            <strong>{{ toolLabel(trace.tool_name) }}</strong> <time class="muted">{{ localTime(trace.created_at) }}</time>
            <p class="whitespace-pre-wrap">{{ trace.summary }}</p>
            <details v-if="trace.output_preview && trace.output_preview !== trace.summary">
              <summary class="cursor-pointer">查看记录原文</summary>
              <pre class="code-panel">{{ trace.output_preview }}</pre>
            </details>
          </div>
          <RecoveryActions v-if="incident.state === 'Escalated'" :incident="incident" />
          <p v-if="incident.resolved_at" class="muted text-sm">结束于 {{ localTime(incident.resolved_at) }}</p>
        </section>
      </div>
    </article>
    <IncidentApproval v-if="incident.pending_ticket && incident.state === 'AwaitingApproval'" :key="incident.pending_ticket.id" :ticket="incident.pending_ticket" />
    <IncidentDuty :key="incident.id" :incident="incident" />
    <section v-if="history.length" class="panel">
      <div class="panel-head"><h2>审批记录</h2><a href="/approvals">查看审批与审计</a></div>
      <div v-for="ticket in history" :key="ticket.id" class="space-y-1 border-b border-[var(--line)] p-4 text-sm last:border-b-0">
        <div class="flex flex-wrap items-center gap-x-3 gap-y-1">
          <strong>{{ ticketNames[ticket.status] }}</strong><span>{{ toolLabel(ticket.action_type) }}</span>
          <span v-if="ticket.approver">审批人 {{ ticket.approver }}</span><time class="muted">发起于 {{ localTime(ticket.created_at) }}</time>
        </div>
        <p class="mono">{{ ticket.display_command }}</p>
        <p v-if="ticket.rejection_guidance">处理意见：{{ ticket.rejection_guidance }}</p>
      </div>
    </section>
    <section class="panel">
      <header class="panel-head flex-wrap gap-2"><h2>故障现场</h2>
        <a v-if="incident.host_id" :href="logs">查看前后 10 分钟日志</a>
      </header>
      <div v-if="opening" class="p-4 text-sm space-y-2">
        <p class="muted">{{ localTime(opening.at) }} 留存 · 未主动采集容器和日志</p>
        <p v-if="opening.version !== null">应用版本 <strong>{{ opening.version ? `v${opening.version}` : '未发布' }}</strong> {{ opening.container ?? '' }}</p>
        <details v-if="opening.releases.length">
          <summary class="cursor-pointer text-[var(--accent)]">发生前两小时的发布快照 · {{ opening.releases.length }}</summary>
          <p v-for="item in opening.releases" :key="item.version" class="mt-2">{{ localTime(item.created_at) }} · v{{ item.version }} · {{ item.status === 'failed' ? '下发失败' : item.healthy === true ? '已验证健康' : item.healthy === false ? '复检异常' : '未验证' }} {{ item.note }}</p>
        </details>
        <p v-if="opening.probe">探针 {{ localTime(opening.probe.at) }} · {{ opening.probe.healthy === null ? '未验证' : opening.probe.healthy ? '通过' : '异常' }} · {{ opening.probe.detail }}</p>
        <p v-else-if="incident.app_id" class="muted">当前版本当时没有探针记录。</p>
        <p v-if="opening.host">主机 {{ localTime(opening.host.at) }} · {{ opening.host.error || `CPU ${percent(opening.host.cpu_pct)} · 内存 ${percent(opening.host.memory_pct)} · 根盘 ${percent(opening.host.disk_pct)} · 每核负载 ${opening.host.load_per_core ?? '缺测'}` }}</p>
        <p v-else-if="incident.host_id" class="muted">故障前 15 分钟没有主机样本。</p>
        <p v-if="!incident.host_id && !incident.app_id" class="muted">未关联主机或应用。</p>
      </div>
      <p v-else class="p-4 muted text-sm">该历史故障没有留存现场快照。</p>
    </section>
    <RecentReleases v-if="incident.app_id" :incident="incident" :name="appName" />
    <EvidenceTimeline :traces="incident.traces" />
  </div>
</template>

<style scoped>
.state { padding:5px 10px; border-radius:9px; color:var(--accent); background:var(--selection); font-size:.8125rem }
.Escalated { color:var(--danger); background:var(--danger-soft) }
.AwaitingApproval { color:var(--warning); background:var(--warning-soft) }
.Resolved { color:var(--success); background:var(--success-soft) }
a { color: var(--accent); text-decoration: underline; text-underline-offset: 3px; }
</style>
