<script setup lang="ts">
import { computed, onMounted, ref, shallowRef, watch } from 'vue';
import { api } from '../../app/api';
import { localTime } from '../../shared/time';
import AssistantReply from '../copilot/AssistantReply.vue';
import type { DailyFacts, DailyIndex, DailyReport } from './types';

const timezone = ref(Intl.DateTimeFormat().resolvedOptions().timeZone || 'Asia/Shanghai');
const zones = [...new Set([timezone.value, 'Asia/Shanghai', 'UTC', ...(Intl.supportedValuesOf?.('timeZone') ?? [])])];
const day = ref(new Intl.DateTimeFormat('sv-SE', { timeZone: timezone.value }).format(new Date()));
const saved = ref('');
const facts = shallowRef<DailyFacts>();
const report = shallowRef<DailyReport>();
const history = shallowRef<DailyIndex[]>([]);
const loading = ref(false);
const generating = ref(false);
const error = ref('');
const historyError = ref('');
const reload = ref(0);
const clock = computed(() => new Intl.DateTimeFormat('zh-CN', {
  timeZone: facts.value?.timezone || timezone.value, month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit', hourCycle: 'h23',
}));
const at = (value: string | null) => value ? clock.value.format(new Date(value)) : '时间未知';
const cited = computed(() => new Set(report.value?.result.evidence_ids));
let request: AbortController;
let historyVersion = 0;

async function loadHistory() {
  const version = ++historyVersion;
  historyError.value = '';
  try {
    const items = await api.listDailyReports();
    if (version === historyVersion) history.value = items;
  } catch (e) {
    if (version === historyVersion) historyError.value = e instanceof Error ? e.message : '读取历史日报失败';
  }
}
onMounted(loadHistory);

watch([day, timezone, saved, reload], async ([date, zone, id], _, cleanup) => {
  const current = request = new AbortController();
  cleanup(() => current.abort());
  error.value = '';
  loading.value = generating.value = false;
  facts.value = report.value = undefined;
  if (!id && !date) return;
  loading.value = true;
  try {
    if (id) {
      const data = await api.getDailyReport(id, current.signal);
      if (current.signal.aborted) return;
      report.value = data;
      facts.value = data.facts;
    } else {
      const data = await api.dailyFacts({ day: date, timezone: zone }, current.signal);
      if (!current.signal.aborted) facts.value = data;
    }
  } catch (e) {
    if (!current.signal.aborted) error.value = e instanceof Error ? e.message : '读取当天记录失败';
  } finally {
    if (!current.signal.aborted) loading.value = false;
  }
}, { immediate: true });

async function generate() {
  if (!facts.value?.evidence.length || generating.value || saved.value) return;
  const current = request;
  error.value = '';
  generating.value = true;
  try {
    const data = await api.generateDaily({ day: facts.value.day, timezone: facts.value.timezone }, current.signal);
    if (current.signal.aborted) return;
    historyVersion++;
    history.value = [data, ...history.value.slice(0, 49)];
    report.value = data;
    facts.value = data.facts;
  } catch (e) {
    if (!current.signal.aborted) error.value = e instanceof Error ? e.message : '未能生成日报';
  } finally {
    if (!current.signal.aborted) generating.value = false;
  }
}

function download() {
  const data = facts.value;
  if (!data) return;
  const analysis = report.value?.result;
  const lines = [`${data.day} 运维日报 · ${data.timezone} · 截至 ${at(data.as_of)}`,
    Object.entries(data.totals).map(([name, total]) => `${name} ${total}`).join('　'), ...data.gaps];
  if (analysis) lines.push('', 'AI 研判', analysis.summary, analysis.analysis, '待核实', ...analysis.unknowns, '后续建议', ...analysis.next_steps);
  lines.push('', '证据', ...data.evidence.map((item, i) => `${cited.value.has(i + 1) ? '引用 ' : ''}[${i + 1}] ${at(item.at)} ${item.text}`));
  const link = document.createElement('a');
  link.href = URL.createObjectURL(new Blob([lines.join('\n')], { type: 'text/plain;charset=utf-8' }));
  link.download = `运维日报-${data.day}.txt`;
  link.click();
  window.setTimeout(() => URL.revokeObjectURL(link.href), 1000);
}
</script>

