<script setup lang="ts">
import { computed, nextTick, ref, watch } from 'vue';
import { localTime } from '../incidents/labels';
import { useTargets } from '../incidents/useTargets';
import { useConversation, type ChatLink } from './useConversation';
import CopilotMessage from './CopilotMessage.vue';
import AppIcon from '../../shared/AppIcon.vue';

const props = defineProps<ChatLink>();
const emit = defineEmits<{ select: [id: string, replace?: boolean] }>();
const { apps, hosts, errors, load, loading: loadingTargets } = useTargets(false);
const {
  sessions, active, draft, hostId, appId, listError, error, listing, loading, failedId,
  deleting, sending, deciding, busy, requiresNewSession, loadList, open, newChat, remove, send, decide,
} = useConversation(props, (id, replace) => emit('select', id, replace));
const prompts = [
  { icon: 'chart', label: '巡检 Docker 容器、负载、内存和磁盘状态' },
  { icon: 'logs', label: '检查本机 80 端口的 HTTP 响应与反向代理日志' },
  { icon: 'terminal', label: '查看主机监听端口与高占用进程' },
  { icon: 'apps', label: '分析容器运行状态，列出潜在风险和优化建议' },
] as const;
const scrollArea = ref<HTMLElement>();
const now = ref(Date.now());
watch(() => active.value?.messages.map((message) => message.proposed_ticket?.status), (_, __, cleanup) => {
  let timer: number | undefined;
  function updateExpiry() {
    now.value = Date.now();
    let next = Infinity;
    for (const { proposed_ticket: ticket } of active.value?.messages ?? []) {
      if (ticket?.status !== 'PENDING') continue;
      const expires = Date.parse(ticket.expires_at);
      if (expires > now.value) next = Math.min(next, expires);
    }
    if (Number.isFinite(next)) timer = window.setTimeout(updateExpiry, Math.min(next - now.value, 2_147_483_647));
  }
  updateExpiry();
  cleanup(() => window.clearTimeout(timer));
});
watch([active, sending, () => active.value?.messages.length], async () => {
  await nextTick();
  if (scrollArea.value) scrollArea.value.scrollTop = scrollArea.value.scrollHeight;
});

function select(id: string) {
  if (id !== props.sessionId) emit('select', id);
  else if (!busy.value) void open(id);
}

function chooseApp(id: string | null) {
  appId.value = id || null;
  hostId.value = apps.value.find((item) => item.id === id)?.host_id ?? null;
}

const targetChanged = computed(() => active.value && (
  active.value.host_id !== (hostId.value || null) || active.value.app_id !== (appId.value || null)
));
const unavailable = computed(() => (!active.value || requiresNewSession.value) && (
  (!!hostId.value && !hosts.value.some((item) => item.id === hostId.value)) ||
  (!!appId.value && !apps.value.some((item) => item.id === appId.value))
));

function submit(event?: KeyboardEvent) {
  if (!event?.isComposing && !unavailable.value) void send();
}
</script>

