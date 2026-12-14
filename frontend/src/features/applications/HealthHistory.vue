<script setup lang="ts">
import { computed, ref, shallowRef, watch } from 'vue';
import { api } from '../../app/api';
import type { AppHealthHistory, AppHealthSample } from './types';

const props = defineProps<{ appId: string; activeVersion: number; refreshKey: number; disabled?: boolean }>();
const history = shallowRef<AppHealthHistory>();
const error = ref('');
const refresh = ref(0);
const showAll = ref(false);

watch([() => props.appId, () => props.activeVersion, () => props.refreshKey, refresh], async ([id], _, onCleanup) => {
  const controller = new AbortController();
  onCleanup(() => controller.abort());
  showAll.value = false;
  history.value = undefined;
  error.value = '';
  try {
    const result = await api.getAppHealthHistory(id, controller.signal);
    if (controller.signal.aborted) return;
    if (result.app_id !== id) throw new Error('巡检记录与当前应用不符，请刷新');
    history.value = result;
  } catch (reason) {
    if (!controller.signal.aborted) error.value = reason instanceof Error ? reason.message : '请求失败';
  }
}, { immediate: true });

function previous(sample: AppHealthSample) {
  const changed = history.value?.settings_changed_at;
  return props.disabled || !!changed && Date.parse(sample.checked_at) < Date.parse(changed);
}

const summary = computed(() => {
  if (!history.value?.samples.length) return;
  const { samples, window_start, window_end } = history.value;
  const failures = samples.filter((s) => s.healthy === false);
  const current = samples.filter(sample => !previous(sample) && sample.healthy !== null);
  const successes = current.reduce((count, sample) => count + Number(sample.healthy), 0);
  const elapsed = current.reduce((sum, sample) => sum + sample.elapsed_ms, 0);
  return {
    latest: samples[0], oldest: samples[samples.length - 1],
    hours: (Date.parse(window_end) - Date.parse(window_start)) / 3_600_000,
    successes, failures, count: current.length,
    rate: current.length ? Math.round(successes / current.length * 1000) / 10 : null,
    average: current.length ? Math.round(elapsed / current.length) : null,
  };
});

const date = new Intl.DateTimeFormat('zh-CN', {
  month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit', second: '2-digit', hour12: false,
});
const time = (value: string) => date.format(new Date(value));
const version = (sample: AppHealthSample) => sample.version ? `v${sample.version}` : '未发布';
const verdict = (sample: AppHealthSample) => sample.healthy === null ? '未验证' : sample.healthy ? '通过' : '失败';
const color = (sample: AppHealthSample) => sample.healthy === null ? 'muted' : sample.healthy ? 'text-[var(--success)]' : 'text-[var(--danger)]';
</script>

