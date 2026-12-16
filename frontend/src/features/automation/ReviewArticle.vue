<script setup lang="ts">
import { computed, reactive, ref, shallowRef, watch } from 'vue';
import { api } from '../../app/api';
import type { ReviewCaseStatus } from '../copilot/types';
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

const showCase = computed(() => props.review.kind === 'incident' && props.review.state === 'Resolved');
const caseStatus = shallowRef<ReviewCaseStatus>();
const entry = computed(() => caseStatus.value?.entry);
const draft = reactive({ topic: '', detail: '', confirmed: false });
const confirming = ref(false);
const failure = ref('');
type CaseAction = 'load' | 'adopt' | 'withdraw';
const pending = ref<CaseAction>();
let controller: AbortController;

function validLine(value: string, limit: number) {
  const length = value.trim().length;
  return length >= 2 && length <= limit && !/[\r\n\u2028\u2029]/.test(value);
}
const canAdopt = computed(() => caseStatus.value?.eligible && !entry.value && draft.confirmed
  && validLine(draft.topic, 48) && validLine(draft.detail, 240));
watch([() => draft.topic, () => draft.detail], () => {
  draft.confirmed = false;
  failure.value = '';
});

function resetDraft() {
  draft.topic = draft.detail = '';
  draft.confirmed = confirming.value = false;
}

watch([showCase, () => props.review.id, () => props.review.source_id], ([enabled], _, cleanup) => {
  caseStatus.value = pending.value = undefined;
  failure.value = '';
  resetDraft();
  if (!enabled) return;
  const current = controller = new AbortController();
  cleanup(() => current.abort());
  void updateCase('load');
}, { immediate: true });

async function updateCase(action: CaseAction) {
  if (!showCase.value || pending.value || (action === 'adopt' && !canAdopt.value)) return;
  const { signal } = controller;
  const { id } = props.review;
  pending.value = action;
  failure.value = '';
  try {
    if (action === 'withdraw') {
      if (!confirming.value || !entry.value) return;
      await api.withdrawReviewCase(id, entry.value.id, signal);
      if (signal.aborted) return;
      // A 204 removes the old entry but says nothing about current eligibility.
      caseStatus.value = undefined;
      confirming.value = false;
      pending.value = 'load';
    }
    const status = action === 'adopt'
      ? await api.adoptReviewCase(id, { topic: draft.topic.trim(), detail: draft.detail.trim(), confirmed: true }, signal)
      : await api.getReviewCase(id, signal);
    if (signal.aborted) return;
    caseStatus.value = status;
    resetDraft();
  } catch (error) {
    if (!signal.aborted) failure.value = error instanceof Error ? error.message : '请求失败，请重试。';
  } finally {
    if (!signal.aborted) pending.value = undefined;
  }
}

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
      <section v-if="showCase" class="space-y-3 border-t border-[var(--line)] pt-4 text-sm" aria-label="复盘经验" :aria-busy="!!pending">
        <div class="flex flex-wrap items-baseline justify-between gap-2">
          <h3 class="text-base font-semibold">复盘经验</h3>
          <span v-if="caseStatus?.target_label" class="muted">目标 · {{ caseStatus.target_label }}</span>
        </div>
        <p class="muted text-xs leading-relaxed">
          采纳的经验仅作历史参考，非实时证据。助手的记忆开关在「回答偏好」中，默认关闭。
        </p>
        <p v-if="failure" role="alert" class="text-[var(--danger)]">{{ failure }}</p>
        <p v-if="pending === 'load'" role="status" class="muted">正在读取采纳状态…</p>
        <el-button v-else-if="!caseStatus" aria-label="重试读取采纳状态" @click="updateCase('load')">重试</el-button>
        <template v-else>
          <p v-if="!caseStatus.eligible" role="status" class="text-[var(--warning)]">
            {{ entry ? '经验已失效' : '暂不可采纳' }}<template v-if="caseStatus.reason"> · {{ caseStatus.reason }}</template>
          </p>
          <div v-if="entry" class="space-y-2">
            <div class="flex flex-wrap items-baseline gap-2">
              <strong>{{ entry.topic }}</strong>
              <span v-if="caseStatus.eligible" role="status" class="text-[var(--success)]">已采纳</span>
              <time class="muted text-xs" :datetime="entry.updated_at">{{ localTime(entry.updated_at) }}</time>
            </div>
            <p>{{ entry.detail }}</p>
            <div v-if="confirming" class="flex flex-wrap items-center gap-2">
              <span>确认撤回这条复盘经验？</span>
              <el-button :disabled="!!pending" @click="confirming = false; failure = ''">取消</el-button>
              <el-button type="danger" :loading="pending === 'withdraw'" @click="updateCase('withdraw')">确认撤回</el-button>
            </div>
            <el-button v-else type="danger" link @click="confirming = true">撤回采纳</el-button>
          </div>
          <form v-else-if="caseStatus.eligible" autocomplete="off" class="space-y-3" @submit.prevent="updateCase('adopt')">
            <p class="muted">请手动填写已核实的非敏感经验，不要复制 AI 原文、日志或证据。</p>
            <div class="grid gap-3 md:grid-cols-[minmax(0,1fr)_minmax(0,2fr)]">
              <div class="space-y-1">
                <label for="review-topic">主题（2–48 字）</label>
                <el-input id="review-topic" v-model="draft.topic" aria-label="经验主题" maxlength="48" show-word-limit :disabled="!!pending" />
              </div>
              <div class="space-y-1">
                <label for="review-detail">经验说明（单行，2–240 字）</label>
                <el-input id="review-detail" v-model="draft.detail" aria-label="经验说明" maxlength="240" show-word-limit :disabled="!!pending" />
              </div>
            </div>
            <div class="flex flex-wrap items-center justify-between gap-3">
              <label class="flex items-center gap-2">
                <input v-model="draft.confirmed" type="checkbox" :disabled="!!pending" />我已核实这条经验，确认不含敏感信息
              </label>
              <el-button type="primary" native-type="submit" :disabled="!canAdopt || !!pending" :loading="pending === 'adopt'">确认采纳</el-button>
            </div>
          </form>
        </template>
      </section>
    </div>
  </article>
</template>
