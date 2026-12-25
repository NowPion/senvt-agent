<script setup lang="ts">
import { nextTick, onBeforeUnmount, reactive, ref, shallowRef } from 'vue';
import { api } from '../../app/api';
import { ApiError } from '../../shared/api/http';
import type { ApplicationRead } from '../applications/types';
import type { ReleasePayload, ReleasePreview, ReleaseReceipt } from './types';
import type { DeployWorkspace } from './deployWorkspace';
import { pickSafePrefillArtifact } from './deployPrefill';
import { prepareRelease, sampleManifest, type VariablePair } from './releaseDraft';
import HealthResult from './HealthResult.vue';

const props = defineProps<{ app: ApplicationRead; target: string }>();
const emit = defineEmits<{ close: []; busy: [value: boolean]; released: [release: ReleaseReceipt]; failed: [] }>();
const sourceVersion = ref<number | null>(null);
const skippedRedactions = ref(false);
const groups = reactive([
  { label: '环境变量', secret: false, rows: [] as VariablePair[] },
  { label: '加密密钥', secret: true, rows: [] as VariablePair[] },
]);
const note = ref('');
const editorEl = ref<HTMLDivElement>();
const termEl = ref<HTMLDivElement>();
const workspace = shallowRef<DeployWorkspace>();
const editorError = ref('');
const draftError = ref('');
const draft = shallowRef<{ payload: ReleasePayload; preview: ReleasePreview }>();
const reviewing = ref(false);
const needsRefresh = ref(false);
const baseline = ref(props.app.active_version);
let historyChanged = false;
const deploying = ref(false);
const result = shallowRef<ReleaseReceipt>();
const deployError = ref('');
const empty = ref(true);
const lifetime = new AbortController();
let stream: AbortController | undefined;
let editorListener: { dispose(): void } | undefined;

async function openEditor() {
  editorError.value = '';
  try {
    const [{ openWorkspace }, candidate] = await Promise.all([
      import('./deployWorkspace'), baseline.value ? api.getReleasePrefill(props.app.id, lifetime.signal) : null,
    ]);
    if (lifetime.signal.aborted || !editorEl.value || !termEl.value) return;
    const prefill = pickSafePrefillArtifact(candidate ? [candidate] : [], '');
    sourceVersion.value = prefill.sourceVersion;
    skippedRedactions.value = prefill.hadRedactedLatest || (prefill.sourceVersion ?? 0) < baseline.value;
    empty.value = !prefill.content;
    const session = openWorkspace(editorEl.value, termEl.value, prefill.content);
    workspace.value = session;
    editorListener = session.yaml.onDidChangeModelContent(() => {
      empty.value = session.yaml.getModel()?.getValueLength() === 0;
      draftError.value = '';
    });
  } catch (reason) {
    if (!lifetime.signal.aborted) editorError.value = reason instanceof Error ? reason.message : '无法加载编辑器';
  }
}

async function refreshBaseline() {
  reviewing.value = true;
  try {
    const latest = (await api.listApps()).find(app => app.id === props.app.id);
    if (lifetime.signal.aborted) return;
    if (!latest) throw new Error('应用已被删除，无法继续发布');
    baseline.value = latest.active_version;
    needsRefresh.value = false;
    historyChanged = true;
    draftError.value = '';
  } catch (reason) {
    if (!lifetime.signal.aborted) draftError.value = reason instanceof Error ? reason.message : '无法更新版本基线';
  } finally {
    if (!lifetime.signal.aborted) reviewing.value = false;
  }
}

async function review() {
  if (!workspace.value || reviewing.value || deploying.value || result.value) return;
  const prepared = prepareRelease(workspace.value.yaml.getValue(), groups[0].rows, groups[1].rows, note.value);
  draftError.value = prepared.error || '';
  if (!prepared.payload) return;
  const payload = { ...prepared.payload, expected_active_version: baseline.value };
  reviewing.value = true;
  workspace.value.yaml.updateOptions({ readOnly: true });
  try {
    const preview = await api.previewRelease(props.app.id, payload, lifetime.signal);
    if (!lifetime.signal.aborted) draft.value = { payload, preview };
  } catch (reason) {
    if (lifetime.signal.aborted) return;
    needsRefresh.value = reason instanceof ApiError && reason.status === 409;
    draftError.value = reason instanceof Error ? reason.message : '预检失败，请重新核对应用和清单';
  } finally {
    if (!lifetime.signal.aborted) {
      reviewing.value = false;
      workspace.value.yaml.updateOptions({ readOnly: false });
    }
  }
}

