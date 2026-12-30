<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, reactive, ref, shallowRef, watch } from 'vue';
import { api } from '../../app/api';
import AppIcon from '../../shared/AppIcon.vue';
import type { CallFilters, ModelCalls } from './types';

const ranges = [1, 7, 30] as const;
const statuses = { success: '成功', error: '失败', cancelled: '已取消' };
const timestamp = new Intl.DateTimeFormat('zh-CN', {
  month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit', second: '2-digit', hourCycle: 'h23',
});
const percent = new Intl.NumberFormat('zh-CN', { style: 'percent', maximumFractionDigits: 1 });
const filters = reactive<CallFilters>({ days: 7, model: '', status: '' });
const pageSize = ref(10);
const page = ref(1);
const report = shallowRef<ModelCalls>();
const pages = computed(() => Math.ceil((report.value?.total ?? 0) / pageSize.value));
const loading = ref(false);
const error = ref('');
const pager = ref<HTMLElement>();
let controller: AbortController | undefined;
let requestedAsOf: string | undefined;

async function load(target: number, asOf?: string) {
  controller?.abort();
  const request = controller = new AbortController();
  loading.value = true;
  error.value = '';
  page.value = target;
  requestedAsOf = asOf;
  const offset = (target - 1) * pageSize.value;
  try {
    const result = await api.getModelCalls(filters, offset, pageSize.value, request.signal, asOf);
    if (request.signal.aborted) return;
    if (offset && offset >= result.total) {
      void load(1);
      return;
    }
    report.value = result;
  } catch (reason) {
    if (!request.signal.aborted) error.value = reason instanceof Error ? reason.message : '请检查网络连接';
  } finally {
    if (!request.signal.aborted) loading.value = false;
  }
  if (asOf) {
    await nextTick();
    if (request.signal.aborted) return;
    pager.value?.focus({ preventScroll: true });
    pager.value?.scrollIntoView?.({ block: 'start' });
  }
}

function turnPage(target: number) {
  if (target !== page.value) void load(target, report.value?.as_of);
}

watch(filters, () => load(1), { immediate: true });
onBeforeUnmount(() => controller?.abort());
</script>

<template>
  <section class="panel" aria-labelledby="calls-title">
    <header class="panel-head">
      <h2 id="calls-title">调用记录</h2>
      <el-button :disabled="loading" @click="load(page)"><AppIcon name="refresh" />刷新</el-button>
    </header>
    <div class="filters">
      <div class="segmented" role="group" aria-label="统计时段">
        <button v-for="range in ranges" :key="range" type="button" class="segmented-btn" :class="{ 'is-active': range === filters.days }"
          :aria-pressed="filters.days === range" @click="filters.days = range">最近 {{ range }} 天</button>
      </div>
      <label>模型名称
        <select v-model="filters.model" aria-label="模型名称">
          <option value="">全部模型</option>
          <option v-if="filters.model && !report?.models.includes(filters.model)" :value="filters.model">{{ filters.model }}</option>
          <option v-for="model in report?.models" :key="model" :value="model">{{ model }}</option>
        </select>
      </label>
      <label>调用状态
        <select v-model="filters.status" aria-label="调用状态">
          <option value="">全部状态</option>
          <option v-for="(label, status) in statuses" :key="status" :value="status">{{ label }}</option>
        </select>
      </label>
    </div>
    <div v-if="loading" class="empty-state" role="status">正在加载调用记录…</div>
    <div v-else-if="error" class="empty-state" role="alert">
      <p class="error mb-3">调用记录加载失败，{{ error }}</p>
      <el-button @click="load(page, requestedAsOf)">重试</el-button>
    </div>
    <template v-else-if="report">
      <dl aria-label="筛选范围汇总">
        <div><dt>调用次数</dt><dd>{{ report.total }}</dd></div>
        <div><dt>成功次数</dt><dd>{{ report.successes }}</dd></div>
        <div class="coverage">
          <dt>Token 已上报</dt>
          <dd>{{ report.metered }} / {{ report.total }} <span v-if="report.total">（{{ percent.format(report.metered / report.total) }}）</span></dd>
          <dd class="muted">未上报 {{ report.total - report.metered }} 次</dd>
        </div>
        <div><dt>输入 Token</dt><dd>{{ report.input_tokens ?? '未上报' }}</dd></div>
        <div><dt>输出 Token</dt><dd>{{ report.output_tokens ?? '未上报' }}</dd></div>
        <div><dt>总 Token</dt><dd>{{ report.total_tokens ?? '未上报' }}</dd></div>
      </dl>
      <p class="note muted">汇总覆盖符合筛选条件的全部调用。Token 仅累计服务商上报的用量，未上报不代表 0。</p>
      <p v-if="!report.total" class="empty-state" role="status">暂无调用记录，可调整筛选条件或稍后刷新。</p>
      <template v-else>
        <nav ref="pager" class="pagination" tabindex="-1" aria-label="调用记录分页">
          <div class="page-info">
            <span class="muted" role="status">第 {{ page }} / {{ pages }} 页 · 共 {{ report.total }} 条</span>
            <select v-model.number="pageSize" aria-label="每页条数" @change="load(1, report.as_of)">
              <option v-for="size in [10, 20, 50, 100]" :key="size" :value="size">每页 {{ size }} 条</option>
            </select>
          </div>
          <el-pagination v-if="pages > 1" layout="prev, pager, next, jumper" :pager-count="5"
            prev-text="上一页" next-text="下一页" :current-page="page" :page-count="pages" @current-change="turnPage" />
        </nav>
        <table aria-label="单次模型调用明细">
          <thead>
            <tr>
              <th scope="col">时间 / 配置 / 模型</th><th scope="col">来源 / 阶段 / 任务 ID</th><th scope="col">状态 / 耗时</th>
              <th scope="col">输入 Token</th><th scope="col">输出 Token</th><th scope="col">总 Token</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="call in report.items" :key="call.id">
              <td>
                <time :datetime="call.created_at" class="muted">{{ timestamp.format(new Date(call.created_at)) }}</time>
                <strong>{{ call.profile_name }}</strong>
                <span>{{ call.model }}</span>
              </td>
              <td>
                {{ call.source }} · {{ call.stage }}
                <code class="mono muted select-all">{{ call.task_id }}</code>
              </td>
              <td>
                <strong :class="call.status">{{ statuses[call.status] }}</strong>
                <span>{{ call.duration_ms }} ms</span>
                <p v-if="call.error" class="error">{{ call.error }}</p>
              </td>
              <td data-label="输入 Token">{{ call.input_tokens ?? '未上报' }}</td>
              <td data-label="输出 Token">{{ call.output_tokens ?? '未上报' }}</td>
              <td data-label="总 Token">{{ call.total_tokens ?? '未上报' }}</td>
            </tr>
          </tbody>
        </table>
        <footer v-if="pages > 1" class="pagination">
          <span class="muted">第 {{ page }} / {{ pages }} 页</span>
          <div class="flex gap-2">
            <el-button :disabled="page === 1" @click="turnPage(page - 1)">上一页</el-button>
            <el-button :disabled="page === pages" @click="turnPage(page + 1)">下一页</el-button>
          </div>
        </footer>
      </template>
    </template>
  </section>
