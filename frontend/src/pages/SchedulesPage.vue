<script setup lang="ts">
import { computed, nextTick, onMounted, onUnmounted, ref, shallowRef, watch } from 'vue';
import { useRoute, useRouter } from 'vue-router';
import { ElMessageBox } from 'element-plus';
import { api } from '../app/api';
import { ApiError } from '../shared/api/http';
import AppIcon from '../shared/AppIcon.vue';
import ScheduleEditor from '../features/schedules/ScheduleEditor.vue';
import type { Schedule, ScheduleInput, SchedulePage, ScheduleRun } from '../features/schedules/api';
import { backupChecks, consumeDraft, describeInspection, describeRule, inZone } from '../features/schedules/rules';
import type { InspectionRequest } from '../features/inspections/types';

const route = useRoute();
const router = useRouter();
const heading = ref<HTMLHeadingElement>();
const history = ref<HTMLElement>();
const page = shallowRef<SchedulePage>();
const loadError = ref('');
const actionError = ref('');
const editorError = ref('');
const notice = ref('');
const saving = ref(false);
const loading = ref(false);
const importing = ref(false);
interface EditorSource { initial?: Schedule; copyOf?: Schedule; draft?: InspectionRequest }
const editing = shallowRef<EditorSource & { key: symbol }>();
const filter = ref('');
const runs = computed(() => (page.value?.runs ?? []).filter((run) => !filter.value || run.schedule_id === filter.value));
const active = computed(() => new Map(page.value?.runs.filter((run) => ['running', 'queued'].includes(run.status))
  .map((run) => [run.schedule_id, run.status] as const)));
function hasSeriousProblem(run: ScheduleRun): boolean {
  return run.status === 'failed' || run.status === 'interrupted' ||
    (run.kind === 'backup' && run.status === 'completed' &&
      (run.generated !== true || run.verified !== true || run.replica_verified === false));
}

const statuses: Record<ScheduleRun['status'], string> = {
  queued: '排队中', running: '执行中', completed: '已完成', failed: '失败', skipped: '已跳过', interrupted: '中断',
};
let request: AbortController | undefined;
let draftRequest: AbortController | undefined;
let poll: ReturnType<typeof setTimeout> | undefined;
let disposed = false;

async function refresh() {
  if (disposed) return;
  clearTimeout(poll);
  request?.abort();
  const ctrl = new AbortController();
  request = ctrl;
  loading.value = true;
  try {
    const data = await api.listSchedules(ctrl.signal);
    if (ctrl.signal.aborted) return;
    page.value = data;
    if (filter.value && !data.schedules.some((task) => task.id === filter.value)) filter.value = '';
    loadError.value = '';
  } catch {
    if (!ctrl.signal.aborted) loadError.value = '任务列表更新失败，请检查本机服务后刷新。';
  } finally {
    if (!ctrl.signal.aborted) {
      loading.value = false;
      poll = setTimeout(refresh, active.value.size ? 2000 : 15000);
    }
  }
}

function edit(source: EditorSource = {}) {
  draftRequest?.abort();
  importing.value = false;
  actionError.value = notice.value = editorError.value = '';
  editing.value = { ...source, key: Symbol() };
}

function closeEditor() {
  editing.value = undefined;
  editorError.value = '';
  if (route.query.runId || route.query.draft) void router.replace({ path: '/schedules' });
  void nextTick(() => heading.value?.focus());
}

watch([() => route.query.runId, () => route.query.draft], async ([runId, draft]) => {
  draftRequest?.abort();
  importing.value = false;
  editing.value = undefined;
  if (draft === 'ai') {
    const plan = consumeDraft();
    if (plan) edit({ draft: plan });
    else actionError.value = '巡检草稿无效或已被读取，请从 AI 自动化运维重新生成。';
  } else if (typeof runId === 'string' && runId) {
    const ctrl = new AbortController();
    draftRequest = ctrl;
    importing.value = true;
    actionError.value = '';
    try {
      const report = await api.getInspection(runId, ctrl.signal);
      if (ctrl.signal.aborted) return;
      edit({ draft: {
        host_ids: report.items.filter((item) => item.kind === 'host').map((item) => item.target_id),
        app_ids: report.items.filter((item) => item.kind === 'app').map((item) => item.target_id),
        thresholds: report.thresholds,
      } });
    } catch {
      if (!ctrl.signal.aborted) actionError.value = '未能读取巡检报告，请确认报告仍在保留范围内。';
    } finally {
      if (!ctrl.signal.aborted) importing.value = false;
    }
  }
}, { immediate: true });