<template>
  <section class="panel [overflow-wrap:anywhere]">
    <div class="panel-head">
      <h2>{{ saved ? '历史日报' : '当日值班记录' }}</h2>
      <el-button :disabled="generating" :loading="loading" @click="reload++; loadHistory()">刷新</el-button>
    </div>
    <div class="p-4 sm:p-5 space-y-4">
      <div v-if="!saved" class="controls">
        <label>日报日期<input v-model="day" type="date" :disabled="generating" /></label>
        <label>统计时区<select v-model="timezone" :disabled="generating"><option v-for="zone in zones" :key="zone">{{ zone }}</option></select></label>
      </div>
      <select v-if="history.length" v-model="saved" aria-label="历史日报" :disabled="generating">
        <option value="">按日期查看 · 最新留存记录</option>
        <option v-for="item in history" :key="item.id" :value="item.id">{{ item.day }} · {{ item.timezone }} · 生成于 {{ localTime(item.created_at) }}</option>
      </select>
      <p v-if="historyError" class="text-[var(--danger)]" role="alert">{{ historyError }}</p>
      <p v-if="error" class="text-[var(--danger)]" role="alert">{{ error }}</p>
      <p v-if="loading" class="muted" role="status">正在读取值班记录…</p>
      <template v-if="facts">
        <p class="text-sm muted">{{ facts.day }} · {{ facts.timezone }} · 截至 {{ at(facts.as_of) }}。任务按创建时间统计，未恢复包含跨日事件。仅统计仍保留的记录。</p>
        <dl><div v-for="(total, label) in facts.totals" :key="label"><dt>{{ label }}</dt><dd>{{ total }}</dd></div></dl>
        <ul v-if="facts.gaps.length" class="text-sm text-[var(--warning)] space-y-1"><li v-for="gap in facts.gaps" :key="gap">{{ gap }}</li></ul>
        <p v-if="!saved" class="muted text-sm">生成时会重新汇总并向模型发送脱敏记录。结果和当时的证据会一起保存。</p>
        <div class="flex flex-wrap items-center gap-2">
          <el-button v-if="!saved" type="primary" :loading="generating" :disabled="!facts.evidence.length" @click="generate">生成 AI 日报</el-button>
          <el-button @click="download">{{ report ? '下载日报' : '下载值班记录' }}</el-button>
        </div>
        <article v-if="report" class="space-y-3">
          <h3 class="font-semibold">AI 研判 · {{ localTime(report.created_at) }} 已保存</h3>
          <strong>{{ report.result.summary }}</strong>
          <AssistantReply :content="report.result.analysis" />
          <p v-for="line in report.result.unknowns" :key="line">待核实　{{ line }}</p>
          <p v-for="line in report.result.next_steps" :key="line">建议　{{ line }}</p>
        </article>
        <h3 class="font-semibold">当日证据 · {{ facts.evidence.length }} 条</h3>
        <ol class="text-sm">
          <li v-for="(item, i) in facts.evidence" :key="i" class="border-t border-[var(--line)] py-3">
            <div class="muted text-xs mb-1">#{{ i + 1 }}　{{ at(item.at) }}　<strong v-if="cited.has(i + 1)" class="text-[var(--accent)]">已引用</strong></div>
            {{ item.text }}
          </li>
        </ol>
        <p v-if="!facts.evidence.length" class="muted">所选日期没有留存的记录。</p>
      </template>
    </div>
  </section>
</template>

<style scoped>
.controls, dl { display:grid; grid-template-columns:repeat(auto-fit,minmax(min(185px,100%),1fr)); gap:12px }
label, dt { font-size:.8125rem; color:var(--muted); min-width:0 }
select, input { display:block; width:100%; min-width:0; min-height:44px; margin-top:5px; border-radius:var(--control-radius); padding:8px 10px; background:var(--soft); color:var(--ink); font-size:.875rem }
dl { grid-template-columns:repeat(auto-fit,minmax(92px,1fr)); padding-block:14px; border-block:1px solid var(--line) }
dd { font-size:1.375rem; font-weight:600; font-variant-numeric:tabular-nums }
</style>
