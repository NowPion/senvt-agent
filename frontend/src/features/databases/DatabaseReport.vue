<script setup lang="ts">
import { computed, ref } from 'vue';
import { localTime } from '../../shared/time';
import { engines, type DatabaseSnapshot, type Engine } from './api';

const props = defineProps<{ engine: Engine; report: DatabaseSnapshot }>();
const redis = props.engine === 'redis';
const postgres = props.engine === 'postgresql';
const tabs = { slow: '慢查询', sessions: '活动连接', objects: redis ? '键空间' : '库表容量' };
const tab = ref<keyof typeof tabs>('slow');
const keyword = ref('');
const threshold = ref<number | string>('');
const order = ref<'average_ms' | 'maximum_ms' | 'total_ms' | 'calls'>('average_ms');
const metrics: Record<string, string> = {
  connections: '当前连接', max_connections: '连接上限', uptime_sec: '运行时长', running: '运行中线程',
  commits: '事务提交', rollbacks: '事务回滚', deadlocks: '死锁', cache_hits: '缓存命中', disk_reads: '磁盘读取',
  queries: '累计查询', slow_count: '慢查询计数', failed_connections: '连接失败', buffer_requests: '缓冲池读请求',
  blocked: '阻塞客户端', memory_bytes: '已用内存', peak_bytes: '峰值内存', ops_sec: '每秒操作',
  cache_misses: '缓存未命中', evictions: '淘汰键', expired: '过期键',
};
const number = new Intl.NumberFormat('zh-CN', { maximumFractionDigits: 3 });
function fmt(value: number | null) {
  if (value == null) return '—';
  return value > 0 && value < .001 ? '<0.001' : number.format(value);
}
function bytes(value: number | null) {
  if (value == null) return '—';
  const units = ['B', 'KiB', 'MiB', 'GiB', 'TiB', 'PiB'];
  let index = 0;
  while (value >= 1024 && index < units.length - 1) { value /= 1024; index++; }
  return `${fmt(value)} ${units[index]}`;
}
function metric(key: string, value: number) {
  if (key.endsWith('_bytes')) return bytes(value);
  if (key === 'uptime_sec') {
    if (value < 60) return `${value} 秒`;
    if (value < 3600) return `${Math.floor(value / 60)} 分钟`;
    if (value < 86400) return `${Math.floor(value / 3600)} 小时`;
    return `${Math.floor(value / 86400)} 天 ${Math.floor(value / 3600) % 24} 时`;
  }
  return fmt(value);
}
const needle = computed(() => keyword.value.trim().toLowerCase());
function matches(...values: (string | number | null)[]) {
  return !needle.value || values.some((value) => String(value ?? '').toLowerCase().includes(needle.value));
}
const slow = computed(() => props.report.slow_queries.filter((row) =>
  row.average_ms >= Number(threshold.value) && matches(row.fingerprint, row.operation))
  .sort((a, b) => b[order.value] - a[order.value]));
const longest = computed(() => slow.value.reduce((max, row) => Math.max(max, row[order.value]), 0));
const sessions = computed(() => props.report.sessions.filter((row) =>
  matches(row.username, row.database, row.operation, row.id, row.state, row.fingerprint)));
const databases = computed(() => props.report.databases.filter((row) => matches(row.name)));
const objects = computed(() => props.report.objects.filter((row) => matches(row.name, row.schema_name)));
const source = redis ? 'SLOWLOG GET' : postgres ? 'pg_stat_statements' : 'performance_schema';
</script>

