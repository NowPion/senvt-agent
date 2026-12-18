<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, shallowRef, watch } from 'vue';
import { useRoute, useRouter } from 'vue-router';
import { api } from '../app/api';
import { sourceNames, type AlertCenter, type AlertItem } from '../features/alerts/api';
import { stateNames } from '../features/incidents/labels';
import { localTime } from '../shared/time';
import AppIcon from '../shared/AppIcon.vue';

const route = useRoute();
const router = useRouter();
const tabs = { active: '未恢复', resolved: '最近恢复', deliveries: '通知记录' };
const levels = { critical: '严重', warning: '警告', info: '提示' };
const labels = { delivered: '已送达', failed: '投递失败', cancelled: '已取消', pending: '待发送', retry: '等待重试', sending: '发送中' };
const tab = computed(() => route.query.tab === 'deliveries' || route.query.tab === 'resolved' ? route.query.tab : 'active');
const data = shallowRef<AlertCenter>();
const selectedSource = ref('');
const failed = ref(false);
const offset = ref(0);
const loading = ref(false);
const pending = ref('');
const error = ref('');
const actionError = ref('');
const feedback = ref('');
const incidentLink = (id: string) => ({ path: '/workbench', query: { mode: 'incidents', incidentId: id } });
const levelsOrder = { critical: 0, warning: 1, info: 2 };
const rows = computed(() => {
  const rows = tab.value === 'resolved' ? data.value?.resolved : data.value?.active;
  const filtered = rows?.filter(item => !selectedSource.value || item.source === selectedSource.value) ?? [];
  return tab.value === 'resolved' ? filtered : filtered.sort((a, b) => levelsOrder[a.severity] - levelsOrder[b.severity]);
});
const report = computed(() => {
  const page = data.value;
  if (!page) return '';
  const muted = page.active.filter(item => item.muted_until).length;
  return `${page.active.length} 条未恢复${muted ? `，其中 ${muted} 条已静默` : ''}。${page.failed ? `有 ${page.failed} 条通知投递失败。` : ''}`;
});
let timer: number;
let controller: AbortController | undefined;
let disposed = false;
async function load() {
  controller?.abort();
  const current = controller = new AbortController();
  const timeout = window.setTimeout(() => current.abort(), 12000);
  loading.value = true;
  try {
    const result = await api.alertCenter(offset.value, failed.value, current.signal);
    if (current !== controller) return;
    if (!result.deliveries.length && offset.value && !result.more) {
      offset.value -= 50;
      return;
    }
    data.value = result;
    error.value = '';
  } catch (reason) {
    if (controller === current) error.value = current.signal.aborted ? '读取告警超时' : reason instanceof Error ? reason.message : '告警读取失败';
  } finally {
    window.clearTimeout(timeout);
    if (controller === current) loading.value = false;
  }
}
function refreshVisible() {
  if (!document.hidden && !pending.value && !loading.value) void load();
}
function switchTab(name: keyof typeof tabs) {
  void router.replace({ query: { tab: name } });
}
watch(tab, () => { actionError.value = feedback.value = ''; });
watch([failed, offset], load);
onMounted(() => {
  void load();
  timer = window.setInterval(refreshVisible, 15000);
  document.addEventListener('visibilitychange', refreshVisible);
});
onBeforeUnmount(() => {
  disposed = true;
  controller?.abort();
  window.clearInterval(timer);
  document.removeEventListener('visibilitychange', refreshVisible);
});
async function apply(key: string, request: () => Promise<unknown>, message: string) {
  if (pending.value) return;
  pending.value = key;
  feedback.value = actionError.value = '';
  try {
    await request();
    feedback.value = message;
  } catch (reason) {
    actionError.value = reason instanceof Error ? reason.message : '操作结果待确认，请刷新核对。';
  } finally {
    if (!disposed) await load();
    pending.value = '';
  }
}
function silence(item: AlertItem, event: Event) {
  const input = event.target as HTMLSelectElement;
  const minutes = Number(input.value);
  input.value = '';
  void apply(item.id, () => api.silenceAlert(item.id, minutes), minutes ? '已静默这条故障，恢复时仍会通知。' : '已解除静默并安排提醒。');
}
</script>

