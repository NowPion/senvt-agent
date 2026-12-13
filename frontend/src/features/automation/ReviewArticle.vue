<script setup lang="ts">
import { computed } from 'vue';
import { localTime, stateNames } from '../incidents/labels';
import type { IncidentState } from '../incidents/types';
import { batchLabels } from '../inspections/report';
import AssistantReply from '../copilot/AssistantReply.vue';
import type { AutomationReview } from './types';

const props = defineProps<{ review: AutomationReview }>();
const state = computed(() => props.review.kind === 'incident'
  ? stateNames[props.review.state as IncidentState] : batchLabels[props.review.state as keyof typeof batchLabels]);
const original = computed(() => props.review.kind === 'incident'
  ? { path: '/workbench', query: { mode: 'incidents', incidentId: props.review.source_id } }
  : { path: '/inspections', query: { runId: props.review.source_id } });
const cited = computed(() => new Set(props.review.evidence_ids));

function download() {
  const { review } = props;
  const lines = [review.title, `${localTime(review.created_at)} · 生成时状态 ${state.value}`, '', review.summary,
    '', '分析', review.analysis, '', '待核实', ...review.unknowns, '', '后续建议', ...review.next_steps,
    '', '取证记录', ...review.evidence.map((e, i) => `${cited.value.has(i + 1) ? '引用 ' : ''}[${i + 1}] ${e.at ? localTime(e.at) : '时间未知'} ${e.text}`)];
  const link = document.createElement('a');
  link.href = URL.createObjectURL(new Blob([lines.join('\n')], { type: 'text/plain;charset=utf-8' }));
  link.download = `复盘-${review.id}.txt`;
  link.click();
  window.setTimeout(() => URL.revokeObjectURL(link.href), 1000);
}
</script>

<template>
  <article class="panel [overflow-wrap:anywhere]">
    <header class="panel-head">
      <h2>{{ review.title }}</h2>
      <div class="flex gap-3 items-center">
        <RouterLink :to="original">查看原始{{ review.kind === 'incident' ? '事件' : '报告' }}</RouterLink>
        <el-button @click="download">下载复盘</el-button>
      </div>
    </header>
    <div class="space-y-4 p-4 sm:p-5">
      <p class="muted text-sm">{{ localTime(review.created_at) }} · 生成时状态 {{ state }} · AI 分析供核对</p>
      <p class="text-base font-semibold">{{ review.summary }}</p>
      <AssistantReply :content="review.analysis" />
      <div v-for="group in [{ label: '待核实', lines: review.unknowns }, { label: '后续建议', lines: review.next_steps }]" :key="group.label">
        <template v-if="group.lines.length">
          <h3 class="font-semibold">{{ group.label }}</h3>
          <ul class="list-disc pl-5 mt-1 space-y-1"><li v-for="(line, index) in group.lines" :key="index">{{ line }}</li></ul>
        </template>
      </div>
      <h3 class="font-semibold">取证记录 <span class="muted text-sm font-normal">引用 {{ cited.size }} / {{ review.evidence.length }}</span></h3>
      <ol class="max-h-96 overflow-y-auto text-sm" tabindex="0" aria-label="复盘证据">
        <li v-for="(entry, index) in review.evidence" :key="index" class="border-t border-[var(--line)] py-3">
          <div class="flex items-center gap-2 text-xs mb-1">
            <span class="font-semibold">#{{ index + 1 }}</span>
            <time v-if="entry.at" class="muted" :datetime="entry.at">{{ localTime(entry.at) }}</time>
            <span v-else class="muted">时间未知</span>
            <strong v-if="cited.has(index + 1)" class="text-[var(--accent)]">已引用</strong>
          </div>
          <p class="whitespace-pre-wrap">{{ entry.text }}</p>
        </li>
      </ol>
    </div>
  </article>
</template>
