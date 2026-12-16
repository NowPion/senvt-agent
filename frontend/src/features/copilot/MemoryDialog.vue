<script setup lang="ts">
import { computed, nextTick, reactive, ref, shallowRef, watch } from 'vue';
import { ElMessage, type InputInstance } from 'element-plus';
import { api } from '../../app/api';
import { ApiError } from '../../shared/api/http';
import { localTime } from '../incidents/labels';
import { memoryLabels, type CopilotSessionRead, type MemoryInput, type MemoryItem, type MemoryKind, type MemorySource } from './types';

const props = defineProps<{ source?: MemorySource; referenceId?: string; sessions: CopilotSessionRead[] }>();
const emit = defineEmits<{ close: []; changed: [id: string] }>();
const pending = ref<'' | 'load' | 'save' | 'delete'>('');
const failure = ref('');
const items = shallowRef<MemoryItem[]>([]);
const search = ref('');
const reference = ref(props.referenceId);
const confirming = ref('');
const editing = shallowRef<MemoryItem>();
const topicInput = ref<InputInstance>();
const draft = reactive({ kind: 'note' as MemoryKind, topic: '', detail: '', schema_name: '', table: '', column: '', confirmed: false });
const title = computed(() => props.source ? '纠正 / 记住' : editing.value ? '编辑记忆' : '管理记忆');
const sessionTitles = computed(() => new Map(props.sessions.map(item => [item.id, item.title])));
function fieldPath(item: MemoryItem) {
  return [item.schema_name, item.table, item.column].filter(Boolean).join('.');
}
const visible = computed(() => {
  if (reference.value) return items.value.filter(item => item.id === reference.value);
  const query = search.value.trim().toLowerCase();
  if (!query) return items.value;
  return items.value.filter(item => [item.topic, item.detail, item.target_label, memoryLabels[item.kind], fieldPath(item),
    item.session_id, sessionTitles.value.get(item.session_id), item.source_id].some(value => value?.toLowerCase().includes(query)));
});

async function run(action: 'load' | 'save' | 'delete', request: () => Promise<void>) {
  if (pending.value) return;
  pending.value = action;
  failure.value = '';
  try {
    await request();
  } catch (error) {
    failure.value = error instanceof ApiError && error.status === 409 && error.message === '已存在'
      ? '同一目标已有同主题记忆，请修改主题或在管理记忆中编辑。'
      : error instanceof Error ? error.message : '请求失败，请重试。';
  } finally {
    pending.value = '';
  }
}

function load() {
  void run('load', async () => { items.value = await api.listCopilotMemories(); });
}
if (!props.source) load();

function edit(item: MemoryItem) {
  failure.value = '';
  editing.value = item;
  draft.kind = item.kind;
  draft.topic = item.topic;
  draft.detail = item.detail;
  draft.schema_name = item.schema_name ?? '';
  draft.table = item.table ?? '';
  draft.column = item.column ?? '';
  draft.confirmed = false;
  nextTick(() => topicInput.value?.focus());
}
watch(() => draft.kind, () => { draft.confirmed = false; failure.value = ''; });

// Only manual input is writable. Never spread a message, saved row or form state into the request.
const payload = computed<MemoryInput | undefined>(() => {
  const kind = editing.value?.kind ?? draft.kind;
  const topic = draft.topic.trim();
  const detail = draft.detail.trim();
  if (topic.length < 2 || topic.length > 48 || detail.length < 2 || detail.length > 240) return;
  if (kind === 'case' && (!draft.confirmed || (!editing.value && !props.source?.target.can_save_case))) return;
  if (kind !== 'term') return { kind, topic, detail };
  const schema_name = draft.schema_name.trim();
  const table = draft.table.trim();
  const column = draft.column.trim();
  if (!schema_name || !table || (!editing.value && !props.source?.target.database)) return;
  return { kind, topic, detail, schema_name, table, ...(column && { column }) };
});

