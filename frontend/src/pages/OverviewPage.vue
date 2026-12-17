<script setup lang="ts">
import { computed, ref } from 'vue';
import { useOverview } from '../features/overview/useOverview';
import { buildQueue, matches } from '../features/overview/queue';
import { metrics, reading } from '../features/monitor/metrics';
import { localTime } from '../shared/time';
import AppIcon from '../shared/AppIcon.vue';
import ReleaseFeed from '../features/overview/ReleaseFeed.vue';
import ServiceRoster from '../features/overview/ServiceRoster.vue';
import HandoverDialog from '../features/overview/HandoverDialog.vue';
import TrendAlerts from '../features/overview/TrendAlerts.vue';

const { data, hostSummaries, trends, loading, error, refreshedAt, refresh } = useOverview();
const env = ref('');
const search = ref('');
const filter = ref('');
const resourceMetrics = metrics.filter(metric => metric.key.endsWith('_pct'));
const sortBy = ref<(typeof resourceMetrics)[number]['key']>('cpu_pct');
const resourceRows = computed(() => {
  const key = sortBy.value;
  return hostSummaries.value.filter(host => (!env.value || host.env === env.value)
    && ['healthy', 'risk', 'missing'].includes(host.status) && host.latest && !host.latest.error
    && resourceMetrics.some(metric => Number.isFinite(host.latest?.[metric.key])))
    .sort((a, b) => (b.latest?.[key] ?? -Infinity) - (a.latest?.[key] ?? -Infinity)
      || a.name.localeCompare(b.name, 'zh-CN'))
    .slice(0, 3);
});
const apps = computed(() => data.value?.apps.filter(app => (!env.value || app.env === env.value)
  && matches(search.value, app.name, app.slug, app.health?.detail ?? '')) ?? []);
const queue = computed(() => data.value ? buildQueue(data.value, env.value, search.value) : []);
const visible = computed(() => filter.value ? queue.value.filter(item => item.kind === filter.value) : queue.value);
const scopes = computed(() => {
  const counts = { incident: 0, health: 0, approval: 0 };
  for (const item of queue.value) counts[item.kind]++;
  return [
    { key: '', name: '全部待办', count: queue.value.length, icon: 'tasks' },
    { key: 'incident', name: '未恢复故障', count: counts.incident, icon: 'warning' },
    { key: 'health', name: '检查异常', count: counts.health, icon: 'incidents' },
    { key: 'approval', name: '待审批', count: counts.approval, icon: 'approvals' },
  ] as const;
});
function clearFilter() {
  search.value = '';
  filter.value = '';
  env.value = '';
}
</script>