<template>
  <div class="grid items-start gap-4 lg:grid-cols-[minmax(15rem,26%)_minmax(0,1fr)]">
    <aside class="panel min-w-0 overflow-hidden">
      <div class="panel-head">
        <h2>历史对话</h2>
        <el-button data-testid="btn-new-copilot" @click="newChat"><AppIcon name="plus" />新对话</el-button>
      </div>
      <div v-if="listError" role="alert" class="space-y-2 p-4">
        <p class="text-[var(--danger)]">{{ listError }}</p>
        <el-button :loading="listing" @click="loadList">刷新列表</el-button>
      </div>
      <div v-if="sessions.length" class="max-h-44 overflow-y-auto lg:max-h-[68vh]">
        <div v-for="session in sessions" :key="session.id" class="session" :class="{ selected: active?.id === session.id }">
          <button class="min-w-0 flex-1 px-4 py-3 text-left" :aria-current="active?.id === session.id" :disabled="deleting === session.id" @click="select(session.id)">
            <span class="block truncate font-medium" :title="session.title">{{ session.title }}</span>
            <time class="muted mt-1 block text-xs">{{ localTime(session.updated_at) }}</time>
          </button>
          <el-popconfirm title="删除这段对话及其消息？" confirm-button-text="删除" cancel-button-text="保留" @confirm="remove(session.id)">
            <template #reference>
              <el-button text size="small" :aria-label="`删除对话 ${session.title}`" :loading="deleting === session.id" :disabled="!!deleting || busy">删除</el-button>
            </template>
          </el-popconfirm>
        </div>
      </div>
      <p v-else-if="!listError" class="empty-state">{{ listing ? '正在加载对话…' : '暂无历史对话，发送消息后会保存在这里。' }}</p>
    </aside>
    <section class="panel min-w-0 overflow-hidden">
      <div class="panel-head flex-wrap gap-2">
        <h2 class="min-w-0 [overflow-wrap:anywhere]">{{ active?.title || (loading || failedId ? '运维对话' : '新对话') }}</h2>
        <el-button v-if="active" :disabled="busy" @click="open(active.id)">刷新对话</el-button>
      </div>
      <div class="targets space-y-2 p-4">
        <div class="grid gap-3 sm:grid-cols-2">
          <label>目标主机
            <el-select v-model="hostId" :disabled="busy || !!appId" clearable filterable placeholder="选择目标主机" aria-label="目标主机">
              <el-option v-for="host in hosts" :key="host.id" :value="host.id" :label="`${host.name} (${host.ip} / ${host.env})`" />
            </el-select>
          </label>
          <label>关联应用
            <el-select :model-value="appId" :disabled="busy" clearable filterable placeholder="不关联应用" aria-label="关联应用" @change="chooseApp">
              <el-option v-for="application in apps" :key="application.id" :value="application.id" :label="`${application.name} (${application.env})`" />
            </el-select>
          </label>
        </div>
        <p v-if="requiresNewSession" class="muted text-sm">目标绑定已变更，发送时会新建对话，原对话保留在历史记录中。</p>
        <p v-else-if="targetChanged" class="muted text-sm">目标变更将在发送后生效。历史审批仍对应原目标，请先核对。</p>
        <p v-if="unavailable && !loadingTargets" role="alert" class="text-[var(--danger)]">目标不可用，请重新选择主机或应用。</p>
        <div v-if="errors.length" role="alert" class="text-[var(--danger)]">{{ errors.join('；') }} <el-button :loading="loadingTargets" @click="load">重试</el-button></div>
      </div>
      <div ref="scrollArea" class="messages space-y-5 p-4">
        <p v-if="loading && !active" class="empty-state" role="status">正在加载对话…</p>
        <div v-else-if="!active?.messages.length && !failedId && !sending" class="suggestions">
          <AppIcon name="copilot" />
          <h3>选择巡检问题，编辑后发送</h3>
          <div class="grid gap-3 sm:grid-cols-2">
            <button v-for="prompt in prompts" :key="prompt.label" class="prompt" @click="draft = prompt.label">
              <AppIcon :name="prompt.icon" />{{ prompt.label }}
            </button>
          </div>
        </div>
        <CopilotMessage v-for="message in active?.messages" :key="message.id" :message="message" :now="now" :busy="busy || !!failedId || !!targetChanged" :deciding="deciding" @decide="decide" />
        <p v-if="sending" class="user-message">{{ draft }}</p>
        <p v-if="sending || deciding || (loading && active)" class="muted text-sm" role="status">
          {{ sending ? '正在等待回复…' : deciding ? '正在提交决定，请勿重复操作…' : '正在同步消息…' }}
        </p>
      </div>
      <div class="composer space-y-3 p-4">
        <div v-if="error" role="alert" class="text-[var(--danger)]">
          {{ error }} <el-button v-if="failedId" @click="open(failedId)">重试</el-button>
        </div>
        <div class="flex items-center gap-2">
          <el-input v-model="draft" data-testid="copilot-input" placeholder="输入问题或指令" aria-label="消息内容" :disabled="busy || !!failedId" @keydown.enter="submit" />
          <el-button data-testid="btn-copilot-send" type="primary" :loading="sending" :disabled="busy || !!failedId || !draft.trim() || unavailable" @click="submit()">发送</el-button>
        </div>
      </div>
    </section>
  </div>
</template>

<style scoped>
.session { display:flex; align-items:center; margin:6px; padding-right:4px; border-radius:var(--control-radius) }
.session:hover { background:var(--soft) }
.session.selected { background:var(--selection); color:var(--accent) }
.session > button:first-child { border-radius:inherit }
.session > button:first-child:focus-visible { outline-offset:-2px }
.targets label { display:grid; color:var(--muted); font-size:.8125rem; gap:6px; min-width:0 }
.messages { min-height:16rem; max-height:max(54dvh, 300px); overflow-y:auto }
.suggestions { display:grid; justify-items:center; max-width:650px; margin:0 auto; padding:16px 0; gap:14px }
.suggestions > svg { font-size:2.5rem; color:var(--accent); stroke-width:1.55 }
.suggestions h3 { font-size:1.0625rem; font-weight:630; margin-bottom:6px; text-align:center }
.prompt { display:flex; align-items:center; gap:12px; padding:16px; text-align:left; text-wrap:balance; background:var(--soft); border-radius:16px; font-size:.875rem; line-height:1.55; transition:background-color .16s }
.prompt svg { color:var(--accent); font-size:1.25rem; flex:none }
.prompt:hover { background:var(--selection) }
.messages :deep(.user-message) { margin-left:auto; max-width:86%; width:fit-content; color:white; background:var(--primary-fill); border-radius:20px 20px 5px 20px; padding:10px 16px; white-space:pre-wrap; overflow-wrap:anywhere }
.composer :deep(.el-input__wrapper) { border-radius:24px; padding-inline:16px; min-height:44px }
.composer .el-button { min-height:44px }
@media (max-width:767px) {
  .suggestions { padding:0 }
  .suggestions > svg { display:none }
  .suggestions h3 { margin:0; font-size:.9375rem }
  .prompt { padding:12px; min-height:48px }
  .targets { padding-bottom:0 }
}
</style>