async function submit() {
  const session = workspace.value;
  const payload = draft.value?.payload;
  if (!session || !payload || deploying.value) return;
  const active = new AbortController();
  stream = active;
  draft.value = undefined;
  deploying.value = true;
  emit('busy', true);
  deployError.value = '';
  session.yaml.updateOptions({ readOnly: true });
  session.log(`开始发布 ${props.app.slug} · ${props.app.env}`);
  try {
    const release = await api.deployReleaseStream(props.app.id, payload, (line) => {
      if (stream === active && !active.signal.aborted) session.log(line);
    }, active.signal);
    active.signal.throwIfAborted();
    result.value = release;
    historyChanged = false;
    emit('released', release);
    session.log(`v${release.version} · ${release.status}`);
    for (const group of groups) group.rows.length = 0;
  } catch (reason) {
    if (lifetime.signal.aborted) return;
    historyChanged = true;
    needsRefresh.value = true;
    deployError.value = active.signal.aborted ? '已停止接收日志，服务端可能仍在执行发布。'
      : reason instanceof Error ? reason.message : '无法获取发布结果';
    session.log(deployError.value);
    session.yaml.updateOptions({ readOnly: false });
  } finally {
    stream = undefined;
    if (!lifetime.signal.aborted) {
      deploying.value = false;
      emit('busy', false);
      await nextTick();
      if (!lifetime.signal.aborted) termEl.value?.scrollIntoView?.({ block: 'nearest' });
    }
  }
}

function close() {
  if (historyChanged) emit('failed');
  emit('close');
}

onBeforeUnmount(() => {
  lifetime.abort();
  stream?.abort();
  editorListener?.dispose();
  workspace.value?.dispose();
});
</script>

