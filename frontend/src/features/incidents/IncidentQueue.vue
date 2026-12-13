<script setup lang="ts">
import { computed, ref } from 'vue';
import { localTime, stateNames } from './labels';
import { useIncidentStore } from './store';

defineEmits<{ select: [id: string]; refresh: [] }>();
const store = useIncidentStore();
const filter = ref('all');
const items = computed(() => store.incidents.map((item) => store.activeIncident?.id === item.id ? store.activeIncident : item));
const visible = computed(() => items.value.filter(({ state }) => {
  if (filter.value === 'open') return state !== 'Resolved';
  if (filter.value === 'attention') return state === 'AwaitingApproval' || state === 'Escalated';
  return true;
}));
</script>

<template>
  <aside class="panel min-w-0 overflow-hidden">
    <div class="panel-head">
      <h2>事件队列 <span class="muted">{{ items.length }}</span></h2>
      <el-button :loading="store.loading" @click="$emit('refresh')">刷新</el-button>
    </div>
    <div class="px-4 py-3">
      <el-select v-model="filter" aria-label="筛选事件">
        <el-option label="全部事件" value="all" />
        <el-option label="未完成" value="open" />
        <el-option label="待审批或需人工处理" value="attention" />
      </el-select>
    </div>
    <p v-if="store.listError" role="alert" class="px-4 pb-3 text-[var(--danger)]">队列加载失败：{{ store.listError }}</p>
    <div v-if="visible.length" class="max-h-52 overflow-y-auto lg:max-h-[68vh]">
      <button v-for="item in visible" :key="item.id" class="queue-item" :aria-current="store.selectedId === item.id" @click="$emit('select', item.id)">
        <span class="flex flex-wrap items-center justify-between gap-1 text-xs">
          <span :class="{ 'text-[var(--danger)]': item.state === 'Escalated', 'text-[var(--warning)]': item.state === 'AwaitingApproval', 'text-[var(--success)]': item.state === 'Resolved' }">{{ stateNames[item.state] }}</span>
          <span class="muted">{{ item.env.toUpperCase() }} · {{ item.alert_count ? `${item.alert_count} 条告警` : '手动排障' }}</span>
        </span>
        <strong class="my-1 block font-medium">{{ item.title }}</strong>
        <time class="muted text-xs">{{ localTime(item.created_at) }}</time>
      </button>
    </div>
    <div v-else-if="!store.listError" class="empty-state" role="status">{{ store.loading ? '正在加载队列…' : items.length ? '没有符合筛选条件的事件' : '暂无事件' }}</div>
  </aside>
</template>

<style scoped>
.queue-item { width:calc(100% - 16px); margin:0 8px 6px; padding:12px; text-align:left; border-radius:var(--control-radius); overflow-wrap:anywhere }
.queue-item:hover { background:var(--soft) }
.queue-item[aria-current=true] { background:var(--selection) }
.queue-item[aria-current=true] strong { color:var(--accent) }
</style>
