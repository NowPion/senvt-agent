<script setup lang="ts">
import { computed, nextTick, ref, shallowRef, watch, type DirectiveBinding } from 'vue';
import { connectionLabel, engines } from '../databases/api';
import { localTime } from '../incidents/labels';
import { useTargets } from '../incidents/useTargets';
import { useConversation, type ChatLink } from './useConversation';
import { toolCounts } from './toolRuns';
import type { MemorySource } from './types';
import CopilotMessage from './CopilotMessage.vue';
import LiveReply from './LiveReply.vue';
import MemoryDialog from './MemoryDialog.vue';
import AppIcon from '../../shared/AppIcon.vue';

const props = defineProps<ChatLink>();
const emit = defineEmits<{ select: [id: string, replace?: boolean] }>();
const { apps, hosts, errors, load, loading: loadingTargets } = useTargets(false);
const {
  sessions, active, draft, hostId, appId, clusterId, namespace, clusterName, clusterMode, clusterError, databaseKey, databases, selectedDatabase, databaseState, databaseNotice, loadDatabases,
  listError, error, listing, loading, failedId, deleting, sending, deciding, busy, requiresNewSession, investigate, live,
  loadList, open, newChat, remove, send, decide, style, remember, progress, stopping, disconnected, stopInvestigation,
} = useConversation(props, (id, replace) => emit('select', id, replace));
const containerName = computed(() => {
  const app = apps.value.find(item => item.id === appId.value);
  if (app?.target_type === 'docker_compose' && app.healthcheck_url?.startsWith('docker://')) {
    return app.healthcheck_url.slice('docker://'.length);
  }
});
const databasePlaceholder = computed(() => {
  if (databaseState.value === 'loading') return '正在加载数据库…';
  if (databaseState.value === 'failed') return '数据库列表加载失败';
  return databases.value.length ? '不使用数据库' : '暂无可用数据库';
});
const databaseOptions = computed(() => databases.value.map(db => ({
  key: db.key,
  label: `${db.name} · ${db.database} · ${engines[db.engine]} · ${connectionLabel(db.ssh, hosts.value)}`
    + (db.name === containerName.value ? '（与容器同名）' : ''),
})));

// ElSelect forwards aria-label to the input but leaves aria-describedby on its wrapper.
function vDatabaseScope(el: HTMLElement, { value, oldValue }: DirectiveBinding<boolean>) {
  if (value === oldValue) return;
  const input = el.querySelector('[role="combobox"]');
  if (value) input?.setAttribute('aria-describedby', 'database-scope');
  else input?.removeAttribute('aria-describedby');
}

const latest = { icon: 'databases', label: '查询所选库中 orders 表的最新 10 条记录' } as const;
const prompts = [
  { icon: 'chart', label: '巡检 Docker 容器、负载、内存和磁盘状态' },
  { icon: 'logs', label: '检查本机 80 端口的 HTTP 响应与反向代理日志' },
  { icon: 'terminal', label: '查看主机监听端口与高占用进程' },
  { icon: 'apps', label: '分析容器运行状态，列出潜在风险和优化建议' },
  { icon: 'logs', label: '查看应用进程与最近的错误日志' },
  latest,
] as const;
const clusterPrompts = [
  { icon: 'apps', label: '检查异常 Pod、容器原因和 Deployment 副本' },
  { icon: 'chart', label: '联合检查节点、事件和容器重启增量' },
] as const;
const databasePrompts = [latest, { icon: 'chart', label: '统计 orders 表中 status 为 pending 的记录数' }] as const;
const historyOpen = ref(true);
const memory = shallowRef<{ source?: MemorySource; referenceId?: string }>();
watch(() => active.value?.id, () => { memory.value = undefined; });
function invalidateReference(id: string) {
  for (const message of active.value?.messages ?? []) {
    if (message.memory_refs?.length) message.memory_refs = message.memory_refs.filter(ref => ref.kind === 'review' || ref.id !== id);
  }
}
const historyAction = computed(() => historyOpen.value ? '收起历史对话' : '展开历史对话');
const scrollArea = ref<HTMLElement>();
// Check the pre-render position so reading older messages doesn't fight the stream.
watch([() => live.value?.text, () => live.value?.tools.size, () => live.value?.stage, progress], async () => {
  const area = scrollArea.value;
  if (!area || !live.value || area.scrollHeight - area.clientHeight - area.scrollTop > 48) return;
  await nextTick();
  if (area === scrollArea.value && live.value) area.scrollTop = area.scrollHeight;
});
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
const reviewId = computed(() => props.sessionId && props.sessionId === active.value?.id ? props.messageId ?? '' : '');
const reviewTarget = computed(() => reviewId.value && active.value?.messages.some(message =>
  message.id === reviewId.value && message.session_id === props.sessionId && message.role === 'assistant') ? reviewId.value : '');