<template>
  <div class="report">
    <div class="summary">
      <h3>{{ engines[engine] }} {{ report.version ?? '版本不可见' }}</h3>
      <p class="muted" role="status">{{ localTime(report.checked_at) }} 采集 · 连接耗时 {{ fmt(report.latency_ms) }} ms</p>
    </div>
    <dl v-if="Object.keys(report.metrics).length" class="metrics">
      <div v-for="(value, key) in report.metrics" :key="key">
        <dt>{{ metrics[key] }}</dt><dd>{{ metric(key, value) }}</dd>
      </div>
    </dl>
    <ul v-if="report.warnings.length" class="warnings" aria-label="采集提示">
      <li v-for="warning in report.warnings" :key="warning">{{ warning }}</li>
    </ul>
    <div class="segmented" role="group" aria-label="诊断详情">
      <button v-for="(text, key) in tabs" :key="key" class="segmented-btn" type="button"
        :aria-pressed="tab === key" :class="{ 'is-active': tab === key }" @click="tab = key; keyword = ''">{{ text }}</button>
    </div>
    <div class="filters">
      <el-input v-model="keyword" type="search" clearable aria-label="筛选诊断结果"
        :placeholder="tab === 'slow' ? '操作或编号' : tab === 'sessions' ? '连接编号、状态或操作' : '名称'" />
      <template v-if="tab === 'slow'">
        <label>平均耗时 ≥
          <input v-model.number="threshold" type="number" step="any" min="0" placeholder="0" aria-label="最短平均耗时（毫秒）" /> ms
        </label>
        <select v-if="!redis" v-model="order" aria-label="排序方式">
          <option value="average_ms">平均耗时优先</option><option value="maximum_ms">最大耗时优先</option>
          <option value="total_ms">总耗时优先</option><option value="calls">调用次数优先</option>
        </select>
      </template>
    </div>
    <template v-if="tab === 'slow'">
      <p class="muted">{{ source }} · {{ redis ? '最近 50 条，按耗时排列。仅显示命令名和日志编号，隐藏所有参数和键。' : '按平均耗时取前 50 组累计统计。仅显示操作和查询指纹，隐藏原文和参数。横线表示所选排序指标相对最高值的比例。' }}</p>
      <p v-if="!slow.length" class="empty-state">{{ report.slow_queries.length ? '没有符合条件的查询，请调整筛选。' : redis ? '没有可见的慢日志，请检查慢日志阈值和权限。' : '暂无可见的查询统计，可切换到活动连接查看正在执行的查询。' }}</p>
      <div v-else class="scroll" role="region" aria-label="慢查询统计" tabindex="0">
        <table>
          <thead><tr><th>{{ redis ? '命令 / 编号' : '操作 / 指纹' }}</th><th>{{ redis ? '耗时' : '平均' }} (ms)</th>
            <th v-if="redis">开始时间</th>
            <template v-else><th>最大 (ms)</th><th>总计 (ms)</th><th>次数</th><th>{{ postgres ? '处理行' : '扫描行' }}</th></template>
          </tr></thead>
          <tbody><tr v-for="(row, index) in slow" :key="`${row.fingerprint}-${index}`">
            <th><strong>{{ row.operation }}</strong><code>{{ row.fingerprint }}</code>
              <span v-if="longest" class="bar" aria-hidden="true" :style="{width: `${100 * row[order] / longest}%`}" />
            </th>
            <td>{{ fmt(row.average_ms) }}</td>
            <td v-if="redis">{{ row.started_at && localTime(row.started_at) }}</td>
            <template v-else><td>{{ fmt(row.maximum_ms) }}</td><td>{{ fmt(row.total_ms) }}</td><td>{{ fmt(row.calls) }}</td><td>{{ fmt(row.rows_count) }}</td></template>
          </tr></tbody>
        </table>
      </div>
    </template>
    <template v-else-if="tab === 'sessions'">
      <p class="muted">{{ redis ? '最多显示最近活动的 50 个客户端，包含本次采集连接。' : postgres ? '显示最长的 50 个非空闲连接。耗时从本次或最近一次查询开始计算。' : '显示当前命令持续时间最长的 50 个非休眠连接。没有 PROCESS 权限时仅可查看本账号。' }}</p>
      <p v-if="!sessions.length" class="empty-state">{{ report.sessions.length ? '没有符合条件的连接' : '暂无可见的活动连接' }}</p>
      <div v-else class="scroll" role="region" aria-label="活动连接详情" tabindex="0">
        <table>
          <thead><tr><th>编号</th><th>库</th><th v-if="!redis">账号</th><th>状态</th><th>{{ redis ? '最近命令' : '操作' }}</th><th>{{ redis ? '空闲' : '持续' }} (ms)</th></tr></thead>
          <tbody><tr v-for="row in sessions" :key="row.id">
            <th>{{ row.id }}</th><td>{{ row.database ?? '—' }}</td><td v-if="!redis">{{ row.username ?? '—' }}</td>
            <td>{{ row.state }}</td><td>{{ row.operation ?? '—' }}<code v-if="row.fingerprint">{{ row.fingerprint }}</code></td><td>{{ fmt(row.elapsed_ms) }}</td>
          </tr></tbody>
        </table>
      </div>
    </template>
    <template v-else>
      <p class="muted">{{ redis ? 'INFO 列出的非空键空间，最多 100 个。仅展示统计值。' : '列出最多 100 个可见库及容量最大的 100 张可读表。表大小包含索引，行数为估算值。' }}</p>
      <p v-if="!databases.length && !objects.length" class="empty-state">{{ needle ? '没有符合条件的结果' : '暂无可见数据，请检查账号权限或数据量。' }}</p>
      <div v-if="databases.length" class="scroll" role="region" aria-label="数据库容量" tabindex="0">
        <table><thead><tr><th>数据库</th><th v-if="!postgres">表数</th><th>容量</th></tr></thead>
          <tbody><tr v-for="row in databases" :key="row.name"><th>{{ row.name }}</th><td v-if="!postgres">{{ fmt(row.count) }}</td><td>{{ bytes(row.size_bytes) }}</td></tr></tbody>
        </table>
      </div>
      <div v-if="objects.length" class="scroll" role="region" :aria-label="tabs.objects" tabindex="0">
        <table>
          <thead><tr><th>{{ redis ? '键空间' : postgres ? '模式 / 表名' : '数据库 / 表名' }}</th><th>{{ redis ? '键数' : '估算行数' }}</th>
            <template v-if="redis"><th>设置过期</th><th>平均 TTL (ms)</th></template><th v-else>容量</th>
          </tr></thead>
          <tbody><tr v-for="(row, index) in objects" :key="index">
            <th><span v-if="row.schema_name" class="muted">{{ row.schema_name }} / </span>{{ row.name }}</th><td>{{ fmt(row.count) }}</td>
            <template v-if="redis"><td>{{ fmt(row.expires) }}</td><td>{{ fmt(row.avg_ttl_ms) }}</td></template><td v-else>{{ bytes(row.size_bytes) }}</td>
          </tr></tbody>
        </table>
      </div>
    </template>
  </div>
