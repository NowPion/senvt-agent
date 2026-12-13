<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, ref, toRefs, watch } from 'vue';
import { localTime } from './labels';
import { useIncidentStore } from './store';
import type { DutyAction, DutyChange, IncidentDetailRead } from './types';

const props = defineProps<{ incident: IncidentDetailRead }>();
const store = useIncidentStore();
const draft = store.dutyDraft(props.incident);
const { action, actor, recipient, note, saving, error, saved } = toRefs(draft);
const alert = ref<HTMLParagraphElement>();
onBeforeUnmount(() => store.discardEmptyDraft(props.incident.id));
const closed = computed(() => props.incident.state === 'Resolved');
const modes: Record<DutyAction, string> = { claim: '认领', note: '写进展', transfer: '转交', release: '退回队列' };
const submitLabels = { note: '记录进展', transfer: '确认转交', release: '确认退回' };
const noteLabels = { note: '处理进展', transfer: '转交原因', release: '退回原因' };
const options = computed<DutyAction[]>(() => props.incident.owner ? ['note', 'transfer', 'release'] : ['claim', 'note']);
const invalidRecipient = computed(() => !!recipient.value.trim()
  && recipient.value.trim().toLowerCase() === props.incident.owner?.toLowerCase());
const canSubmit = computed(() => !closed.value && !saving.value && !store.loadingDetail && !!actor.value.trim()
  && (action.value === 'claim' || !!note.value.trim())
  && (action.value !== 'transfer' || (!!recipient.value.trim() && !invalidRecipient.value)));

watch(() => props.incident.owner, owner => {
  if (draft.owner !== owner && !saving.value && action.value !== 'note') {
    action.value = 'note';
    error.value = '负责人已变更，请核对最新值班记录后重新选择操作。';
  }
  draft.owner = owner;
}, { immediate: true });

async function submit() {
  if (!canSubmit.value) return;
  const previousOwner = props.incident.owner;
  const change: DutyChange = {
    actor: actor.value.trim(), action: action.value, expected_revision: props.incident.duty_revision ?? 0,
  };
  if (change.action !== 'claim') change.note = note.value.trim();
  if (change.action === 'transfer') change.to_owner = recipient.value.trim();
  error.value = saved.value = '';
  saving.value = true;
  try {
    await store.saveDuty(props.incident.id, change);
    if (change.note) note.value = '';
    recipient.value = '';
    action.value = 'note';
    saved.value = '值班记录已保存';
    draft.owner = props.incident.owner;
  } catch (err) {
    if (previousOwner !== props.incident.owner) action.value = 'note';
    error.value = `提交未确认，请核对值班记录。${err instanceof Error ? err.message : String(err)}`;
    await nextTick();
    alert.value?.focus();
  } finally {
    saving.value = false;
  }
}
</script>

<template>
  <section class="panel" aria-label="人工值班记录">
    <header class="panel-head">
      <h2>人工值班记录</h2>
      <span v-if="incident.owner" class="text-sm font-medium">负责人 {{ incident.owner }}</span>
      <span v-else-if="!closed" class="text-sm text-[var(--warning)]">待认领</span>
    </header>
    <div class="space-y-3 p-4 text-sm">
      <p v-if="error" ref="alert" tabindex="-1" role="alert" class="text-[var(--danger)]">{{ error }}</p>
      <template v-if="closed">
        <p class="muted">事件已结束，值班记录只读。</p>
        <p v-if="note.trim()" class="whitespace-pre-wrap">未保存的草稿：{{ note }}</p>
      </template>
      <form v-else class="space-y-3" @submit.prevent="submit">
        <div class="segmented" role="group" aria-label="值班操作">
          <button v-for="mode in options" :key="mode" type="button" class="segmented-btn"
            :class="{ 'is-active': action === mode }" :aria-pressed="action === mode" :disabled="saving"
            @click="action = mode; saved = ''">{{ modes[mode] }}</button>
        </div>
        <div class="flex flex-wrap items-end gap-3">
          <label class="min-w-0 flex-[1_1_12rem]">我的姓名
            <el-input v-model="actor" aria-label="我的姓名" maxlength="64" placeholder="姓名或值班账号" :disabled="saving" />
          </label>
          <label v-if="action === 'transfer'" class="min-w-0 flex-[1_1_12rem]">接手人
            <el-input v-model="recipient" aria-label="接手人" maxlength="64" :disabled="saving" placeholder="下一位负责人" />
          </label>
          <el-button v-if="action === 'claim'" native-type="submit" type="primary" :loading="saving" :disabled="!canSubmit">认领事件</el-button>
        </div>
        <p v-if="action === 'transfer' && invalidRecipient" role="alert" class="text-[var(--danger)]">接手人不能与当前负责人相同。</p>
        <label v-if="action !== 'claim'" class="block">{{ noteLabels[action] }}
          <el-input v-model="note" type="textarea" :rows="3" maxlength="1000" show-word-limit :disabled="saving"
            :aria-label="noteLabels[action]" placeholder="写明已核查的情况、处理结果和下一步安排" />
        </label>
        <div class="flex flex-wrap items-center justify-between gap-2">
          <p class="muted">姓名仅用于署名，未经身份验证。请勿填写敏感信息。</p>
          <el-button v-if="action !== 'claim'" native-type="submit" type="primary" :loading="saving" :disabled="!canSubmit">
            {{ submitLabels[action] }}
          </el-button>
        </div>
        <p v-if="saved" class="text-[var(--success)]" role="status">{{ saved }}</p>
      </form>
      <ol v-if="incident.duty_history?.length" aria-label="值班时间线，最新在前" tabindex="0" class="max-h-80 overflow-y-auto">
        <li v-for="event in incident.duty_history" :key="event.revision" class="space-y-1 border-t border-[var(--line)] py-3 last:pb-0">
          <div class="flex flex-wrap items-baseline gap-x-3 gap-y-1">
            <strong>{{ event.actor }}</strong>
            <span v-if="event.action === 'claim'">认领事件</span>
            <span v-else-if="event.action === 'transfer'">转交给 {{ event.owner }}</span>
            <span v-else-if="event.action === 'release'">退回待认领队列</span>
            <span v-else>记录进展</span>
            <time class="muted text-xs" :datetime="event.created_at">{{ localTime(event.created_at) }}</time>
          </div>
          <p v-if="event.note" class="whitespace-pre-wrap">{{ event.note }}</p>
        </li>
      </ol>
      <p v-else class="muted">暂无人工值班记录。</p>
    </div>
  </section>
</template>