<template>
  <div class="alerts">
    <header class="page-head">
      <div><h1>告警中心</h1><p v-if="data" role="status" aria-atomic="true">{{ report }}</p></div>
      <div class="controls">
        <RouterLink to="/assets?tab=webhooks">通知渠道{{ data ? ` (${data.channels})` : '' }}</RouterLink>
        <button class="refresh" :disabled="loading" @click="load"><AppIcon name="refresh" />{{ loading ? '更新中' : '刷新' }}</button>
      </div>
    </header>
    <div v-if="error" role="alert" class="notice danger">{{ error }}。{{ data ? '正在显示上次获取的数据。' : '' }}</div>
    <div v-if="actionError" class="notice danger" role="alert">{{ actionError }}</div>
    <div v-else-if="feedback" class="notice" role="status">{{ feedback }}</div>
    <p v-if="data && !data.channels" class="notice warning"><AppIcon name="warning" />未启用通知渠道，离开控制台后不会收到消息。<RouterLink to="/assets?tab=webhooks">配置通知</RouterLink></p>
    <div class="filters">
      <div class="segmented" role="group" aria-label="告警视图">
        <button v-for="(text, name) in tabs" :key="name" class="segmented-btn" :class="{ 'is-active': tab === name }"
          :aria-pressed="tab === name" @click="switchTab(name)">{{ text }}<b v-if="name === 'deliveries' && data?.failed" class="danger"> {{ data.failed }}</b></button>
      </div>
      <select v-if="tab !== 'deliveries'" v-model="selectedSource" aria-label="筛选告警来源">
        <option value="">全部来源</option><option v-for="(name, source) in sourceNames" :key="source" :value="source">{{ name }}</option>
      </select>
      <label v-else class="check"><input v-model="failed" type="checkbox" @change="offset = 0" />只看失败</label>
    </div>
    <section v-if="data" class="panel">
      <div class="panel-head"><h2>{{ tabs[tab] }}</h2><span class="muted text-sm">{{ localTime(data.updated_at) }} 更新</span></div>
      <template v-if="tab !== 'deliveries'">
        <article v-for="item in rows" :key="item.id" class="row">
          <span class="badge" :class="item.resolved_at ? 'delivered' : item.severity">{{ item.resolved_at ? '已恢复' : levels[item.severity] }}</span>
          <div class="body">
            <RouterLink class="title" :to="incidentLink(item.id)">{{ item.title }}<AppIcon name="right" /></RouterLink>
            <p v-if="item.detail && item.detail !== item.title">{{ item.detail }}</p>
            <div class="meta"><span>{{ sourceNames[item.source] ?? item.source }} · {{ item.env.toUpperCase() }}</span><span>{{ item.alert_count }} 次</span>
              <RouterLink v-if="item.source === 'k8s_monitor' && item.cluster_id && item.namespace" class="monitor-link"
                :to="{ path: '/k8s', query: { clusterId: item.cluster_id, namespace: item.namespace, panel: 'monitor' } }">查看 {{ item.namespace }} 巡检记录</RouterLink>
              <time :datetime="item.created_at">开始 {{ localTime(item.created_at) }}</time>
              <time v-if="item.resolved_at" :datetime="item.resolved_at">恢复 {{ localTime(item.resolved_at) }}</time>
              <time v-else-if="item.last_seen_at !== item.created_at" :datetime="item.last_seen_at">最近 {{ localTime(item.last_seen_at) }}</time>
            </div>
            <p v-if="item.muted_until" class="warning">静默至 {{ localTime(item.muted_until) }}</p>
            <p v-if="item.recovering_since && !item.resolved_at" class="muted">首次探测通过，等待下一次定时复检</p>
          </div>
          <div v-if="!item.resolved_at" class="actions">
            <span>{{ stateNames[item.state] }}</span>
            <span v-if="!item.remind_at && (item.source === 'health_probe' || item.source === 'k8s_monitor')" class="muted">提醒已停止</span>
            <select v-else :aria-label="`静默告警 ${item.title}`" :disabled="!!pending || !!error" @change="silence(item, $event)">
              <option value="" disabled selected>{{ pending === item.id ? '保存中' : item.muted_until ? '调整静默' : '静默' }}</option>
              <option v-if="item.muted_until" value="0">解除并提醒</option>
              <option value="30">30 分钟</option><option value="120">2 小时</option><option value="480">8 小时</option>
            </select>
          </div>
        </article>
        <p v-if="!rows.length" role="status" class="empty-state">{{ selectedSource ? '此来源没有匹配的告警。' : tab === 'active' ? '当前没有未恢复的告警。' : '暂无恢复记录。' }}</p>
      </template>
      <template v-else>
        <article v-for="job in data.deliveries" :key="job.id" class="row">
          <span class="badge" :class="job.status">{{ labels[job.status] }}</span>
          <div class="body">
            <RouterLink class="title" :to="incidentLink(job.incident_id)">{{ job.title }}<AppIcon name="right" /></RouterLink>
            <div class="meta"><span>{{ job.channel }}</span><time :datetime="job.created_at">{{ localTime(job.created_at) }}</time>
              <span v-if="job.status === 'retry' && job.next_attempt_at">下次重试 {{ localTime(job.next_attempt_at) }}</span></div>
            <p v-if="job.note">{{ job.note }}</p>
            <details v-if="job.history.length"><summary>查看 {{ job.history.length }} 次投递</summary>
              <p v-for="(entry, n) in job.history" :key="n">{{ localTime(entry.at) }} · {{ entry.ok ? '成功' : '失败' }} · {{ entry.detail }}</p>
            </details>
          </div>
          <div v-if="job.status === 'failed'" class="actions"><button :disabled="!!pending || !!error"
            @click="apply(job.id, () => api.retryDelivery(job.id), '已重新排队，请查看后续投递结果。')">{{ pending === job.id ? '提交中' : '重新发送' }}</button></div>
        </article>
        <p v-if="!data.deliveries.length" role="status" class="empty-state">{{ failed ? '没有停止重试的失败通知。' : '暂无投递记录。' }}</p>
        <div v-if="offset || data.more" class="controls pager"><button :disabled="!offset || loading" @click="offset -= 50">上一页</button>
          <span>第 {{ 1 + offset / 50 }} 页</span><button :disabled="!data.more || loading" @click="offset += 50">下一页</button></div>
      </template>
    </section>
    <p v-else-if="loading" class="empty-state" role="status">正在加载告警…</p>
    <p class="hint muted">{{ tab === 'deliveries' ? '发送失败后将在 30 秒、2 分钟、10 分钟后依次重试。' : tab === 'active' ? '每 15 秒刷新。未恢复的告警每 30 分钟提醒一次，静默仅暂停当前故障的异常提醒。' : '按恢复时间显示最近 50 条，点击标题可查看故障证据。' }}</p>
  </div>