<template>
  <section class="panel" aria-label="巡检历史">
    <div class="panel-head">
      <h2>巡检历史</h2>
      <el-button :loading="!history && !error" @click="refresh++">{{ error ? '重试' : '刷新记录' }}</el-button>
    </div>
    <div v-if="error" class="empty-state" role="alert">巡检记录加载失败 · {{ error }}</div>
    <div v-else-if="!history" class="empty-state" role="status">正在加载巡检记录…</div>
    <p v-else-if="!summary" class="empty-state" role="status">暂无巡检记录。{{ disabled ? '配置探针后即可开始检查。' : '可点击「立即巡检」检查服务。' }}</p>
    <div v-else class="space-y-3 p-4 text-sm sm:p-5">
      <p v-if="history.settings_changed_at" class="muted text-[13px]">探针最近变更于 {{ time(history.settings_changed_at) }}。旧探针的结果不计入统计。</p>
      <div class="flex flex-wrap items-baseline gap-x-4 gap-y-1" role="status">
        <template v-if="summary.count">
          <span>样本成功率 <strong class="text-lg">{{ summary.rate }}%</strong>（{{ summary.successes }}/{{ summary.count }}）</span>
          <span>平均耗时 <strong>{{ summary.average }} ms</strong></span>
        </template>
        <strong v-else>{{ disabled ? '当前未启用探针' : previous(summary.latest) ? '当前探针尚无样本' : '服务健康未验证' }}</strong>
        <span class="muted">近 {{ summary.hours }} 小时{{ history.has_more ? `仅显示最近 ${history.samples.length} 次` : `共 ${history.samples.length} 次` }}</span>
      </div>
      <figure class="space-y-1">
        <div class="timeline" aria-hidden="true">
          <span
            v-for="sample in history.samples" :key="`${sample.checked_at}:${sample.version}`"
            :class="{ failed: sample.healthy === false, previous: previous(sample) || sample.healthy === null }"
            :title="`${time(sample.checked_at)} ${version(sample)} ${verdict(sample)} ${sample.elapsed_ms} ms ${sample.detail}`"
          />
        </div>
        <div v-if="history.samples.length > 1" class="muted flex flex-wrap gap-x-1 text-xs">
          <time :datetime="summary.oldest.checked_at">{{ time(summary.oldest.checked_at) }}</time>
          至 <time :datetime="summary.latest.checked_at">{{ time(summary.latest.checked_at) }}</time>
        </div>
        <figcaption class="muted text-[13px]">
          从左到右，每格一次巡检，短格表示失败。<template v-if="summary.count < history.samples.length">灰色为旧探针或未验证，均不计入统计。</template>仅统计所示样本，无法推算实际可用时长。
        </figcaption>
      </figure>
      <p v-if="summary.count && summary.latest.version !== activeVersion" class="text-[var(--warning)]">当前版本暂无巡检记录</p>
      <div v-if="!previous(summary.latest)" class="flex flex-wrap items-baseline gap-x-2 gap-y-1">
        <span class="muted">最近巡检</span>
        <strong :class="color(summary.latest)">{{ verdict(summary.latest) }}</strong>
        <span>{{ version(summary.latest) }}</span>
        <time :datetime="summary.latest.checked_at">{{ time(summary.latest.checked_at) }}</time>
        <span>{{ summary.latest.elapsed_ms }} ms</span>
        <span v-if="summary.latest.healthy !== false">{{ summary.latest.detail }}</span>
      </div>
      <div class="records">
        <div class="flex flex-wrap items-center justify-between gap-2">
          <h3 class="font-semibold">{{ showAll ? '巡检明细' : `最近失败（${summary.failures.length} 次）` }}</h3>
          <button type="button" class="min-h-11 text-[var(--accent)]" :aria-pressed="showAll" @click="showAll = !showAll">
            显示全部样本
          </button>
        </div>
        <ul v-if="showAll || summary.failures.length" tabindex="0" aria-label="巡检样本，最新在前">
          <li v-for="sample in showAll ? history.samples : summary.failures" :key="`${sample.checked_at}:${sample.version}`" class="flex flex-wrap gap-x-3 py-1">
            <time :datetime="sample.checked_at">{{ time(sample.checked_at) }}</time>
            <span>{{ version(sample) }}</span><span>{{ sample.elapsed_ms }} ms</span>
            <span v-if="previous(sample)" class="muted">旧探针</span>
            <strong :class="color(sample)">{{ verdict(sample) }}</strong>
            <span>{{ sample.detail }}</span>
          </li>
        </ul>
      </div>
    </div>
  </section>
</template>

<style scoped>
.timeline { display: flex; flex-direction: row-reverse; justify-content: flex-end; align-items: end; gap: 2px; height: 24px; }
.timeline span { flex: 1; max-width: 28px; height: 100%; border-radius: 3px; background: var(--success); }
.timeline .failed { height: 45%; background: var(--danger); }
.timeline .previous { background: var(--muted); opacity: .55 }
.records { border-top: 1px solid var(--line); }
.records button[aria-pressed="true"] { text-decoration: underline; font-weight: 600; }
.records ul { max-height: 9rem; overflow-y: auto; }
</style>
