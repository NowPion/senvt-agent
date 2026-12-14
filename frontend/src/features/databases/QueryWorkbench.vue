<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, shallowRef, watch } from 'vue';
import { api } from '../../app/api';
import { collection, operators, toCSV, type Pattern, type QueryPage, type TableInfo, type TableSelection } from './queries';

const props = defineProps<{ id: string }>();
const tables = shallowRef<TableSelection[]>([]);
const term = ref('');
const moreTables = ref(false);
const selected = ref('');
const table = computed(() => selected.value !== '' ? tables.value[Number(selected.value)] : undefined);
const schema = shallowRef<TableInfo>();
const available = computed(() => schema.value?.columns.filter(col => !col.restricted).map(col => col.name) ?? []);
const columns = ref<string[]>([]);
const filter = ref('');
const op = ref<keyof typeof operators>('eq');
const value = ref('');
const order = ref('');
const descending = ref(false);
const pageSize = ref(25);
const offset = ref(0);
const result = shallowRef<QueryPage>();
const busy = ref('');
const error = ref('');
const notice = ref('');
const needsValue = computed(() => !!filter.value && !['null', 'not_null'].includes(op.value));
const valid = computed(() => !!schema.value && columns.value.length > 0 && columns.value.length <= 20 && (!needsValue.value || value.value !== ''));
const saved = [collection(props.id, true), collection(props.id, false)];
const patterns = shallowRef(saved.map(source => source.load()));
let request: AbortController | undefined;
onBeforeUnmount(() => request?.abort());

async function load(title: string, action: (signal: AbortSignal) => Promise<void>) {
  request?.abort();
  const controller = request = new AbortController();
  busy.value = title;
  error.value = notice.value = '';
  try {
    await action(controller.signal);
  } catch (e) {
    if (!controller.signal.aborted) error.value = e instanceof Error ? e.message : '读取失败，请重试';
  } finally {
    if (!controller.signal.aborted) busy.value = '';
  }
}

function reset() {
  result.value = schema.value = undefined;
  offset.value = 0;
  columns.value = [];
  order.value = filter.value = value.value = '';
  op.value = 'eq';
  descending.value = false;
}
function list() {
  selected.value = '';
  tables.value = [];
  moreTables.value = false;
  reset();
  return load('查表', async signal => {
    const data = await api.databaseTables(props.id, term.value.trim(), signal);
    if (signal.aborted) return;
    tables.value = data.tables;
    moreTables.value = data.more;
  });
}
onMounted(list);

async function describe(pattern?: Pattern) {
  reset();
  const target = table.value;
  if (!target) return;
  await load('字段', async signal => {
    const data = await api.databaseSchema(props.id, target, signal);
    if (signal.aborted) return;
    schema.value = data;
    const names = available.value;
    if (!pattern) {
      columns.value = names.slice(0, 8);
      return;
    }
    const fields = [...pattern.columns, pattern.order, pattern.field];
    if (fields.some(name => name && !names.includes(name))) {
      error.value = '表结构已变更，请重新选择字段。';
      return;
    }
    columns.value = [...pattern.columns];
    order.value = pattern.order ?? '';
    descending.value = pattern.descending;
    filter.value = pattern.field;
    op.value = pattern.op;
    notice.value = needsValue.value ? '已载入查询结构，请重新输入筛选值。' : '已载入查询结构，请核对后执行。';
  });
}
function usePattern(pattern: Pattern) {
  let index = tables.value.findIndex(t => t.schema_name === pattern.schema_name && t.table === pattern.table);
  if (index < 0) {
    index = tables.value.length;
    tables.value = [...tables.value, { schema_name: pattern.schema_name, table: pattern.table }];
  }
  selected.value = String(index);
  void describe(pattern);
}
function remember(index: number, clear = false) {
  let next: Pattern[] = [];
  if (!clear && table.value) {
    const item = { ...table.value, columns: [...columns.value], order: order.value || null,
      descending: descending.value, field: filter.value, op: op.value };
    const key = JSON.stringify(item);
    next = [item, ...patterns.value[index].filter(other => JSON.stringify(other) !== key)].slice(0, 12);
  }
  patterns.value = patterns.value.map((items, i) => i === index ? next : items);
  if (!saved[index].store(next)) notice.value = '浏览器存储不可用，变更只在本次打开期间有效。';
  else if (!index && !clear) notice.value = '已收藏查询结构，未保存筛选值。';
}
watch([filter, op], () => { value.value = ''; }, { flush: 'sync' });
watch([columns, filter, op, value, order, descending, pageSize], () => {
  result.value = undefined;
  offset.value = 0;
  error.value = notice.value = '';
}, { flush: 'sync' });
function run(explain = false, start = 0) {
  if (!table.value || !valid.value || busy.value) return;
  result.value = undefined;
  const query = { ...table.value, columns: columns.value, order: order.value || null, descending: descending.value,
    condition: filter.value ? { field: filter.value, op: op.value, value: value.value } : null,
    limit: pageSize.value, offset: start, explain };
  return load(explain ? '计划' : '查询', async signal => {
    const data = await api.queryDatabase(props.id, query, signal);
    if (signal.aborted) return;
    result.value = data;
    offset.value = start;
    if (!explain) remember(1);
  });
}
function download() {
  if (!result.value) return;
  const url = URL.createObjectURL(new Blob(['\uFEFF', toCSV(columns.value, result.value.rows)], { type: 'text/csv;charset=utf-8' }));
  const link = document.createElement('a');
  link.href = url;
  link.download = `${table.value?.table}-${offset.value + 1}.csv`;
  link.click();
  window.setTimeout(() => URL.revokeObjectURL(url), 1000);
}
</script>