async function save(payload: ScheduleInput) {
  const context = editing.value;
  if (!context || saving.value) return;
  saving.value = true;
  editorError.value = '';
  try {
    if (context.initial) await api.updateSchedule(context.initial.id, payload);
    else await api.createSchedule(payload);
    if (context === editing.value) {
      notice.value = payload.enabled ? '任务已保存并启用' : '任务已保存，当前已暂停';
      closeEditor();
    }
    await refresh();
  } catch (error) {
    if (context === editing.value) editorError.value = error instanceof ApiError ? error.message : '保存失败，请检查本机服务后重试。';
  } finally {
    saving.value = false;
  }
}

async function change(task: Schedule, action: 'run' | 'toggle' | 'delete') {
  if (saving.value) return;
  saving.value = true;
  actionError.value = notice.value = '';
  try {
    if (action === 'delete') {
      const confirmed = await ElMessageBox.confirm(`将删除「${task.name}」的定时规则。已有备份和最近记录会保留。`, '删除任务', {
        confirmButtonText: '删除', cancelButtonText: '取消', type: 'warning',
      }).then(() => true, () => false);
      if (!confirmed || disposed) return;
      await api.deleteSchedule(task.id);
      notice.value = '任务已删除';
    } else if (action === 'toggle') {
      await api.setScheduleEnabled(task.id, !task.enabled);
      notice.value = task.enabled ? '已暂停定时执行' : '已启用定时执行';
    } else {
      await api.runSchedule(task.id);
      filter.value = task.id;
      notice.value = task.enabled ? '已加入执行队列' : '已加入执行队列，定时规则仍处于暂停状态';
    }
    await refresh();
  } catch (error) {
    actionError.value = error instanceof ApiError ? error.message : '操作未确认，请刷新列表查看任务状态。';
    await refresh();
  } finally {
    saving.value = false;
  }
}

onMounted(refresh);
onUnmounted(() => {
  disposed = true;
  request?.abort();
  draftRequest?.abort();
  clearTimeout(poll);
});
</script>