watch([active, sending, () => active.value?.messages.length, reviewTarget], ([, , , target], [, , , previous]) => {
  const area = scrollArea.value;
  if (!area) return;
  // Focus the linked reply once. Follow subsequent conversation activity as usual.
  if (target && target !== previous) {
    const item = area.querySelector<HTMLElement>('article[aria-current="true"]');
    item?.focus({ preventScroll: true });
    item?.scrollIntoView?.({ block: 'center' });
  } else {
    area.scrollTop = area.scrollHeight;
  }
}, { flush: 'post' });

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
const unavailable = computed(() => clusterMode.value ? !!clusterError.value || !clusterName.value :
  (!active.value || requiresNewSession.value) && (
    (!!hostId.value && !hosts.value.some((item) => item.id === hostId.value)) ||
    (!!appId.value && !apps.value.some((item) => item.id === appId.value))
  ));

const quality = computed(() => {
  const replies = active.value?.messages.filter(m => m.role === 'assistant') ?? [];
  const runs = replies.flatMap(m => m.tool_runs);
  const tasks = replies.filter(m => m.task);
  return {
    replies: replies.length, questions: replies.filter(m => m.clarification).length,
    ...toolCounts(runs),
    completed: tasks.filter(m => m.task?.status === 'completed').length, tasks: tasks.length,
    average: Math.round(replies.reduce((sum, m) => sum + m.duration_ms, 0) / Math.max(1, replies.length)),
  };
});
const latestTask = computed(() => active.value?.messages.at(-1));
const resumable = computed(() => {
  const item = latestTask.value;
  if (progress.value) return progress.value.can_resume && !stopping.value && progress.value.message_id === item?.id;
  return item?.task?.status === 'partial' || item?.task?.status === 'paused';
});
const needsDatabaseReminder = computed(() => {
  if (clusterMode.value || selectedDatabase.value || investigate.value) return '';
  const latest = latestTask.value;
  if (latest?.role !== 'assistant') return '';
  if (latest.clarification && latest.memory_target?.database) {
    return '上一条追问来自只读数据库，当前未选择数据库；请先在顶部「只读数据库」重新选择目标库后再回复。';
  }
  const text = latest.clarification?.question || latest.content;
  if (/未选择只读数据库|没有可用的只读数据库|需要先选择只读数据库/.test(text)) {
    return '当前未选择只读数据库，继续发送或点击追问选项仍无法查表；请先在顶部「只读数据库」中选择目标库。';
  }
  return '';
});
function focusDatabasePicker() {
  const input = document.getElementById('copilot-database');
  input?.scrollIntoView?.({ block: 'nearest' });
  input?.focus();
}
function inspectProject() {
  if (busy.value || progress.value || databaseKey.value || draft.value || targetChanged.value || clusterMode.value) return;
  draft.value = '分析本机 senvt-agent 项目源码';
  void send(undefined, true);
}