<template>
  <section class="query space-y-4 p-4" aria-label="只读查询工作台">
    <h3 class="font-semibold">只读查询</h3>
    <p class="muted text-sm">仅访问当前库的普通表。请使用最小权限账号，核对字段后再查询。历史和收藏仅保存结构。</p>
    <fieldset :disabled="!!busy" class="min-w-0 space-y-4">
      <div v-for="(items, group) in patterns" :key="group" v-show="items.length" class="row">
        <select :aria-label="group ? '历史查询' : '常用查询'" value="" @change="(e) => { const input = e.target as HTMLSelectElement; usePattern(items[Number(input.value)]); input.value = ''; }">
          <option value="" disabled>{{ group ? '历史查询' : '常用查询' }} · {{ items.length }}</option>
          <option v-for="(item, i) in items" :key="i" :value="i">{{ item.schema_name }}.{{ item.table }} · {{ item.columns.join(', ') }} {{ item.field ? `${item.field} ${operators[item.op]}` : '' }} {{ item.order ? `${item.order} ${item.descending ? '降序' : '升序'}` : '' }}</option>
        </select>
        <el-button @click="remember(group, true)">清空{{ group ? '历史' : '收藏' }}</el-button>
      </div>
      <form class="row" @submit.prevent="list">
        <input v-model="term" type="search" maxlength="80" aria-label="搜索数据表" placeholder="按库表名筛选" />
        <el-button native-type="submit">查找表</el-button>
      </form>
      <select v-model="selected" aria-label="数据表" @change="describe()">
        <option value="" disabled>{{ !tables.length && !busy && !error ? '没有可读取的表' : `选择数据表 · ${tables.length}` }}</option>
        <option v-for="(item, index) in tables" :key="index" :value="String(index)">{{ item.schema_name }}.{{ item.table }}</option>
      </select>
      <p v-if="moreTables" class="muted text-sm">仅展示前 200 张表，请缩小查询范围。</p>
      <template v-if="schema">
        <div class="flex flex-wrap gap-3 items-center">
          <strong>字段 · {{ columns.length }} / 20</strong>
          <el-button text @click="columns = []">清空选择</el-button>
          <el-button text @click="columns = available.slice(0,20)">选前 20 列</el-button>
        </div>
        <div class="fields">
          <label v-for="col in schema.columns" :key="col.name">
            <input v-model="columns" type="checkbox" :value="col.name" :aria-label="`选择字段 ${col.name}`"
              :disabled="col.restricted || (columns.length >= 20 && !columns.includes(col.name))" />
            <span>{{ col.name }}<small class="block muted">{{ col.type }}{{ col.restricted ? ' · 受限' : schema.primary_key.includes(col.name) ? ' · 主键' : '' }}</small></span>
          </label>
        </div>
        <details><summary>索引 · {{ schema.indexes.length }}</summary>
          <p v-for="index in schema.indexes" :key="index.name">{{ index.name }} · {{ index.unique ? '唯一' : '普通' }} · {{ index.columns.join(', ') }}</p>
        </details>
        <div class="row">
          <select v-model="filter" aria-label="筛选列"><option value="">不筛选</option><option v-for="name in available" :key="name">{{ name }}</option></select>
          <select v-if="filter" v-model="op" aria-label="筛选条件"><option v-for="(name, key) in operators" :key="key" :value="key">{{ name }}</option></select>
          <input v-if="needsValue" v-model="value" aria-label="筛选值" maxlength="200" placeholder="筛选值" autocomplete="off" />
        </div>
        <div class="row">
          <select v-model="order" aria-label="排序列"><option value="">默认按主键或首列排序</option><option v-for="name in available" :key="name">{{ name }}</option></select>
          <select v-model="descending" aria-label="排序方向"><option :value="false">升序</option><option :value="true">降序</option></select>
          <select v-model.number="pageSize" aria-label="每页行数"><option v-for="size in [10,25,50,100]" :key="size" :value="size">每页 {{ size }} 行</option></select>
        </div>
        <p v-if="!schema.primary_key.length" class="muted text-sm">该表没有主键，同值记录的分页顺序可能变化。</p>
        <div class="row">
          <el-button type="primary" :disabled="!valid" @click="run()">执行只读查询</el-button>
          <el-button :disabled="!valid" @click="run(true)">执行计划</el-button>
          <el-button :disabled="!columns.length" @click="remember(0)">收藏查询</el-button>
        </div>
      </template>
    </fieldset>
    <p v-if="busy || notice" role="status" class="muted text-sm">{{ busy ? `正在读取${busy}…` : notice }}</p>
    <p v-if="error" role="alert" class="text-[var(--danger)]">{{ error }}</p>
    <template v-if="result">
      <details><summary>查看参数化 SQL</summary><pre class="code-panel">{{ result.statement }}</pre></details>
      <ul v-if="result.plan.length"><li v-for="(line, i) in result.plan" :key="i">{{ line }}</li></ul>
      <template v-else>
        <div class="row">
          <span role="status">第 {{ offset / pageSize + 1 }} 页 · {{ result.rows.length }} 行</span>
          <el-button :disabled="!!busy || !offset" @click="run(false, offset - pageSize)">上一页</el-button>
          <el-button :disabled="!!busy || !result.more || offset + pageSize > 10000" @click="run(false, offset + pageSize)">下一页</el-button>
          <el-button :disabled="!!busy || !result.rows.length" @click="download">导出本页 CSV</el-button>
        </div>
        <p v-if="result.truncated" class="text-[var(--warning)]">部分值已截取前 512 个字符，导出内容与页面一致。</p>
        <div v-if="result.rows.length" class="overflow-auto max-h-96" tabindex="0" aria-label="查询结果">
          <table><thead><tr><th v-for="name in columns" :key="name">{{ name }}</th></tr></thead>
            <tbody><tr v-for="(row, i) in result.rows" :key="i"><td v-for="(cell, j) in row" :key="j"><i v-if="cell === null" class="muted">NULL</i><template v-else>{{ cell }}</template></td></tr></tbody>
          </table>
        </div>
        <p v-else class="muted">没有匹配的记录。</p>
      </template>
    </template>
  </section>
</template>

<style scoped>
.query { border-top:1px solid var(--line); min-width:0; font-size:.875rem; overflow-wrap:anywhere }
.row { display:flex; align-items:center; flex-wrap:wrap; gap:8px }
.row :deep(.el-button) { margin-left:0 }
select, input:not([type="checkbox"]) { width:100%; min-width:0; flex:1 1 116px; min-height:42px; border-radius:var(--control-radius); background:var(--soft); padding:8px 10px; color:var(--ink) }
.fields { display:grid; grid-template-columns:repeat(auto-fit,minmax(min(168px,100%),1fr)); max-height:220px; overflow:auto; gap:6px }
.fields label { display:flex; gap:9px; align-items:center; min-height:46px; padding:6px; border-radius:10px; background:var(--soft) }
.fields input { accent-color:var(--accent); width:17px; height:17px; flex:none }
summary { color:var(--accent); cursor:pointer; padding:6px 0 }
table { width:100%; text-align:left; font-variant-numeric:tabular-nums }
th, td { padding:10px; border-bottom:1px solid var(--line); max-width:420px; min-width:92px; white-space:pre-wrap }
th { position:sticky; top:0; background:var(--soft) }
</style>