<template>
  <div class="duty">
    <header class="page-head">
      <div>
        <h1>值班工作台</h1>
        <p v-if="refreshedAt">{{ error ? '上次更新' : '更新于' }} {{ refreshedAt }} <span>每 30 秒刷新</span></p>
      </div>
      <div class="head-tools">
        <el-button class="reload" aria-label="刷新" title="刷新" :loading="loading" @click="refresh">
          <AppIcon v-if="!loading" name="refresh" />
        </el-button>
        <RouterLink to="/workbench?mode=incidents&new=1" class="start"><AppIcon name="plus" />发起排查</RouterLink>
      </div>
    </header>
    <div v-if="error" class="fetch-error" role="alert">
      <span>{{ error }}。{{ data ? '当前显示上次成功获取的数据。' : '请检查后端服务和数据库连接。' }}</span>
      <button @click="refresh">重试</button>
    </div>
    <template v-if="data">
      <div class="filters">
        <el-input v-model="search" clearable aria-label="搜索应用、待办或负责人" placeholder="搜索应用、待办或负责人" type="search">
          <template #prefix><AppIcon name="search" /></template>
        </el-input>
        <label>
          <select v-model="env" aria-label="筛选环境">
            <option value="">全部环境</option><option value="prod">生产</option><option value="staging">预发布</option><option value="dev">开发</option>
          </select>
          <AppIcon name="down" />
        </label>
        <div class="coverage" aria-label="已接入资源">
          <RouterLink to="/apps"><AppIcon name="apps" />{{ data.apps.length }} 应用</RouterLink>
          <RouterLink to="/hosts"><AppIcon name="hosts" />{{ data.hosts }} 主机</RouterLink>
          <RouterLink to="/assets"><AppIcon name="assets" />{{ data.clusters }} 集群</RouterLink>
        </div>
      </div>
      <div class="tabs" role="group" aria-label="待办类型">
        <button v-for="tab in scopes" :key="tab.key" :class="tab.key" :aria-pressed="tab.key === filter" @click="filter = tab.key">
          <span class="mark"><AppIcon :name="tab.icon" /></span>
          <span class="scope-label">{{ tab.name }}</span>
          <b>{{ tab.count }}</b>
        </button>
      </div>
      <div class="board" :class="{ 'is-compact': !visible.length && !apps.length && !resourceRows.length }">
        <div class="primary">
          <section class="panel">
            <div class="panel-head queue-head">
              <h2>待办队列</h2>
              <div class="queue-tools">
                <TrendAlerts v-if="trends" :alerts="trends.alerts" :rules="trends.rules" :env="env" />
                <small v-else-if="trends === null" class="muted">预警暂不可用</small>
                <button v-if="search || filter || env" class="reset" @click="clearFilter">清除筛选</button>
                <HandoverDialog :data="data" :env="env" :stale="!!error" />
              </div>
            </div>
            <div v-if="visible.length" class="tasks">
              <RouterLink v-for="item in visible" :key="item.kind + item.id" :to="item.to" class="task">
                <span :class="['status', `priority-${item.priority}`]">{{ item.label }}</span>
                <span class="description"><strong>{{ item.title }}</strong><small>{{ item.context }}</small></span>
                <span class="metadata"><span>{{ item.env.toUpperCase() }}</span><time :datetime="item.time">{{ localTime(item.time) }}</time></span>
                <AppIcon name="right" />
              </RouterLink>
            </div>
            <div v-else class="hint" role="status">
              <template v-if="search || filter || env"><AppIcon name="search" />没有匹配的待办。</template>
              <template v-else-if="error"><AppIcon name="history" />上次更新时没有待办。</template>
              <span v-else class="done"><AppIcon name="check" />暂无待办</span>
            </div>
          </section>
          <ServiceRoster :apps="apps" :as-of="data.updated_at" :env="env">
            <div v-if="search || env" class="hint"><AppIcon name="search" />没有匹配的应用。</div>
            <div v-else class="hint setup">
              <AppIcon name="apps" />
              <span>{{ data.hosts || data.clusters ? '接入应用后可查看健康状态。' : '请先接入主机或集群。' }}</span>
              <RouterLink :to="data.hosts || data.clusters ? '/apps' : '/assets'">
                {{ data.hosts || data.clusters ? '进入应用与发布' : '进入基础设施' }}<AppIcon name="right" />
              </RouterLink>
            </div>
          </ServiceRoster>
          <section v-if="resourceRows.length" class="panel resources">
            <div class="panel-head"><h2 id="resource-title">主机资源</h2><small class="muted">最近采样 · 最多显示 3 台</small></div>
            <div class="readings">
              <table aria-labelledby="resource-title">
                <thead>
                  <tr>
                    <th scope="col">主机</th>
                    <th v-for="metric in resourceMetrics" :key="metric.key" scope="col" :aria-sort="sortBy === metric.key ? 'descending' : undefined">
                      <button type="button" :aria-label="`按${metric.label}使用率降序排列`" @click="sortBy = metric.key">
                        {{ metric.label }}<AppIcon v-if="sortBy === metric.key" name="down" />
                      </button>
                    </th>
                  </tr>
                </thead>
                <tbody>
                  <tr v-for="host in resourceRows" :key="host.id">
                    <th scope="row">
                      <RouterLink :to="{ name: 'monitor', query: { hostId: host.id } }">{{ host.name }}</RouterLink>
                      <time v-if="host.latest" :datetime="host.latest.sampled_at">{{ localTime(host.latest.sampled_at) }}</time>
                    </th>
                    <td v-for="metric in resourceMetrics" :key="metric.key">{{ reading(metric.key, host.latest?.[metric.key] ?? null) }}</td>
                  </tr>
                </tbody>
              </table>
            </div>
          </section>
        </div>
        <aside class="activity">
          <section class="panel">
            <div class="panel-head"><h2>值班保障</h2><RouterLink to="/system">系统状态</RouterLink></div>
            <div class="flex flex-wrap items-center gap-x-5 gap-y-2 px-5 py-4 text-sm text-[var(--accent)]">
              <RouterLink to="/monitor">监控大盘</RouterLink>
              <RouterLink to="/alerts">告警中心</RouterLink>
              <RouterLink to="/alerts?tab=deliveries" :class="{ 'text-[var(--danger)]': data.failed_deliveries }">
                {{ data.failed_deliveries ? `${data.failed_deliveries} 条通知失败` : '通知记录' }}
              </RouterLink>
            </div>
          </section>
          <ReleaseFeed :apps="apps" :releases="data.releases" :filtered="!!(search || env)" />
          <RouterLink to="/workbench?mode=copilot" class="panel helper">
            <span class="assistant-mark"><AppIcon name="copilot" /></span>
            <span>
              <strong>运维助手</strong>
              <span>{{ data.model_enabled ? '已配置模型，可结合巡检证据连续追问' : '基础采集模式，未配置语言模型' }}</span>
            </span>
            <AppIcon name="right" />
          </RouterLink>
        </aside>
      </div>
    </template>
    <el-skeleton v-else-if="loading" :rows="7" animated />
  </div>