function save() {
  const input = payload.value;
  if (!input) return;
  void run('save', async () => {
    if (props.source) {
      const saved = await api.createCopilotMemory(props.source.sessionId, props.source.messageId, input);
      emit('changed', saved.id);
      emit('close');
    } else if (editing.value) {
      const updated = await api.updateCopilotMemory(editing.value.id, input);
      items.value = items.value.map(item => item.id === updated.id ? updated : item);
      emit('changed', updated.id);
      reference.value = undefined;
      editing.value = undefined;
    }
    ElMessage.success('记忆已保存');
  });
}

function remove(id: string) {
  if (confirming.value !== id) return;
  void run('delete', async () => {
    await api.deleteCopilotMemory(id);
    emit('changed', id);
    items.value = items.value.filter(item => item.id !== id);
    confirming.value = '';
    reference.value = undefined;
    ElMessage.success('记忆已删除');
  });
}
</script>

<template>
  <el-dialog :model-value="true" :title="title" width="min(580px, 94vw)" top="7vh" :close-on-click-modal="false"
    :show-close="!pending || pending === 'load'" :close-on-press-escape="!pending || pending === 'load'" @close="emit('close')">
    <div class="memory space-y-3 [overflow-wrap:anywhere]" :aria-busy="!!pending">
      <p class="muted text-xs leading-relaxed">
        仅录入非敏感信息，不会自动保存回复或工具输出原文。删除来源会话会一并删除其记忆。
        在「回答偏好」中启用参考后，才会向模型提供同一目标的相关记忆。
        <template v-if="!source && !editing">复盘经验请在「AI 自动化」的故障复盘详情中采纳或撤回。</template>
      </p>
      <p v-if="failure" role="alert" class="text-[var(--danger)]">{{ failure }}</p>
      <form v-if="source || editing" class="space-y-3" autocomplete="off" @submit.prevent="save">
        <div class="flex flex-wrap items-center justify-between gap-2">
          <span>目标 · <strong>{{ source?.target.label ?? editing?.target_label }}</strong></span>
          <el-tag v-if="editing">{{ memoryLabels[editing.kind] }}</el-tag>
          <select v-else v-model="draft.kind" aria-label="记忆类型" :disabled="!!pending">
            <option value="note">长期备注</option>
            <option value="correction">纠正</option>
            <option v-if="source?.target.can_save_case" value="case">故障经验</option>
            <option v-if="source?.target.database" value="term">业务术语</option>
          </select>
        </div>
        <p v-if="draft.kind === 'correction'" class="text-[var(--warning)]">纠正会替换同一目标下同主题的备注或纠正。</p>
        <div class="space-y-1">
          <label for="memory-topic">主题（2–48 字）</label>
          <el-input id="memory-topic" ref="topicInput" v-model="draft.topic" aria-label="记忆主题" aria-describedby="topic-hint"
            placeholder="如支付网关、订单金额" maxlength="48" show-word-limit :disabled="!!pending" />
          <p id="topic-hint" class="muted text-xs">主题用于匹配问题中的关键词。<template v-if="draft.kind === 'note' || draft.kind === 'correction'">填「通用偏好」可在启用参考时，每次都提供给同一目标。</template></p>
        </div>
        <fieldset v-if="draft.kind === 'term'" class="space-y-1">
          <legend class="muted text-xs">MySQL 填库名，PostgreSQL 填模式名（如 public）。请分别填写实际的表名、列名。</legend>
          <div class="grid gap-2 sm:grid-cols-3">
            <label>库名 / 模式名<el-input v-model="draft.schema_name" aria-label="模式名" :disabled="!!pending" /></label>
            <label>表名<el-input v-model="draft.table" aria-label="表名" :disabled="!!pending" /></label>
            <label>列名（可选）<el-input v-model="draft.column" aria-label="列名" :disabled="!!pending" /></label>
          </div>
        </fieldset>
        <div class="space-y-1">
          <label for="memory-detail">内容（2–240 字）</label>
          <el-input id="memory-detail" v-model="draft.detail" type="textarea" :rows="4" aria-label="记忆内容" maxlength="240"
            placeholder="手动输入已核实的简短说明，请勿包含凭据、日志或业务明细" show-word-limit :disabled="!!pending" />
        </div>
        <label v-if="draft.kind === 'case'" class="flex items-center gap-2">
          <input v-model="draft.confirmed" type="checkbox" aria-label="已人工确认故障经验" :disabled="!!pending" />我已人工确认这条故障经验
        </label>
        <div class="flex flex-wrap justify-end gap-2">
          <el-button :disabled="!!pending" @click="source ? emit('close') : (editing = undefined); failure = ''">取消</el-button>
          <el-button type="primary" native-type="submit" :loading="pending === 'save'" :disabled="!payload || !!pending">保存记忆</el-button>
        </div>
      </form>
      <p v-else-if="pending === 'load'" role="status" class="muted">正在加载记忆…</p>
      <el-button v-else-if="failure && !items.length" aria-label="重试加载记忆" @click="load">重试</el-button>
      <template v-else>
        <div v-if="reference" class="flex items-center justify-between gap-2">
          <span>本轮引用的记忆</span>
          <el-button link type="primary" aria-label="查看全部记忆" :disabled="!!confirming" @click="reference = undefined">查看全部记忆</el-button>
        </div>
        <el-input v-else v-model="search" type="search" aria-label="搜索记忆" placeholder="搜索主题、内容、目标或来源" clearable :disabled="!!confirming" />
        <p v-if="!visible.length" class="empty-state" role="status">
          {{ reference ? '这条历史参考已不存在。' : items.length ? '没有匹配的记忆。' : '暂无记忆，可在助手回复下点击「纠正 / 记住」。' }}
        </p>
        <ul v-else class="memory-list" aria-label="长期记忆">
          <li v-for="item in visible" :key="item.id" class="space-y-1">
            <div class="flex flex-wrap items-center gap-x-2 gap-y-1">
              <el-tag size="small">{{ memoryLabels[item.kind] }}</el-tag>
              <strong>{{ item.topic }}</strong>
              <span class="muted text-xs">目标 · {{ item.target_label }}</span>
            </div>
            <code v-if="item.kind === 'term'" class="block text-xs text-[var(--accent)]">{{ fieldPath(item) }}</code>
            <p class="whitespace-pre-wrap">{{ item.detail }}</p>
            <p class="muted text-xs" :title="item.session_id">来源会话 · {{ sessionTitles.get(item.session_id) || item.session_id }} · 回答 {{ item.source_id }}</p>
            <div class="flex flex-wrap items-center justify-between gap-x-3">
              <time class="muted text-xs" :datetime="item.updated_at">{{ localTime(item.updated_at) }}</time>
              <div v-if="confirming === item.id" class="flex flex-wrap items-center gap-2">
                <span>确认删除这条记忆？</span>
                <el-button size="small" aria-label="取消删除" :disabled="!!pending" @click="confirming = ''; failure = ''">取消</el-button>
                <el-button size="small" type="danger" aria-label="确认删除记忆" :loading="pending === 'delete'" @click="remove(item.id)">确认删除</el-button>
              </div>
              <div v-else class="flex gap-3">
                <el-button link type="primary" :aria-label="`编辑记忆 ${item.topic}`" :disabled="!!confirming" @click="edit(item)">编辑</el-button>
                <el-button link type="danger" :aria-label="`删除记忆 ${item.topic}`" :disabled="!!confirming" @click="confirming = item.id">删除</el-button>
              </div>
            </div>
          </li>
        </ul>
      </template>
    </div>
  </el-dialog>
</template>

<style scoped>
.memory select { min-height:var(--el-component-size); padding:4px 10px; background:var(--soft); color:var(--ink); border:1px solid var(--line); border-radius:var(--control-radius) }
.memory-list { max-height:52dvh; overflow-y:auto; overscroll-behavior:contain; padding:0 6px }
.memory-list li { padding:12px 0 }
.memory-list li + li { border-top:1px solid var(--line) }
</style>