<template>
  <div class="space-y-4">
    <header class="page-head">
      <div>
        <h1 ref="heading" tabindex="-1">定时任务中心</h1>
        <p>本机后端运行时自动巡检和备份。停机期间错过多个周期，恢复后只补跑一次。</p>
      </div>
      <div class="flex flex-wrap">
        <el-button class="history-jump" @click="history?.focus()"><AppIcon name="history" />执行记录</el-button>
        <el-button :loading="loading" @click="refresh">刷新</el-button>
        <el-button v-if="!editing" type="primary" :disabled="saving" @click="edit()"><AppIcon name="plus" />新建任务</el-button>
      </div>
    </header>
    <p v-if="loadError || actionError" class="panel p-4 text-sm text-[var(--danger)]" role="alert">{{ actionError || loadError }}</p>
    <p v-if="notice || importing" class="text-sm text-[var(--accent)]" role="status">{{ importing ? '正在读取巡检报告…' : notice }}</p>
    <div class="schedule-layout">
      <ScheduleEditor v-if="editing" :key="editing.key"
                      :initial="editing.initial" :copy-of="editing.copyOf" :draft="editing.draft"
                      :busy="saving" :error="editorError"
                      @cancel="closeEditor" @save="save" />
      <section v-else class="panel" aria-label="任务列表">
        <div class="panel-head">
          <h2>任务列表</h2>
          <span v-if="page" class="muted text-sm">{{ page.schedules.filter((item) => item.enabled).length }} 个启用，共 {{ page.schedules.length }} 个</span>
        </div>
        <div v-if="!page" class="empty-state" role="status">{{ loading ? '正在加载…' : '请刷新任务列表' }}</div>
        <div v-else-if="!page.schedules.length" class="empty-state space-y-3">
          <h2 class="font-semibold text-base">还没有定时任务</h2>
          <p>为选定的主机和应用安排巡检，或定期备份 PostgreSQL 数据库。</p>
          <el-button type="primary" @click="edit()">创建第一个任务</el-button>
        </div>
        <article v-for="task in page?.schedules" :key="task.id" class="entry space-y-3">
          <div class="flex flex-wrap items-start justify-between gap-2">
            <div>
              <h3 class="font-semibold text-base">{{ task.name }}</h3>
              <p v-if="task.inspection" class="muted mt-1">{{ describeInspection(task.inspection) }}</p>
              <p v-else class="muted mt-1">
                {{ task.backup?.database_name ? `${task.backup.database_name} · ${task.backup.database}` : '控制台数据库' }} ·
                {{ backupChecks[task.backup?.mode ?? 'archive'] }}，保留 {{ task.retention }} 份{{ task.backup?.replica_directory ? '，配置了异地副本' : '' }}
              </p>
            </div>
            <el-tag :type="active.has(task.id) ? 'primary' : task.enabled ? 'success' : 'info'">
              {{ active.has(task.id) ? statuses[active.get(task.id)!] : task.enabled ? '已启用' : '已暂停' }}
            </el-tag>
          </div>
          <div class="clock-row">
            <strong>{{ describeRule(task.rule) }}</strong>
            <div class="muted">
              <p>{{ task.next_run_at ? `下次 ${inZone(task.next_run_at, task.rule.timezone)}` : '定时已暂停，可单次运行' }}</p>
              <p>{{ task.rule.timezone }}</p>
            </div>
          </div>
          <div class="flex flex-wrap items-center gap-2">
            <el-button :disabled="saving || active.has(task.id)" @click="change(task, 'run')">立即运行</el-button>
            <el-button :disabled="saving || active.has(task.id)" @click="change(task, 'toggle')">{{ task.enabled ? '暂停' : '启用' }}</el-button>
            <el-button text :disabled="saving || active.has(task.id)" @click="edit({ initial: task })">编辑</el-button>
            <el-button v-if="task.inspection" text :disabled="saving" @click="edit({ copyOf: task })">复制为暂停草稿</el-button>
            <el-button text type="danger" :disabled="saving || active.has(task.id)" @click="change(task, 'delete')">删除</el-button>
          </div>
        </article>
      </section>
      <div class="min-w-0 space-y-4">
        <section ref="history" tabindex="-1" class="panel" aria-label="最近执行记录">
          <div class="panel-head">
            <h2>最近执行</h2>
            <select v-model="filter" aria-label="筛选执行记录">
              <option value="">全部任务</option>
              <option v-for="task in page?.schedules" :key="task.id" :value="task.id">{{ task.name }}</option>
            </select>
          </div>
          <p class="muted text-[13px] px-4 pt-3">巡检和备份各保留最近 50 次记录。</p>
          <div v-if="!runs.length" class="empty-state">{{ !page && loading ? '正在读取记录…' : '运行后会在这里显示结果。' }}</div>
          <ol v-else class="history-list">
            <li v-for="run in runs" :key="run.id" class="entry space-y-1">
              <div class="flex flex-wrap items-center justify-between gap-2">
                <strong>{{ run.name }}</strong>
                <span class="state" :data-status="run.status">任务执行{{ statuses[run.status] }}</span>
                <el-tag v-if="hasSeriousProblem(run)" type="danger">存在严重问题</el-tag>
              </div>
              <p class="muted text-[13px]">{{ run.trigger === 'timer' ? '定时' : '手动' }} · {{ run.finished_at ? '结束' : run.started_at ? '开始' : '排队' }}于 {{ inZone(run.finished_at || run.started_at || run.created_at, run.timezone) }} {{ run.timezone }}</p>
              <p>{{ run.message }}</p>
              <p v-if="run.kind === 'backup' && run.mode && (run.status === 'queued' || run.status === 'running')" class="muted text-sm">
                备份模式：{{ backupChecks[run.mode] }}
              </p>
              <p v-if="run.kind === 'backup' && (run.status === 'completed' || run.status === 'failed' || run.status === 'interrupted')" class="text-sm"
                 :class="hasSeriousProblem(run) ? 'text-[var(--danger)]' : 'text-[var(--success)]'">
                文件{{ run.generated === null ? '状态未知' : run.generated ? '已生成' : '未生成' }} ·
                {{ backupChecks[run.mode ?? 'restore'] }}{{ !run.generated || run.verified === null ? '未核验' : run.verified ? '通过' : '未通过' }} ·
                异地副本{{ run.replica_verified === null ? '未配置或旧记录' : run.replica_verified ? '已校验' : '未校验或失败' }}
              </p>
              <p v-if="run.kind === 'backup' && run.verification_details && run.verification_details !== run.message" class="muted text-sm">{{ run.verification_details }}</p>
              <p v-if="run.backup_path" class="mono text-[13px] select-all">{{ run.backup_path }}</p>
              <router-link v-if="run.report_id" :to="{ path: '/inspections', query: { runId: run.report_id } }">查看巡检报告</router-link>
              <p v-else-if="run.kind === 'inspection' && run.status === 'completed'" class="muted">报告已过期</p>
            </li>
          </ol>
        </section>
        <details class="panel restore">
          <summary class="font-semibold">如何恢复 PostgreSQL 备份？</summary>
          <p>在后端所在电脑上按执行记录查找文件。历史路径可能已因保留策略失效。先准备独立的 PostgreSQL 空库。</p>
          <p>对于 .sql 文件，用 psql 连接空库并通过 -f 导入脚本，建议加上 -X -v ON_ERROR_STOP=1。</p>
          <p>对于 .dump 文件，用 pg_restore 将归档还原到空库，或在 pgAdmin 中选择「恢复」并指定自定义格式。解码通过不代表已验证还原。</p>
          <p>核对数据后再切换业务连接。恢复控制台时，请使用原主加密密钥并检查启用的定时任务。避免覆盖正在使用的数据库。</p>
        </details>
      </div>
    </div>
  </div>