</template>

<style scoped>
.panel { font-size:.875rem }
.filters, .pagination { display:flex; flex-wrap:wrap; gap:12px 18px; align-items:center; padding:16px 20px }
.filters label { display:flex; gap:8px; align-items:center; white-space:nowrap; min-width:0 }
.filters label:first-of-type { flex:1 1 200px; max-width:380px }
select { flex:1; min-width:0; color:var(--ink); background:var(--soft); border:1px solid var(--line); border-radius:var(--control-radius); padding:6px 10px; min-height:40px; text-overflow:ellipsis }
select option { background:var(--surface) }
dl { border-top:1px solid var(--line); padding:16px 20px 10px; display:grid; grid-template-columns:1fr 1fr 1.8fr repeat(3,1fr); gap:12px }
dt, dd.muted, .note, code, time { font-size:.8125rem }
dt, .cancelled, th { color:var(--muted) }
dd:not(.muted) { margin-top:3px; font-size:1.125rem; font-weight:650 }
dd span { color:var(--muted); font-size:.875rem }
.note { padding:0 20px 16px }
.success { color:var(--success) }
.error { color:var(--danger) }
table { width:100%; table-layout:fixed; line-height:1.6 }
th, td { text-align:right; padding:12px 10px; vertical-align:top }
th { background:var(--soft); font-size:.8125rem; font-weight:550 }
:is(td, th):nth-child(-n+3) { text-align:left }
th:first-child { width:24% }
th:nth-child(2) { width:25% }
th:nth-child(3) { width:16% }
:is(td, th):first-child { padding-left:20px }
:is(td, th):last-child { padding-right:20px }
tr + tr, .pagination { border-top:1px solid var(--line) }
tbody tr:hover { background:var(--soft) }
strong, time, code { display:block }
strong { font-weight:600 }
.pagination { justify-content:space-between; padding-block:12px; font-size:.8125rem }
.page-info { display:flex; align-items:center; gap:14px; white-space:nowrap }
.pagination select { flex:none }
.el-pagination { --el-pagination-bg-color:var(--surface); --el-pagination-button-disabled-bg-color:var(--surface) }
.pagination :deep(.el-pager li.is-active) { background:var(--selection); border-radius:9px }
@media (max-width:767px), (pointer:coarse) {
  .el-pagination { --el-pagination-button-height:44px; --el-pagination-button-width:44px }
}
@media (max-width:600px) {
  .page-info, .el-pagination { width:100%; justify-content:space-between }
  .pagination :deep(.el-pager) { display:none }
  .pagination :deep(.el-pagination__jump) { order:1; margin:0 }
  .pagination :deep(.btn-next) { order:2 }
  .pagination :deep(.btn-prev), .pagination :deep(.btn-next) { padding:0 }
}
@media (max-width:1100px) {
  dl { grid-template-columns:1fr 1fr 1.6fr }
  .filters label:first-of-type { max-width:none }
  th { padding-inline:6px }
}
@media (max-width:900px) {
  table, tbody { display:block }
  thead { position:absolute; width:1px; height:1px; clip-path:inset(50%); overflow:hidden }
  tr { display:grid; grid-template-columns:repeat(3,minmax(0,1fr)); gap:8px; border-top:1px solid var(--line); padding:14px 16px }
  tr td, tr td:first-child, tr td:last-child { padding:0; text-align:left }
  td:first-child { grid-column:1 / 3 }
  td:nth-child(2) { grid-row:2; grid-column:1 / -1 }
  code::before { content:'任务 ID：'; font-family:var(--font-ui) }
  td[data-label]::before { display:block; content:attr(data-label); color:var(--muted); font-size:.75rem }
}
@media (max-width:767px), (pointer:coarse) {
  select { min-height:44px; font-size:1rem }
}
@media (max-width:767px) {
  .filters, .pagination, dl { padding:14px 16px }
  .note { padding-inline:16px }
  .filters .segmented, .filters label { width:100% }
  .filters label:first-of-type { flex-basis:100% }
  .segmented-btn { padding-inline:4px }
  dl { grid-template-columns:repeat(3,minmax(0,1fr)); column-gap:8px }
  .coverage dd span { display:block; font-size:.8125rem }
  dd:not(.muted) { font-size:1rem }
}
</style>
