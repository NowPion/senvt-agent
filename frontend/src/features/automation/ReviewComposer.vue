<script setup lang="ts">
import { computed, ref, shallowRef, watch } from 'vue';
import { useRoute, useRouter } from 'vue-router';
import { api } from '../../app/api';
import { localTime, stateNames } from '../incidents/labels';
import { batchLabels } from '../inspections/report';
import type { ReviewKind, AutomationReview } from './types';
import ReviewArticle from './ReviewArticle.vue';

const props = defineProps<{ kind: ReviewKind; source: string; saved: string }>();
const emit = defineEmits<{ generated: [review: AutomationReview] }>();
const router = useRouter();
const route = useRoute();
const choices = shallowRef<{ id: string; label: string }[]>([]);
const sourceId = ref('');
const focus = ref('');
const error = ref('');
const loading = ref(false);
const generating = ref(false);
const result = shallowRef<AutomationReview>();
const revision = ref(0);
const selected = computed(() => choices.value.find(item => item.id === sourceId.value));
let controller: AbortController;
let created: AutomationReview | undefined;

watch([() => props.kind, () => props.source, () => props.saved, revision], async ([kind, id, saved], previous, cleanup) => {
  const refresh = kind === previous[0] && id === previous[1] && saved === previous[2];
  const request = controller = new AbortController();
  cleanup(() => request.abort());
  loading.value = true;
  generating.value = false;
  error.value = '';
  result.value = undefined;
  choices.value = [];
  if (!refresh) {
    sourceId.value = id;
    focus.value = '';
  }
  try {
    if (saved) {
      const review = created?.id === saved ? created : await api.getAutomationReview(saved, request.signal);
      if (!request.signal.aborted) result.value = review;
      created = undefined;
      return;
    }
    if (kind === 'incident') {
      const cases = await api.listIncidents();
      if (request.signal.aborted) return;
      if (id && sourceId.value === id && !cases.some(item => item.id === id)) cases.unshift(await api.getIncident(id));
      if (!request.signal.aborted) choices.value = cases.map(item => ({ id: item.id,
        label: `${item.title} · ${stateNames[item.state]} · ${localTime(item.created_at)}` }));
    } else {
      const reports = await api.listInspections();
      if (!request.signal.aborted) choices.value = reports.filter(item => item.status !== 'running').map(item => ({
        id: item.id, label: `${localTime(item.created_at)} · #${item.id.slice(-6)} · ${batchLabels[item.status]} · ${item.completed}/${item.total} 项`,
      }));
    }
    if (sourceId.value && !request.signal.aborted && !selected.value) {
      sourceId.value = '';
      error.value = '原始记录不可用或巡检仍在执行，请重新选择。';
    }
  } catch (e) {
    if (!request.signal.aborted) error.value = e instanceof Error ? e.message : '读取记录失败';
  } finally {
    if (!request.signal.aborted) loading.value = false;
  }
}, { immediate: true });

async function generate() {
  if (!selected.value || generating.value || loading.value) return;
  const request = controller;
  generating.value = true;
  error.value = '';
  try {
    const review = await api.generateReview(props.kind, sourceId.value, focus.value.trim(), request.signal);
    if (request.signal.aborted) return;
    created = review;
    emit('generated', review);
    await router.push({ path: route.path, query: { reviewId: review.id, kind: review.kind } });
  } catch (e) {
    if (!request.signal.aborted) error.value = e instanceof Error ? e.message : '生成复盘失败';
  } finally {
    if (!request.signal.aborted) generating.value = false;
  }
}

</script>

<template>
  <ReviewArticle v-if="result" :review="result" />
  <section v-else class="panel">
    <div class="panel-head">
      <h2>{{ saved ? '历史复盘' : kind === 'incident' ? '选择故障事件' : '选择巡检报告' }}</h2>
      <el-button :disabled="loading || generating" @click="revision++">刷新</el-button>
    </div>
    <p v-if="loading" class="empty-state" role="status">正在读取记录…</p>
    <div v-else class="p-4 space-y-4 sm:p-5">
      <p v-if="error" class="text-[var(--danger)]" role="alert">{{ error }}</p>
      <template v-if="!saved && choices.length">
        <el-select v-model="sourceId" aria-label="复盘来源" filterable :disabled="generating" placeholder="按名称或时间选择" @change="error = ''">
          <el-option v-for="item in choices" :key="item.id" :label="item.label" :value="item.id" />
        </el-select>
        <el-input v-model="focus" type="textarea" :rows="3" maxlength="600" :disabled="generating" aria-label="复盘关注点"
          placeholder="可选，说明关注点，例如发布前后的变化、哪些证据还不足以确认恢复" />
        <p class="muted text-sm">模型会读取所选记录的脱敏摘要。生成的分析会保存到复盘历史，原始事件和任务状态保持不变。</p>
        <el-button type="primary" :disabled="!selected" :loading="generating" @click="generate">{{ generating ? '正在分析证据' : '生成复盘' }}</el-button>
      </template>
      <div v-else-if="!saved && !error" class="empty-state">
        {{ kind === 'incident' ? '暂无可复盘的事件。' : '暂无已结束的巡检。' }}
        <RouterLink class="text-[var(--accent)]" :to="kind === 'incident' ? '/workbench?mode=incidents' : '/inspections'">
          {{ kind === 'incident' ? '进入故障排查' : '进入巡检中心' }}
        </RouterLink>
      </div>
    </div>
  </section>
</template>