</template>

<style scoped>
.head-tools, .filters, .coverage, .coverage a, .fetch-error, .hint, .done, .helper, .queue-tools { display:flex; align-items:center; gap:12px }
.queue-head { padding-block:7px; gap:4px 10px }
.queue-tools { margin-left:auto; flex-wrap:wrap }
.page-head p span::before { content:'·'; margin-inline:6px }
.reload.el-button, .start { height:42px; border:none; border-radius:999px; display:inline-flex; align-items:center; justify-content:center; gap:6px }
.reload.el-button { width:42px; background:var(--surface); color:var(--accent); box-shadow:var(--panel-shadow); padding:0; font-size:1.22rem }
.reload:hover { background:var(--selection) }
.start { padding-inline:18px 21px; font-weight:600; color:white; background:var(--primary-fill); transition:background-color .15s }
.start .app-icon { font-size:1.2rem }
.start:hover { background:var(--primary-hover) }
.filters { flex-wrap:wrap; margin-bottom:20px }
.filters .el-input { flex:1; max-width:390px; min-width:190px }
.filters :deep(.el-input__wrapper) { box-shadow:none; background:var(--fill); min-height:40px; padding-inline:14px }
.filters :deep(.el-input__wrapper.is-focus) { box-shadow:inset 0 0 0 2px var(--accent); background:var(--surface) }
.filters .el-input .app-icon { font-size:1.15rem }
.filters label { position:relative; color:var(--ink) }
.filters label .app-icon { position:absolute; right:11px; top:50%; transform:translateY(-50%); pointer-events:none; color:var(--muted) }
.filters select { appearance:none; -webkit-appearance:none; background:var(--surface); box-shadow:var(--panel-shadow); border-radius:var(--control-radius); padding:6px 34px 6px 14px; font-size:.875rem; min-height:40px; font-weight:520 }
.coverage { margin-left:auto; gap:20px; font-size:.875rem; color:var(--muted) }
.coverage a { gap:6px; min-height:40px; white-space:nowrap }
.coverage a:hover { color:var(--accent) }
.coverage .app-icon { font-size:1.0625rem }
.fetch-error { justify-content:space-between; padding:14px 16px; color:var(--danger); background:var(--danger-soft); border-radius:var(--control-radius); margin-bottom:18px }
.fetch-error button, .reset { color:var(--accent); font-size:.875rem; flex:none; font-weight:550 }
.tabs { display:grid; grid-template-columns:repeat(4,minmax(0,1fr)); gap:16px; margin-bottom:22px }
.tabs button { --tone:var(--blue); display:grid; grid-template-columns:1fr auto; align-items:center; row-gap:13px; text-align:left; padding:18px 20px 16px; background:var(--surface); border-radius:var(--panel-radius); box-shadow:var(--panel-shadow); transition:background-color .18s, color .18s }
.tabs .incident { --tone:var(--red) }
.tabs .health { --tone:var(--orange) }
.tabs .approval { --tone:var(--indigo) }
.mark, .assistant-mark { display:grid; place-items:center; flex:none }
.mark { background:var(--tone); color:white; width:36px; height:36px; border-radius:50%; font-size:1.375rem }
.scope-label { grid-column:1 / -1; font-size:1rem; font-weight:600; color:var(--muted) }
.tabs b { grid-column:2; grid-row:1; font-size:2.125rem; font-weight:680; line-height:1.1; letter-spacing:-.035em }
.tabs button:hover { box-shadow:inset 0 0 0 1.5px var(--tone) }
.tabs button[aria-pressed=true] { background:var(--primary-fill); color:white }
.tabs button[aria-pressed=true] .mark { background:white; color:var(--primary-fill) }
.tabs button[aria-pressed=true] .scope-label { color:inherit }
.board { display:grid; grid-template-columns:minmax(0, 1.85fr) minmax(310px,1fr); gap:20px }
.primary, .activity { display:grid; gap:20px; align-content:start; min-width:0 }
.tasks { overflow:auto; max-height:420px; padding:0 20px }
.task { display:grid; grid-template-columns:82px minmax(0, 1fr) auto 16px; align-items:center; padding:15px 2px; gap:12px }
.task + .task { border-top:1px solid var(--line) }
.task:hover strong, .helper:hover strong { color:var(--accent) }
.task:focus-visible { outline-offset:-2px }
.status { width:max-content; padding:4px 9px; background:var(--selection); color:var(--accent); border-radius:9px; font-size:.8125rem; font-weight:600 }
.priority-0, .priority-1 { background:var(--danger-soft); color:var(--danger) }
.priority-2 { background:var(--warning-soft); color:var(--warning) }
.description, .metadata { display:grid; gap:4px; min-width:0 }
.description strong { font-weight:600; overflow-wrap:anywhere }
.description small, .metadata, .task .app-icon { color:var(--muted); font-size:.8125rem; overflow-wrap:anywhere }
.metadata { text-align:right; white-space:nowrap }
.hint { gap:8px; padding:14px 20px; font-size:.875rem; color:var(--muted) }
.hint > .app-icon { font-size:1.125rem }
.done { gap:8px; color:var(--success); font-weight:550 }
.done .app-icon { font-size:1.25rem }
.setup { flex-wrap:wrap; row-gap:0 }
.setup a { display:inline-flex; gap:4px; align-items:center; margin-left:auto; color:var(--accent); font-weight:550 }
.setup a:hover, .readings a:hover { text-decoration:underline }
.readings { padding:0 20px 6px }
.readings table { width:100%; table-layout:fixed; text-align:right; font-size:.875rem }
.readings th { font-weight:550 }
.readings th:first-child { width:37%; text-align:left; overflow-wrap:anywhere }
.readings thead { color:var(--muted); font-size:.8125rem }
.readings button { display:inline-flex; gap:3px; align-items:center; min-height:36px }
.readings [aria-sort], .readings button:hover, .readings a { color:var(--accent) }
.readings tbody tr { border-top:1px solid var(--line) }
.readings tbody th { padding-block:8px }
.readings time { display:block; font-size:.75rem; font-weight:400; color:var(--muted) }
.helper { gap:15px; padding:24px 20px; background:linear-gradient(112deg, color-mix(in srgb, var(--indigo) 9%,var(--surface)),var(--surface) 85%) }
.assistant-mark { width:54px; height:54px; border-radius:18px; background:linear-gradient(135deg,#387dff 5%,#6c5bed 55%,#c357d4); color:white; box-shadow:0 4px 12px #7351de24; font-size:2rem }
.helper strong { font-weight:650; font-size:1.0625rem }
.helper span span { margin-top:4px; display:block; color:var(--muted); font-size:.875rem; text-wrap:pretty }
.helper > .app-icon { margin-left:auto; flex:none; color:var(--muted) }
@media (max-width:1120px) {
  .tabs { gap:12px }
  .tabs button { padding:14px 16px }
  .board { grid-template-columns:minmax(0, 1.6fr) minmax(265px,1fr); gap:16px }
  .primary, .activity { gap:16px }
  .helper { padding:18px 16px; gap:12px }
  .assistant-mark { width:42px; height:42px; border-radius:14px; font-size:1.625rem }
}
@media (min-width:941px) {
  .board.is-compact .primary { grid-row:span 2 }
  .board.is-compact .activity { display:contents }
  .board.is-compact .helper { grid-column:1 / -1; padding-block:14px }
  .board.is-compact .assistant-mark { width:42px; height:42px; border-radius:14px; font-size:1.625rem }
}
@media (max-width:940px) {
  .board { grid-template-columns:minmax(0,1fr) }
  .coverage { gap:14px }
}
@media (max-width:767px) {
  .duty .page-head { align-items:flex-start; gap:8px }
  .page-head p { display:grid; font-size:.75rem; gap:1px }
  .page-head p span::before { display:none }
  .head-tools { gap:8px }
  .reload.el-button, .start { min-height:44px }
  .start { padding:0 14px; font-size:.875rem }
  .filters { gap:6px 10px; margin-bottom:10px }
  .filters .el-input { min-width:140px; max-width:none }
  .filters :deep(.el-input__wrapper), .filters select, .coverage a, .setup a, .reset { min-height:44px }
  .filters select { font-size:1rem; padding-left:11px }
  .coverage { width:100%; margin:0; gap:22px; font-size:.8125rem }
  .tabs { grid-template-columns:1fr 1fr; gap:12px; margin-bottom:16px }
  .tabs button { row-gap:8px; padding:13px 16px }
  .tabs b { font-size:1.75rem }
  .scope-label { font-size:.9375rem }
  .mark { width:30px; height:30px; font-size:1.125rem }
  .task { grid-template-columns:1fr auto; gap:6px }
  .description { grid-column:1/-1; grid-row:2 }
  .metadata { display:flex; gap:8px; white-space:normal }
  .task .app-icon { display:none }
  .hint { padding:12px 16px }
  .setup { padding-block:6px }
  .readings { padding-inline:16px; overflow-x:auto }
  .readings table { font-size:.8125rem }
  .readings button, .readings a { min-height:44px; min-width:44px; justify-content:flex-end }
  .readings a { display:inline-flex; align-items:center; justify-content:flex-start; max-width:100% }
}
@media (max-width:390px) {
  .start .app-icon { display:none }
  .duty .page-head h1 { font-size:1.625rem }
}
@media (max-width:359px) {
  .filters :deep(.el-input__prefix) { display:none }
  .filters :deep(.el-input__wrapper) { padding-inline:10px }
}
</style>