</template>

<style scoped>
.schedule-layout { display:grid; grid-template-columns:minmax(0,1fr) minmax(305px,32%); gap:16px; align-items:start }
.entry, .restore { padding:18px 20px; font-size:.875rem; overflow-wrap:anywhere }
.entry + .entry { border-top:1px solid var(--line) }
.clock-row { display:flex; flex-wrap:wrap; align-items:center; gap:8px 18px; padding:12px 14px; background:var(--soft); border-radius:var(--control-radius) }
.clock-row strong { font-size:1.125rem; letter-spacing:-.02em }
.clock-row .muted { font-size:.8125rem }
.history-list { max-height:min(64vh,48rem); overflow:auto; overscroll-behavior:contain }
.history-list a { display:inline-flex; align-items:center; color:var(--accent); min-height:32px }
.history-list a:hover { text-decoration:underline }
.state { font-weight:560; color:var(--accent) }
.state[data-status=completed] { color:var(--success) }
.state[data-status=failed], .state[data-status=interrupted] { color:var(--danger) }
.state[data-status=skipped] { color:var(--warning) }
select { min-height:var(--el-component-size); max-width:min(100%,12rem); padding:6px 10px; background:var(--soft); border-radius:var(--control-radius); font-size:.875rem; color:var(--ink) }
.restore p { margin-top:10px; color:var(--muted) }
@media (min-width:1100px) { .history-jump { display:none } }
@media (max-width:1099px) { .schedule-layout { grid-template-columns:minmax(0,1fr) } }
@media (max-width:767px) { .entry, .restore { padding:14px 16px } .history-list a { min-height:44px } }
</style>