</template>

<style scoped>
.report { display:grid; grid-template-columns:minmax(0,1fr); gap:16px; padding:16px; border-top:1px solid var(--line); font-size:.8125rem; overflow-wrap:anywhere }
.summary, .filters, label { display:flex; align-items:center; gap:10px; flex-wrap:wrap }
.summary { justify-content:space-between }
h3 { font-size:1rem; font-weight:650 }
.metrics { display:grid; grid-template-columns:repeat(auto-fit,minmax(min(100%,132px),1fr)); gap:12px; padding:14px; background:var(--soft); border-radius:var(--control-radius) }
dt { color:var(--muted) }
dd { font-weight:620; font-size:1rem }
.warnings { padding:12px; border-radius:var(--control-radius); color:var(--warning); background:var(--warning-soft); display:grid; gap:6px }
.segmented { justify-self:start }
.filters .el-input { flex:1 0 min(100%,155px) }
select, input { min-height:38px; padding:6px 10px; border:1px solid var(--line); background:var(--soft); border-radius:var(--control-radius) }
input { width:96px }
.scroll { overflow:auto; max-height:490px; border:1px solid var(--line); border-radius:var(--control-radius) }
table { width:100%; text-align:right; white-space:nowrap; border-collapse:collapse }
th, td { padding:10px; border-bottom:1px solid var(--line); font-weight:500 }
thead th { position:sticky; top:0; background:var(--soft); color:var(--muted); z-index:1 }
tr > :first-child { text-align:left }
tr:last-child > td, tbody tr:last-child > th { border-bottom:0 }
code { display:block; font-size:.75rem; color:var(--muted); white-space:normal; max-width:180px; min-width:100px }
.bar { display:block; height:3px; margin-top:5px; border-radius:3px; background:var(--accent) }
@media(max-width:767px) { .metrics { grid-template-columns:repeat(2,minmax(0,1fr)) } .segmented-btn { padding-inline:8px } input, select { min-height:44px; font-size:1rem } }
</style>