<template>
  <el-drawer
    :model-value="true" title="发布新版本" size="min(780px, 100vw)" append-to-body
    :close-on-click-modal="false" :close-on-press-escape="!deploying" :show-close="!deploying"
    @opened="openEditor" @close="close"
  >
    <div class="space-y-4 text-sm [overflow-wrap:anywhere]">
      <div class="rounded-lg bg-[var(--canvas)] p-3">
        <strong>{{ app.name }} · {{ app.env.toUpperCase() }}</strong>
        <span class="muted ml-2">{{ baseline ? `当前 v${baseline}` : '首次发布' }}</span>
        <p class="mono mt-1">{{ target }}</p>
      </div>
      <el-alert
        v-if="skippedRedactions" type="warning" :closable="false"
        title="已跳过含脱敏值的成功版本。请核对清单来源，并在加密密钥中补齐敏感值。"
      />
      <div>
        <div class="mb-2 flex flex-wrap items-center justify-between gap-2">
          <h3 class="font-semibold">YAML 清单 {{ sourceVersion ? `· 取自 v${sourceVersion}` : '' }}</h3>
          <el-button
            v-if="empty && workspace" :disabled="deploying || !!result" @click="workspace?.yaml.setValue(sampleManifest(app))"
          >插入示例</el-button>
        </div>
        <p v-if="editorError" role="alert" class="text-[var(--danger)]">
          编辑器加载失败 · {{ editorError }} <el-button @click="openEditor">重试</el-button>
        </p>
        <p v-else-if="!workspace" role="status" class="muted">正在加载 YAML 编辑器…</p>
        <div ref="editorEl" class="h-64 overflow-hidden rounded-lg border border-[var(--line)]" />
      </div>
      <template v-if="!result">
        <p class="muted text-[13px]">历史版本中的环境变量和密钥不会自动带入，请补全本次发布所需的值。</p>
        <section v-for="group in groups" :key="group.label" class="space-y-2">
          <div class="flex items-center justify-between gap-2">
            <h3 class="font-semibold">{{ group.label }}</h3>
            <el-button :disabled="deploying || reviewing" @click="group.rows.push({ key: '', value: '' })">添加{{ group.label }}</el-button>
          </div>
          <div v-for="(row, i) in group.rows" :key="i" class="grid grid-cols-[1fr_1fr_auto] gap-2">
            <el-input v-model="row.key" :disabled="deploying || reviewing" :aria-label="`${group.label}名称 ${i + 1}`" placeholder="变量名" />
            <el-input
              v-model="row.value" :type="group.secret ? 'password' : 'text'" :show-password="group.secret"
              :disabled="deploying || reviewing" :aria-label="`${group.label}值 ${i + 1}`" placeholder="变量值" autocomplete="off"
            />
            <el-button :disabled="deploying || reviewing" @click="group.rows.splice(i, 1)">移除</el-button>
          </div>
        </section>
        <label class="block">
          <span class="mb-2 block font-semibold">发布说明</span>
          <el-input v-model="note" :disabled="deploying || reviewing" placeholder="记录变更原因，请勿填写密钥" />
        </label>
        <el-alert v-if="draftError" type="error" :title="draftError" :closable="false" />
        <el-button v-if="needsRefresh" type="primary" :loading="reviewing" @click="refreshBaseline">保留草稿并刷新当前版本</el-button>
        <el-button v-else type="primary" :disabled="!workspace || empty" :loading="deploying || reviewing" @click="review">
          {{ deploying ? '发布中' : reviewing ? '预检中' : '预检并查看差异' }}
        </el-button>
      </template>
      <div v-if="result" class="space-y-2" role="status">
        <strong :class="result.status === 'succeeded' && result.health?.healthy ? 'text-[var(--success)]' : ''">
          v{{ result.version }} {{ result.status === 'succeeded' ? '已下发' : '发布未成功' }}
        </strong>
        <HealthResult label="发布后检查" :check="result.health" />
      </div>
      <el-alert v-if="deployError" type="warning" title="发布结果未确认，请先核对发布历史，避免重复提交" :description="deployError" :closable="false" />
      <div>
        <h3 class="mb-2 font-semibold">实时发布日志</h3>
        <div class="overflow-hidden rounded-lg bg-[#152a3a] p-3"><div ref="termEl" /></div>
      </div>
    </div>
    <template #footer>
      <div v-if="deploying" class="flex flex-wrap items-center justify-end gap-2">
        <span class="muted text-sm">停止等待只会断开日志，不会取消已接收的发布。</span>
        <el-button @click="stream?.abort()">停止等待</el-button>
      </div>
      <el-button v-else @click="close">{{ result || deployError ? '返回发布历史' : '关闭' }}</el-button>
    </template>
    <el-dialog
      v-if="draft" :model-value="true" title="确认发布" width="min(640px, 94vw)" append-to-body
      :close-on-click-modal="false" @close="draft = undefined"
    >
      <div class="space-y-2 leading-6 [overflow-wrap:anywhere]">
        <strong>{{ app.name }} · {{ app.env.toUpperCase() }} · {{ target }}</strong>
        <p>{{ baseline ? `将替换当前版本 v${baseline}` : '将首次部署此应用' }}，并立即在目标上执行。</p>
        <p>本次传入 {{ groups[0].rows.length }} 个环境变量和 {{ groups[1].rows.length }} 个密钥，旧值不会自动继承。</p>
        <p v-for="(flag, key) in draft.preview.secret_change_flags" :key="key" class="text-sm">
          {{ key }} · {{ !(key in draft.payload.secret_vars) ? '将移除' : flag === '<SECRET_CHANGED>' ? '新增或变更' : '未变更' }}
        </p>
        <pre v-if="draft.preview.artifact_unified_diff" class="code-panel max-h-64">{{ draft.preview.artifact_unified_diff }}</pre>
        <p v-else class="muted">清单与当前版本相同，请核对环境变量与密钥。</p>
      </div>
      <template #footer>
        <el-button @click="draft = undefined">返回编辑</el-button>
        <el-button type="primary" @click="submit">确认发布</el-button>
      </template>
    </el-dialog>
  </el-drawer>
</template>
