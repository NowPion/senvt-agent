<script setup lang="ts">
import { computed, onMounted, ref, shallowRef } from 'vue';
import { useRoute, useRouter } from 'vue-router';
import { api } from '../app/api';
import { localTime } from '../shared/time';
import AppIcon from '../shared/AppIcon.vue';
import PlanComposer from '../features/automation/PlanComposer.vue';
import DailyPanel from '../features/automation/DailyPanel.vue';
import ReviewComposer from '../features/automation/ReviewComposer.vue';
import type { ReviewIndex } from '../features/automation/types';

const router = useRouter();
const route = useRoute();
const tabs = [
  { name: 'plan', title: '巡检编排' }, { name: 'incident', title: '故障复盘' }, { name: 'inspection', title: '巡检分析' },
  { name: 'daily', title: '运维日报' },
] as const;
const history = shallowRef<ReviewIndex[]>([]);
const loading = ref(false);
const historyError = ref('');
const keyword = ref('');
const searched = ref('');
let listVersion = 0;
const param = (key: string) => typeof route.query[key] === 'string' ? route.query[key] as string : '';
const saved = computed(() => param('reviewId'));
const mode = computed(() => {
  if (saved.value) return history.value.find(item => item.id === saved.value)?.kind ?? (param('kind') === 'inspection' ? 'inspection' : 'incident');
  if (param('kind') === 'daily') return 'daily';
  if (param('runId') || param('kind') === 'inspection') return 'inspection';
  return param('incidentId') || param('kind') === 'incident' ? 'incident' : 'plan';
});

async function loadHistory() {
  const version = ++listVersion;
  historyError.value = '';
  loading.value = true;
  try {
    const term = keyword.value.trim();
    const items = await api.listAutomationReviews(term);
    if (version === listVersion) {
      history.value = items;
      searched.value = term;
    }
  } catch (e) {
    if (version === listVersion) historyError.value = e instanceof Error ? e.message : '历史记录加载失败';
  } finally {
    if (version === listVersion) loading.value = false;
  }
}

function remember(item: ReviewIndex) {
  listVersion++;
  loading.value = false;
  if (searched.value) {
    void loadHistory();
    return;
  }
  history.value = [item, ...history.value.slice(0, 49)];
}

onMounted(loadHistory);
</script>

<template>
  <header class="page-head">
    <div>
      <h1>AI 自动化</h1>
      <p>编排巡检，核对当日风险，查阅相似故障的处置记录。</p>
    </div>
    <div class="segmented" role="group" aria-label="自动化功能">
      <button v-for="tab in tabs" :key="tab.name" class="segmented-btn" :aria-pressed="mode === tab.name"
        :class="{ 'is-active': mode === tab.name }" @click="router.push({ path: '/automation', query: tab.name === 'plan' ? {} : { kind: tab.name } })">{{ tab.title }}</button>
    </div>
  </header>
  <div class="grid gap-4 items-start lg:grid-cols-[minmax(0,1fr)_minmax(270px,29%)]">
    <div class="space-y-4 min-w-0">
      <PlanComposer v-if="mode === 'plan'" />
      <DailyPanel v-else-if="mode === 'daily'" />
      <ReviewComposer v-else :kind="mode" :saved="saved" :source="mode === 'incident' ? param('incidentId') : param('runId')" @generated="remember" />
    </div>
    <aside class="panel">
      <div class="panel-head">
        <h2>复盘知识库</h2>
        <el-button aria-label="刷新复盘历史" :loading="loading" @click="loadHistory"><AppIcon name="refresh" /></el-button>
      </div>
      <form class="p-4 space-y-2" role="search" @submit.prevent="loadHistory">
        <div class="flex gap-2">
          <el-input v-model="keyword" maxlength="100" placeholder="标题、结论、处置建议" aria-label="检索历史复盘" clearable @clear="loadHistory" />
          <el-button native-type="submit" :loading="loading">检索</el-button>
        </div>
        <p class="muted text-xs">显示最近 50 条{{ searched ? `与「${searched}」匹配的` : '' }}历史复盘。请先核对当前环境与版本。</p>
      </form>
      <p v-if="historyError" class="p-4 text-[var(--danger)]" role="alert">{{ historyError }}</p>
      <ul v-if="history.length" class="max-h-[65vh] overflow-auto px-4">
        <li v-for="item in history" :key="item.id">
          <RouterLink :to="{ path: '/automation', query: { reviewId: item.id, kind: item.kind } }" class="review" :class="{ selected: saved === item.id }">
            <span class="flex flex-wrap items-center gap-2 text-xs muted"><AppIcon :name="item.kind === 'incident' ? 'incidents' : 'inspections'" />
              {{ item.kind === 'incident' ? '故障复盘' : '巡检分析' }} · {{ localTime(item.created_at) }}
            </span>
            <strong>{{ item.title }}</strong><span class="muted text-sm line-clamp-2">{{ item.summary }}</span>
          </RouterLink>
        </li>
      </ul>
      <div v-else-if="!historyError" class="empty-state" role="status">{{ loading ? '正在读取…' : searched ? '没有匹配的复盘' : '生成复盘后，可在这里回看结论和证据。' }}</div>
    </aside>
  </div>
</template>

<style scoped>
.review { display:grid; gap:5px; padding:15px 2px; overflow-wrap:anywhere }
.review.selected strong, .review:hover strong { color:var(--accent) }
li + li { border-top:1px solid var(--line) }
form p { overflow-wrap:anywhere }
@media(max-width:540px) {
  .segmented { width:100%; display:grid; grid-template-columns:1fr 1fr }
  .segmented-btn { padding-inline:6px; min-height:40px }
}
</style>
