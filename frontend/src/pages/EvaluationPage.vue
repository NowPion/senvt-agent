<script setup lang="ts">
import { onBeforeUnmount, ref, shallowRef } from 'vue';
import { api } from '../app/api';
import MetricsTable from '../features/evaluation/MetricsTable.vue';
import type { EvaluationDays, EvaluationResponse } from '../features/evaluation/types';
import AppIcon from '../shared/AppIcon.vue';
import { localTime } from '../shared/time';

const ranges = [7, 30] as const;
const reasons = { unhelpful: '用户反馈没解决', tool_failed: '工具失败', incomplete: '排查未完成' };
const days = ref<EvaluationDays>(7);
const report = shallowRef<EvaluationResponse>();
const loading = ref(false);
const error = ref('');
let controller: AbortController | undefined;

async function load(range: EvaluationDays) {
  if (range === days.value && loading.value) return;
  controller?.abort();
  const request = controller = new AbortController();
  days.value = range;
  loading.value = true;
  report.value = undefined;
  error.value = '';
  try {
    const result = await api.getEvaluation(range, request.signal);
    if (request.signal.aborted) return;
    if (result.days !== range) throw new Error('返回的统计时段不匹配');
    report.value = result;
  } catch (reason) {
    if (!request.signal.aborted) error.value = reason instanceof Error ? reason.message : '请检查网络连接';
  } finally {
    if (!request.signal.aborted) loading.value = false;
  }
}
void load(days.value);
onBeforeUnmount(() => controller?.abort());
</script>

<template>
  <div class="evaluation">
    <header class="page-head">
      <div>
        <div class="flex flex-wrap items-center gap-3">
          <h1>Agent 评估</h1>
          <RouterLink class="review" to="/models?tab=calls"><AppIcon name="history" />调用记录</RouterLink>
        </div>
        <p>运维助手最近 {{ days }} 天与此前 {{ days }} 天对比<span v-if="report">，截至 <time :datetime="report.as_of">{{ localTime(report.as_of) }}</time></span></p>
      </div>
      <div class="flex flex-wrap items-center">
        <div class="segmented" role="group" aria-label="统计时段">
          <button v-for="range in ranges" :key="range" type="button" class="segmented-btn" :class="{ 'is-active': range === days }"
            :aria-label="`最近 ${range} 天`" :aria-pressed="range === days" @click="range !== days && load(range)">最近 {{ range }} 天</button>
        </div>
        <button type="button" class="refresh" :disabled="loading" aria-label="刷新评估数据" @click="load(days)"><AppIcon name="refresh" />刷新</button>
      </div>
    </header>

    <div v-if="loading" class="panel empty-state" role="status">正在加载最近 {{ days }} 天的评估数据…</div>
    <div v-else-if="error" class="panel empty-state" role="alert">
      <p class="error">评估数据加载失败，{{ error }}</p>
      <button type="button" class="retry" aria-label="重试评估数据" @click="load(days)">重试</button>
    </div>
    <template v-else-if="report">
      <section v-if="!report.current.answers && !report.previous.answers" class="panel empty-state" role="status">
        <h2>暂无可评估的回答</h2>
        <p>仅统计升级后的新回复。可更换统计时段，或在运维助手中发起对话。</p>
        <RouterLink :to="{ path: '/workbench', query: { mode: 'copilot' } }">打开运维助手</RouterLink>
      </section>
      <template v-else>
        <section class="panel" aria-labelledby="metrics-title">
          <header class="panel-head">
            <h2 id="metrics-title">模型对比</h2>
            <span class="muted text-sm">本期为最近 {{ days }} 天，上期为此前 {{ days }} 天</span>
          </header>
          <MetricsTable :report="report" />
          <div class="notes muted">
            <p>执行统计不能推断回答准确率。判断回答是否符合事实，需要离线标注评测。</p>
            <p>Token 仅累计供应商明确上报的用量，下方为上报轮数 / 回答数。实际计费以供应商账单为准。</p>
            <details>
              <summary>统计范围与分母</summary>
              <p>仅统计升级后的新回答，含追问，排除暂停、取消、本机项目分析和单独的审批回复。</p>
              <p>三类完成率分别以综合排查、多专家排查和发生补查的轮数为分母。需要用户补充信息的追问不计入分母。工具按调用次数统计。</p>
              <p>模型不可用或未生成有效计划，计入规划失败和未完成的综合排查。升级前的追问不追溯重算。</p>
              <p>历史参考命中率按开启参考的轮数计算，命中表示该轮有引用。反馈只统计用户明确选择的结果，不写入记忆。</p>
            </details>
          </div>
        </section>
        <section class="panel issues" aria-labelledby="issues-title">
          <header class="panel-head">
            <h2 id="issues-title">异常案例</h2>
            <span class="muted text-sm">本期最多显示最近 20 条</span>
          </header>
          <p v-if="!report.issues.length" class="empty-state">本期暂无异常案例</p>
          <ul v-else>
            <li v-for="issue in report.issues" :key="`${issue.session_id}:${issue.message_id}`">
              <RouterLink :to="{ path: '/workbench', query: { mode: 'copilot', sessionId: issue.session_id, messageId: issue.message_id } }">
                <span class="context">
                  <strong>{{ issue.model }}</strong>
                  <span class="muted">{{ issue.mode === 'investigate' ? '综合排查' : '普通对话' }}</span>
                  <time class="muted" :datetime="issue.created_at">{{ localTime(issue.created_at) }}</time>
                </span>
                <span class="reasons">{{ issue.reasons.map(reason => reasons[reason]).join('、') }}</span>
                <span class="review">回看回复<AppIcon name="right" /></span>
              </RouterLink>
            </li>
          </ul>
        </section>
      </template>
    </template>
  </div>