function resumeTask() {
  const item = latestTask.value;
  if (!resumable.value || !item?.task || busy.value || targetChanged.value || unavailable.value) return;
  if (!investigate.value && databaseKey.value) return;
  investigate.value = true;
  draft.value = '继续排查';
  void send(item.id);
}

function answerQuestion(text: string) {
  if (busy.value || targetChanged.value) return;
  draft.value = text;
  submit();
}

function submit(event?: KeyboardEvent) {
  if (!event?.isComposing && !unavailable.value) void send();
}
</script>

<template>
  <div class="copilot-workspace grid grid-cols-1 items-start gap-4" :class="{ 'history-collapsed': !historyOpen }">
    <aside class="history panel overflow-hidden">
      <div class="panel-head">
        <h2>
          <button type="button" class="history-toggle" :aria-label="historyAction" :title="historyAction"
            aria-controls="copilot-history" :aria-expanded="historyOpen" @click="historyOpen = !historyOpen">
            <AppIcon name="right" /><span class="action-label">历史对话</span>
          </button>
        </h2>
        <el-button data-testid="btn-new-copilot" aria-label="新对话" title="新对话" @click="newChat">
          <AppIcon name="plus" /><span class="action-label">新对话</span>
        </el-button>
      </div>
      <div v-show="historyOpen" id="copilot-history" class="history-content">
        <div v-if="listError" role="alert" class="space-y-2 p-4">
          <p class="text-[var(--danger)]">{{ listError }}</p>
          <el-button :loading="listing" @click="loadList">刷新列表</el-button>
        </div>
        <div v-if="sessions.length">
          <div v-for="session in sessions" :key="session.id" class="session" :class="{ selected: active?.id === session.id }">
            <button class="min-w-0 flex-1 px-4 py-3 text-left" :aria-current="active?.id === session.id" :disabled="deleting === session.id" @click="select(session.id)">
              <span class="block truncate font-medium" :title="session.title">{{ session.title }}</span>
              <span v-if="session.namespace" class="muted block truncate text-xs">集群 {{ session.cluster_id?.slice(0, 8) || '已移除' }} · {{ session.namespace }}</span>
              <time class="muted mt-1 block text-xs">{{ localTime(session.updated_at) }}</time>
            </button>
            <el-popconfirm title="删除这段对话及其消息？以这段对话为来源的长期记忆也会一并删除。" width="248" confirm-button-text="删除" cancel-button-text="保留" @confirm="remove(session.id)">
              <template #reference>
                <el-button text size="small" :aria-label="`删除对话 ${session.title}`" :loading="deleting === session.id" :disabled="!!deleting || busy">删除</el-button>
              </template>
            </el-popconfirm>
          </div>
        </div>
        <p v-else-if="!listError" class="empty-state">{{ listing ? '正在加载对话…' : '暂无历史对话，发送消息后会保存在这里。' }}</p>
      </div>
    </aside>
    <section class="conversation panel">
      <div class="panel-head flex-wrap gap-2">
        <h2 class="min-w-0 [overflow-wrap:anywhere]">{{ active?.title || (loading || failedId ? '运维对话' : '新对话') }}</h2>
        <details v-if="quality.replies" class="muted text-xs" aria-label="会话评估">
          <summary class="cursor-pointer">会话评估</summary>
          <div class="mt-2 grid gap-1" aria-live="polite">
            <span>追问 {{ quality.questions }} 次</span>
            <span>工具失败 {{ quality.failures }} / {{ quality.calls }}</span>
            <span v-if="quality.blocked">拦截 {{ quality.blocked }} 次</span>
            <span v-if="quality.skipped">跳过 {{ quality.skipped }} 次</span>
            <span>排查完成 {{ quality.completed }} / {{ quality.tasks }}</span>
            <span>平均用时 {{ quality.average }} ms</span>
            <span>当前对话的执行统计，不能推断回答准确率。</span>
          </div>
        </details>
        <el-button v-if="active" :disabled="loading || sending || !!deciding" @click="open(active.id)">刷新对话</el-button>
      </div>
      <div class="targets space-y-2 p-4">
        <div v-if="!clusterMode" class="grid gap-x-3 gap-y-2 sm:grid-cols-2 xl:grid-cols-[1fr_1fr_minmax(0,1.25fr)]">
          <label>目标主机
            <el-select v-model="hostId" :disabled="busy || !!appId" clearable filterable placeholder="选择目标主机" aria-label="目标主机">
              <el-option v-for="host in hosts" :key="host.id" :value="host.id" :label="`${host.name} (${host.ip} / ${host.env})`" />
            </el-select>
          </label>
          <label>关联应用
            <el-select :model-value="appId" :disabled="busy" clearable filterable placeholder="不关联应用" aria-label="关联应用" @change="chooseApp">
              <el-option v-for="application in apps.filter(item => !item.cluster_id)" :key="application.id" :value="application.id" :label="`${application.name} (${application.env})`" />
            </el-select>
          </label>
          <div class="database-target min-w-0 sm:col-span-2 xl:col-span-1">
            <div class="flex flex-wrap items-center justify-between gap-x-2">
              <label for="copilot-database">只读数据库（可选）</label>
              <a href="/databases" class="text-[var(--accent)] hover:underline">管理数据库</a>
            </div>
            <div v-database-scope="!!selectedDatabase" class="flex items-center gap-2">
              <el-select id="copilot-database" v-model="databaseKey" class="min-w-0 flex-1" aria-label="只读数据库"
                filterable :disabled="busy || !databases.length" :placeholder="databasePlaceholder"
                placement="bottom-end" :fallback-placements="['top-end', 'bottom-start', 'top-start']"
                popper-style="max-width:calc(100vw - 24px)">
                <template #label v-if="selectedDatabase">{{ selectedDatabase.name }} · {{ selectedDatabase.database }}</template>
                <el-option v-if="databases.length" label="不使用数据库" value="" />
                <el-option v-for="db in databaseOptions" :key="db.key" :value="db.key" :label="db.label" />
              </el-select>
              <button v-if="databaseKey" type="button" aria-label="清除数据库" :disabled="busy" @click="databaseKey = ''">清除</button>
              <button v-if="databaseState === 'failed'" type="button" aria-label="重试加载数据库" @click="loadDatabases()">重试</button>
            </div>
          </div>
        </div>
        <div v-if="clusterMode" class="space-y-2">
          <div class="flex flex-wrap items-baseline gap-x-4 gap-y-1">
            <strong>只读集群 {{ clusterName || (loading ? '核对中…' : '未确认') }}</strong>
            <span v-if="clusterId && namespace && !invalidClusterLink">命名空间 <strong>{{ namespace }}</strong></span>
            <a href="/k8s" class="text-[var(--accent)] hover:underline">从集群总览切换目标</a>
          </div>
          <p v-if="clusterError" role="alert" class="text-[var(--danger)]">{{ clusterError }}</p>
          <p v-else class="muted text-sm" role="status">支持排查当前命名空间的 Pod 详情/日志、ConfigMap 与容器内非敏感配置文件；Deployment 扩缩容、滚动重启和回滚均通过审批单执行。</p>
        </div>
        <p v-else-if="investigate" id="database-scope" class="muted text-sm" role="status">
          综合排查会结合所选主机、应用和数据库并行取证。仅检查状态、指标和表结构等摘要，不读取业务行或 Redis 键值，不执行变更。
        </p>
        <p v-else-if="selectedDatabase" id="database-scope" class="muted text-sm" role="status">
          本轮仅只读查询 {{ selectedDatabase.name }}（{{ selectedDatabase.database }} · {{ engines[selectedDatabase.engine] }} · {{ connectionLabel(selectedDatabase.ssh, hosts) }}），支持条件筛选、计数和最新记录，最多 10 列 / 20 行。
          明细仅在本页临时显示。清除数据库后恢复主机和应用工具。
        </p>
        <p v-else-if="databaseState === 'ready' && !databases.length" class="muted text-sm">请在数据库管理中为 MySQL 或 PostgreSQL 连接填写默认库名，或点击“同步库名”。</p>
        <p v-if="!clusterMode && !selectedDatabase && databaseNotice" data-testid="database-reset-notice" role="status" class="text-sm text-[var(--warning)]">{{ databaseNotice }}</p>
        <p v-if="requiresNewSession" class="muted text-sm">目标绑定已变更，发送时会新建对话，原对话保留在历史记录中。</p>
        <p v-else-if="targetChanged" class="muted text-sm">目标变更将在发送后生效。历史审批仍对应原目标，请先核对。</p>
        <p v-if="!clusterMode && unavailable && !loadingTargets" role="alert" class="text-[var(--danger)]">目标不可用，请重新选择主机或应用。</p>
        <div v-if="!clusterMode && errors.length" role="alert" class="text-[var(--danger)]">{{ errors.join('；') }} <el-button :loading="loadingTargets" @click="load">重试</el-button></div>
      </div>
      <div ref="scrollArea" class="messages space-y-5 p-4">
        <p v-if="loading && !active" class="empty-state" role="status">正在加载对话…</p>
        <div v-else-if="!active?.messages.length && !failedId && !sending" class="suggestions">
          <AppIcon name="copilot" />
          <h3>{{ clusterMode ? '选择集群只读排查问题' : selectedDatabase ? '选择查询问题，按实际表名和字段编辑后发送' : '选择巡检问题，编辑后发送' }}</h3>
          <div class="grid w-full gap-3 sm:grid-cols-2">
            <button v-for="prompt in clusterMode ? clusterPrompts : selectedDatabase ? databasePrompts : prompts" :key="prompt.label" class="prompt" @click="draft = prompt.label">
              <AppIcon :name="prompt.icon" />{{ prompt.label }}
            </button>
          </div>
        </div>
        <CopilotMessage v-for="message in active?.messages" :key="message.id" :message="message" :now="now"
          :aria-current="message.id === reviewTarget ? 'true' : undefined" :tabindex="message.id === reviewTarget ? -1 : undefined"
          :current="message.id === active?.messages.at(-1)?.id && !(selectedDatabase && !investigate && message.memory_target?.database === false)"
          :busy="busy || !!progress || !!failedId || !!targetChanged || !!deleting || unavailable"
          :deciding="deciding" @decide="decide" @answer="answerQuestion" @feedback="message.feedback = $event"
          @remember="memory = { source: $event }" @reference="memory = { referenceId: $event }" />
        <p v-if="reviewId && !reviewTarget && !loading && !failedId" role="status" class="muted text-sm">未找到指定回复，可在当前对话中查看其他消息。</p>
        <p v-if="sending" class="user-message">{{ draft }}</p>
        <LiveReply v-if="live" :reply="live" />
        <div v-if="progress" class="flex flex-wrap items-center gap-2 text-sm" role="status">
          <span v-if="progress.total">已核实 {{ progress.verified }} / {{ progress.total }}</span>
          <span v-else-if="!live">正在制定排查计划…</span>
          <span v-if="disconnected" class="muted">进度暂时不可用，正在重连…</span>
          <span v-else-if="progress.can_resume && !stopping" class="muted">排查进度已超过 3 分钟未更新。</span>
          <span v-if="stopping" class="muted">本批结束后{{ stopping === 'pause' ? '暂停' : '取消' }}</span>
          <template v-else>
            <button type="button" class="mode" aria-label="暂停排查" @click="stopInvestigation('pause')">暂停排查</button>
            <button type="button" class="mode" aria-label="取消排查" @click="stopInvestigation('cancel')">取消排查</button>
          </template>
        </div>
        <p v-else-if="!live && (sending || deciding || (loading && active))" class="muted text-sm" role="status">
          {{ sending ? '正在等待回复…' : deciding ? '正在提交决定，请勿重复操作…' : '正在同步消息…' }}
        </p>
      </div>
      <div class="composer space-y-3 p-4">
        <div v-if="error" role="alert" class="text-[var(--danger)]">
          {{ error }} <el-button v-if="failedId" @click="open(failedId)">重试</el-button>
        </div>
        <div class="flex flex-wrap items-center gap-2">
          <button type="button" class="mode" aria-label="综合排查" :aria-pressed="investigate" :disabled="busy"
            @click="investigate = !investigate">综合排查</button>
          <button v-if="resumable" type="button" class="mode" aria-label="继续排查"
            :disabled="busy || unavailable || !!targetChanged || (!investigate && !!databaseKey)" @click="resumeTask">继续排查</button>
          <button v-if="!clusterMode" type="button" class="mode" aria-label="本机项目分析" title="离线扫描当前 senvt-agent 源码，不访问远程主机"
            :disabled="busy || !!progress || !!databaseKey || !!draft || !!targetChanged || !!latestTask?.clarification" @click="inspectProject">本机项目分析</button>
          <details class="muted text-xs">
            <summary class="cursor-pointer">回答偏好</summary>
            <div class="mt-2 flex flex-wrap items-center gap-3">
              <select v-model="style" aria-label="回答偏好" class="mode" :disabled="busy">
                <option value="default">默认</option><option value="brief">简短</option><option value="detailed">详细</option>
              </select>
              <label class="flex items-center gap-2">
                <input v-model="remember" type="checkbox" aria-label="参考历史工具" aria-describedby="copilot-recall" :disabled="busy" />
                <span id="copilot-recall">启用后，向模型提供同一目标的相关长期记忆、已采纳的复盘经验和近 30 天成功用过的工具名</span>
              </label>
            </div>
          </details>
          <button type="button" class="mode" aria-label="管理记忆" aria-haspopup="dialog" :disabled="busy || !!deleting"
            @click="memory = {}">管理记忆</button>
        </div>
        <div v-if="needsDatabaseReminder" data-testid="composer-database-reminder" role="status"
          class="flex flex-wrap items-center justify-between gap-2 text-sm text-[var(--warning)]">
          <span>{{ needsDatabaseReminder }}</span>
          <button v-if="databases.length" type="button" class="text-[var(--accent)] hover:underline" @click="focusDatabasePicker">去顶部选库</button>
        </div>
        <div class="flex items-center gap-2">
          <el-input v-model="draft" data-testid="copilot-input" placeholder="输入问题或指令" aria-label="消息内容" :disabled="busy || !!progress || !!failedId" @keydown.enter="submit" />
          <el-button data-testid="btn-copilot-send" type="primary" :loading="sending" :disabled="busy || !!progress || !!failedId || !draft.trim() || unavailable" @click="submit()">发送</el-button>
        </div>
      </div>
    </section>
    <MemoryDialog v-if="memory" v-bind="memory" :sessions="sessions" @changed="invalidateReference" @close="memory = undefined" />
  </div>
