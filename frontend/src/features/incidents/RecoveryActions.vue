<script setup lang="ts">
import { ref } from 'vue';
import { api } from '../../app/api';
import type { IncidentDetailRead } from './types';
import { useIncidentStore } from './store';

const props = defineProps<{ incident: IncidentDetailRead }>();
const store = useIncidentStore();
const note = ref('');
const manual = ref(false);
const busy = ref(false);
const issue = ref('');

async function review(byHand: boolean) {
  if (busy.value || (byHand && !note.value.trim())) return;
  const id = props.incident.id;
  busy.value = true;
  issue.value = '';
  try {
    if (byHand) await api.closeIncident(id, note.value.trim());
    else await api.recheckIncident(id);
    if (store.selectedId === id) await Promise.all([store.selectIncident(id), store.loadIncidents()]);
  } catch (error) {
    issue.value = error instanceof Error ? error.message : '无法同步恢复状态';
  } finally {
    busy.value = false;
  }
}
</script>

<template>
  <div class="space-y-3">
    <div class="flex flex-wrap gap-2">
      <el-button v-if="incident.can_recheck" type="primary" :loading="busy && !manual" :disabled="busy || manual" @click="review(false)">复检应用并在通过后关闭</el-button>
      <p v-else class="muted text-sm">请核对原告警的恢复信号，或填写人工验证依据。</p>
      <el-button :disabled="busy" :aria-expanded="manual" @click="manual = !manual">{{ manual ? '取消' : '记录人工确认' }}</el-button>
    </div>
    <div v-if="manual" class="space-y-2">
      <el-input v-model="note" type="textarea" maxlength="1000" show-word-limit :rows="3" :disabled="busy" aria-label="人工确认恢复依据" placeholder="说明处理结果与验证依据，提交后将关闭该故障" />
      <el-button type="primary" :loading="busy" :disabled="!note.trim()" @click="review(true)">确认已恢复并关闭</el-button>
    </div>
    <p v-if="issue" role="alert" class="text-[var(--danger)]">{{ issue }}</p>
  </div>
</template>