</template>

<style scoped>
.evaluation { overflow-wrap:anywhere }
.refresh, .review { display:inline-flex; align-items:center; gap:6px; white-space:nowrap; font-size:.875rem; font-weight:550 }
.refresh { min-height:42px; padding:8px 14px; background:var(--surface); box-shadow:var(--panel-shadow); border-radius:var(--control-radius) }
.refresh:disabled { opacity:.6 }
.error { color:var(--danger) }
.retry, .empty-state a, .review, summary { color:var(--accent) }
.retry, .empty-state a, summary { display:inline-flex; align-items:center; min-height:32px }
summary { display:list-item; width:fit-content; align-content:center }
.empty-state h2 { font-size:1.0625rem; font-weight:640; margin-bottom:6px }
.notes { padding:12px 20px; font-size:.8125rem; line-height:1.65 }
.notes p + p { margin-top:3px }
.issues { margin-top:16px }
.issues li + li { border-top:1px solid var(--line) }
.issues a { display:grid; grid-template-columns:minmax(0, 1fr) minmax(0, 1fr) auto; align-items:center; gap:6px 20px; padding:13px 20px; font-size:.875rem }
.issues a:hover { background:var(--soft) }
.issues a:focus-visible { outline-offset:-3px }
.issues li:last-child a { border-radius:0 0 var(--panel-radius) var(--panel-radius) }
.context { display:flex; flex-wrap:wrap; gap:2px 10px; align-items:baseline }
.context strong { font-weight:600 }
.context .muted { font-size:.8125rem }
.reasons { color:var(--warning) }
@media (max-width:767px) {
  .page-head > .flex { width:100%; flex-wrap:nowrap }
  .page-head .review { min-height:44px }
  .page-head .segmented { width:auto; flex:1 }
  .segmented-btn { padding-inline:7px }
  .refresh { padding-inline:10px }
  .refresh, .retry, .empty-state a, summary { min-height:44px }
  .notes, .issues a { padding:12px 16px }
  .issues a { grid-template-columns:minmax(0,1fr) auto; column-gap:12px }
  .review { grid-column:2; grid-row:1 / 3 }
}
</style>