</template>

<style scoped>
.alerts { font-size:.875rem; overflow-wrap:anywhere }
.controls,.filters,.notice,.meta,.actions,.check,.refresh { display:flex; flex-wrap:wrap; align-items:center; gap:8px 14px }
.controls a,.actions button,.pager button,.notice a,.monitor-link,summary { color:var(--accent); font-weight:550 }
.controls a,.check,.actions button,.pager button { min-height:44px; align-content:center }
.refresh,select { border-radius:12px; background:var(--surface); min-height:42px; padding:7px 14px; box-shadow:var(--panel-shadow); color:var(--ink); max-width:100% }
.refresh { gap:7px; color:var(--accent); font-weight:570 }
.filters { justify-content:space-between; margin-bottom:16px }
.notice { padding:12px 16px; margin-bottom:16px; border-radius:14px; background:var(--surface) }
.notice.warning { background:var(--warning-soft) }
.notice.danger { background:var(--danger-soft) }
.danger,.critical,.failed { color:var(--danger) }
.warning,.retry { color:var(--warning) }
.row { display:grid; grid-template-columns:76px minmax(0,1fr) auto; gap:10px 14px; align-items:start; padding:18px 20px }
.row + .row { border-top:1px solid var(--line) }
.badge { font-size:.8125rem; font-weight:610; padding:4px 6px; border-radius:9px; text-align:center; background:var(--soft) }
.critical,.failed { background:var(--danger-soft) }
.badge.warning,.retry { background:var(--warning-soft) }
.delivered { background:var(--success-soft); color:var(--success) }
.cancelled,.meta,.actions { color:var(--muted) }
.actions { justify-content:flex-end; font-size:.8125rem }
.actions select { background:var(--soft); color:var(--accent); padding-inline:10px; box-shadow:none }
.body { display:grid; gap:5px; min-width:0 }
.title { font-size:1rem; font-weight:620; width:fit-content }
.title .app-icon { display:inline-block; vertical-align:-2px; margin-left:4px; color:var(--muted) }
.title:hover { color:var(--accent) }
.meta,.hint,details { font-size:.8125rem }
.hint { margin:14px 4px }
summary { width:fit-content; line-height:30px }
.pager { padding:8px 20px; justify-content:center }
button:disabled { opacity:.6 }
@media(max-width:760px){
  .row { grid-template-columns:auto minmax(0,1fr); padding:16px; gap:10px }
  .actions { grid-column:2; justify-content:space-between }
  .filters .segmented { width:100% }
  .segmented-btn { padding-inline:6px }
  .meta { gap:3px 9px }
}
</style>