</template>

<style scoped>
.mode { border-radius:var(--control-radius); border:1px solid var(--line); padding:5px 10px; font-size:.8125rem; color:var(--muted) }
.mode[aria-pressed='true'], .mode:hover { background:var(--selection); border-color:var(--accent); color:var(--accent) }
.history .panel-head { gap:8px; padding-inline:16px }
.history-toggle { display:flex; align-items:center; gap:6px; min-height:var(--el-component-size); border-radius:var(--control-radius) }
.history-toggle .app-icon, .history-toggle:hover { color:var(--accent) }
.history-toggle[aria-expanded="true"] .app-icon { transform:rotate(90deg) }
.history-collapsed .history .panel-head { border-bottom:none }
.history-content { max-height:11rem; overflow-y:auto; overflow-wrap:anywhere }
.session { display:flex; align-items:center; margin:6px; padding-right:4px; border-radius:var(--control-radius) }
.session:hover { background:var(--soft) }
.session.selected { background:var(--selection); color:var(--accent) }
.session > button:first-child { border-radius:inherit }
.session > button:first-child:focus-visible { outline-offset:-2px }
.targets, .composer { overflow-wrap:anywhere }
.targets label, .database-target { display:grid; grid-template-columns:minmax(0,1fr); color:var(--muted); font-size:.8125rem; gap:6px; min-width:0 }
.database-target button { flex:none; color:var(--accent); min-height:38px; padding-inline:4px }
@media (max-width:767px) {
  .database-target button { height:44px; font-size:1rem }
}
.messages { min-height:16rem; max-height:max(54dvh, 300px); overflow-y:auto }
.messages:has(.suggestions) { max-height:none }
.messages article[aria-current='true'] { border-inline-start:3px solid var(--accent); background:var(--soft); border-radius:var(--control-radius); padding:12px; scroll-margin-block:16px }
.suggestions { display:grid; align-content:center; justify-items:center; min-height:100%; max-width:48rem; margin:0 auto; gap:14px }
.suggestions > .app-icon { font-size:2.5rem; color:var(--accent) }
.suggestions h3 { font-size:1.0625rem; font-weight:630; margin-bottom:6px; text-align:center }
.prompt { display:flex; align-items:center; gap:12px; min-height:4.5rem; padding:16px; text-align:left; text-wrap:balance; background:var(--soft); border-radius:16px; font-size:.875rem; line-height:1.55; transition:background-color .16s }
.prompt .app-icon { color:var(--accent); font-size:1.25rem; flex:none }
.prompt:hover { background:var(--selection) }
.messages :deep(.user-message) { margin-left:auto; max-width:86%; width:fit-content; color:white; background:var(--primary-fill); border-radius:20px 20px 5px 20px; padding:10px 16px; white-space:pre-wrap; overflow-wrap:anywhere }
.composer { border-top:1px solid var(--line) }
.composer :deep(.el-input__wrapper) { border-radius:24px; padding-inline:16px; min-height:44px }
.composer .el-button { min-height:44px }
@media (min-width:1024px) {
  .copilot-workspace { grid-template-columns:clamp(15rem,26%,21rem) minmax(0,1fr) }
  .copilot-workspace.history-collapsed { grid-template-columns:4rem minmax(0,1fr) }
  .history-toggle[aria-expanded="true"] .app-icon { transform:rotate(180deg) }
  .history-content { max-height:68dvh }
  .history-collapsed .history .panel-head { flex-direction:column; padding:12px 8px }
  .history-collapsed .action-label { display:none }
  .history-collapsed .history-toggle, .history-collapsed .history .panel-head > .el-button { width:44px; padding:0; justify-content:center }
  .history-collapsed .history-toggle:hover { background:var(--soft) }
}
@media (min-width:1024px) and (min-height:640px) {
  /* Match the desktop shell's reserved space for the sticky heading and page padding. */
  .copilot-workspace { --chat-height:calc(100dvh - var(--top-inset, 2rem) - 9rem) }
  .history { display:flex; flex-direction:column; max-height:var(--chat-height) }
  .history .panel-head { flex:none }
  .history-content { min-height:0; max-height:none }
  .conversation {
    display:grid; height:var(--chat-height); overflow:auto;
    grid-template-columns:minmax(0,1fr); grid-template-rows:auto auto minmax(8rem,1fr) auto;
  }
  .messages { min-height:0; max-height:none }
}
@media (max-width:767px), (max-height:740px) {
  .suggestions { gap:10px }
  .suggestions > .app-icon { display:none }
  .suggestions h3 { margin:0; font-size:.9375rem }
  .prompt { padding:12px; min-height:48px }
  .targets { padding-bottom:0 }
}
</style>
