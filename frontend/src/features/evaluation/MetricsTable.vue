<script setup lang="ts">
import { computed } from 'vue';
import type { EvaluationResponse, Metrics } from './types';

const props = defineProps<{ report: EvaluationResponse }>();
const groups = computed(() => [{ model: '全部模型', current: props.report.current, previous: props.report.previous }, ...props.report.models]);
const periods = ['本期', '上期'];
const percent = new Intl.NumberFormat('zh-CN', { style: 'percent', maximumFractionDigits: 1 });

function rate(n: number, total: number) {
  return total > 0 ? { value: percent.format(n / total), detail: `${n} / ${total}` } : null;
}
function metrics(m: Metrics) {
  return {
    '回答数': { value: m.answers, detail: `追问 ${m.clarifications}` },
    '综合排查证据完整完成率': rate(m.completed, m.investigations),
    '规划失败次数': m.investigations ? { value: m.planning_failures, detail: '' } : null,
    '多专家完成率': rate(m.multi_completed, m.multi_agent),
    '补查完成率': rate(m.revised_completed, m.revised),
    '工具成功率': rate(m.tool_successes, m.tool_calls),
    '历史参考命中率': rate(m.memory_hits, m.memory_enabled),
    '用户反馈': m.helpful + m.unhelpful > 0 ? { value: `有帮助 ${m.helpful}`, detail: `没解决 ${m.unhelpful}` } : null,
    '平均耗时': m.mean_duration_ms == null ? null : { value: `${m.mean_duration_ms} ms`, detail: '' },
    '已上报 Token': m.total_tokens == null || !m.metered_answers ? null : {
      value: m.total_tokens.toLocaleString('zh-CN'), detail: `${m.metered_answers} / ${m.answers} 轮`,
    },
  };
}
const columns = computed(() => groups.value.flatMap(group => [metrics(group.current), metrics(group.previous)]));
</script>

<template>
  <div class="comparison" role="region" tabindex="0" aria-label="各模型本期与上期执行统计，可横向滚动">
    <table :style="{ '--columns': columns.length }">
      <colgroup span="1" />
      <colgroup v-for="(_, index) in groups" :key="index" span="2" />
      <thead>
        <tr>
          <th rowspan="2" scope="col" class="metric">指标</th>
          <th v-for="(group, index) in groups" :key="index" colspan="2" scope="colgroup">{{ group.model }}</th>
        </tr>
        <tr>
          <th v-for="(_, index) in columns" :key="index" scope="col" :class="{ current: index % 2 === 0 }">{{ periods[index % 2] }}</th>
        </tr>
      </thead>
      <tbody>
        <tr v-for="(_, label) in columns[0]" :key="label">
          <th scope="row" class="metric">{{ label }}</th>
          <td v-for="(column, index) in columns" :key="index" :class="{ current: index % 2 === 0 }">
            <template v-if="column[label]">
              <span>{{ column[label].value }}</span>
              <small v-if="column[label].detail">{{ column[label].detail }}</small>
            </template>
            <span v-else class="muted">未观测</span>
          </td>
        </tr>
      </tbody>
    </table>
  </div>
</template>

<style scoped>
.comparison { overflow-x:auto; overscroll-behavior-x:contain; scrollbar-width:thin }
.comparison::-webkit-scrollbar { display:block; height:8px }
.comparison::-webkit-scrollbar-thumb { background:var(--line); border-radius:4px }
.comparison:focus-visible { outline-offset:-3px }
table {
  --label-width:11rem; --period-width:7rem;
  width:100%; min-width:calc(var(--label-width) + var(--columns) * var(--period-width)); table-layout:fixed;
  border-spacing:0; border-collapse:separate; text-align:right; font-size:.875rem;
}
th, td { padding:9px 14px; vertical-align:middle; overflow-wrap:anywhere; border-bottom:1px solid var(--line) }
th { font-weight:550 }
thead th { background:var(--soft) }
th[scope='colgroup'] { text-align:center; font-weight:650; border-inline-start:1px solid var(--line) }
thead tr + tr th { font-size:.8125rem; padding-block:6px }
.metric { position:sticky; left:0; text-align:left; width:var(--label-width); padding-inline-start:20px }
tbody .metric { background:var(--surface) }
.current { border-inline-start:1px solid var(--line); font-weight:640 }
thead .current { color:var(--accent) }
td:not(.current), thead tr + tr th:not(.current), small { color:var(--muted) }
small { display:block; font-size:.75rem; font-weight:450 }
.muted { font-weight:450; font-size:.8125rem }
tbody tr:hover > * { background:var(--soft) }
@media (max-width:767px) {
  table { --label-width:6.6rem; --period-width:5.6rem }
  th, td { padding:8px; font-size:.8125rem }
  .metric { padding-inline-start:12px }
}
</style>
