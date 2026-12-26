<script setup lang="ts">
import { computed, onBeforeUnmount, ref, shallowRef, watch } from 'vue';
import { onBeforeRouteLeave, onBeforeRouteUpdate } from 'vue-router';
import { api } from '../../app/api';
import { downloadText } from '../../shared/download';
import { localTime } from '../../shared/time';
import type { HostRead } from '../assets/types';
import type { ApplicationRead } from '../applications/types';
import type { ProjectFile, ProjectTarget, ProjectText } from './api';

const props = defineProps<{ app: ApplicationRead; host: HostRead; target: ProjectTarget; stale: boolean }>();
const emit = defineEmits<{ writing: [state: boolean]; dirty: [state: boolean] }>();
const files = shallowRef<ProjectFile[]>();
const previous = shallowRef<ProjectText>();
const backup = ref('');
const name = ref('');
const draft = ref('');
const editing = ref(false);
const busy = ref('');
const error = ref('');
const notice = ref('');
const confirm = ref(false);
const picker = ref<HTMLInputElement>();
const root = computed(() => `/opt/senvt/apps/${props.app.slug}/shared`);
const restore = computed(() => previous.value?.history.find(row => row.id === backup.value));
const bytes = computed(() => new TextEncoder().encode(draft.value).byteLength);
const changed = computed(() => editing.value && (previous.value ? previous.value.content !== draft.value : !!(name.value || draft.value)));
const action = computed(() => restore.value ? '恢复备份' : previous.value ? '保存修改' : '创建文件');
const request = new AbortController();
watch(changed, value => emit('dirty', value));
watch(() => props.stale, stale => {
  if (!stale) return;
  confirm.value = false;
  if (busy.value !== 'save') request.abort();
});
onBeforeUnmount(() => { request.abort(); emit('dirty', false); });
onBeforeRouteLeave(() => busy.value !== 'save');
onBeforeRouteUpdate(() => busy.value !== 'save');

async function load() {
  busy.value = 'list';
  error.value = notice.value = '';
  try {
    const result = await api.projectFiles(props.app.id, props.target, request.signal);
    if (!props.stale) files.value = result.files;
  } catch (e) { if (!props.stale) error.value = e instanceof Error ? e.message : '目录读取失败'; }
  finally { busy.value = ''; }
}
function clear() {
  editing.value = false;
  previous.value = undefined;
  name.value = draft.value = backup.value = error.value = notice.value = '';
}
function create() {
  clear();
  editing.value = true;
}
async function read(nameToRead: string) {
  clear();
  busy.value = 'reading';
  try {
    const file = await api.readProjectFile(props.app.id, { ...props.target, name: nameToRead }, request.signal);
    if (props.stale) return;
    name.value = nameToRead;
    previous.value = file;
    draft.value = file.content;
    editing.value = true;
  } catch (e) { if (!props.stale) error.value = e instanceof Error ? e.message : '读取文件失败'; }
  finally { busy.value = ''; }
}
async function upload(event: Event) {
  const input = event.target as HTMLInputElement;
  const file = input.files?.[0];
  input.value = '';
  if (!file) return;
  if (file.size > 131072) { error.value = '请选择不超过 128 KiB 的文件'; return; }
  busy.value = 'upload';
  try {
    const text = new TextDecoder('utf-8', { fatal: true }).decode(await file.arrayBuffer());
    if (!previous.value) {
      create();
      name.value = file.name;
    }
    draft.value = text;
    notice.value = '已载入本地文件，确认前不会写入主机。';
  } catch { error.value = '无法读取，请使用 UTF-8 文本'; }
  finally { busy.value = ''; }
}
function download() {
  if (!previous.value) return;
  downloadText(name.value, [previous.value.content]);
}
async function save() {
  if (props.stale || !confirm.value || busy.value) return;
  const filename = name.value;
  busy.value = 'save';
  error.value = notice.value = '';
  emit('writing', true);
  try {
    const change = restore.value ? { restore_id: restore.value.id } : { content: draft.value };
    const result = await api.saveProjectFile(props.app.id, {
      ...props.target, name: filename, expected: previous.value?.digest ?? null, confirmed: true, ...change,
    }, request.signal);
    if (request.signal.aborted || props.stale) return;
    files.value = [...(files.value ?? []).filter(item => item.name !== filename), result].sort((a, b) => a.name.localeCompare(b.name));
    confirm.value = false;
    await read(filename);
    if (!error.value && previous.value?.digest === result.digest) notice.value = '写入完成，已读回核对。未重新加载服务。';
    else error.value = '写入已返回，读回核对未通过，请重新读取文件。';
  } catch (e) { error.value = e instanceof Error ? e.message : '写入未确认，请重新核对文件'; }
  finally {
    confirm.value = false;
    busy.value = '';
    emit('writing', false);
  }
}
</script>

<template>
  <section class="panel [overflow-wrap:anywhere]">
    <header class="panel-head"><h2>共享配置</h2>
      <el-button :loading="busy === 'list'" :disabled="stale || !!busy || changed" @click="load">读取文件列表</el-button>
    </header>
    <div class="space-y-4 p-4">
      <p class="mono text-sm">{{ root }}</p>
      <p class="muted text-sm">支持 conf、ini、toml、yaml、yml、json、txt、properties 和 xml。仅限 128 KiB 以内的 UTF-8 文本。请勿存入凭据。</p>
      <p v-if="error" role="alert" class="text-[var(--danger)]">{{ error }}</p>
      <p v-if="notice" role="status" class="text-[var(--success)]">{{ notice }}</p>
      <template v-if="files">
        <div v-if="!stale" class="flex flex-wrap gap-2 items-center">
          <el-button :disabled="!!busy || changed" @click="create">新建文件</el-button>
          <el-button :disabled="!!busy || changed || !!backup" @click="picker?.click()">{{ previous ? '从本地替换内容' : '上传文本' }}</el-button>
          <input ref="picker" type="file" hidden @change="upload" />
        </div>
        <div v-if="!stale && files.length" class="list">
          <button v-for="file in files" :key="file.name" :disabled="!!busy || changed" :aria-pressed="file.name === name" @click="read(file.name)">
            <strong>{{ file.name }}</strong><span class="muted text-xs">{{ file.size }} B</span>
          </button>
        </div>
        <p v-else-if="!stale" class="muted">暂无可编辑文件。首次创建时会在现有项目目录下建立 shared。</p>
        <p v-if="busy === 'reading'" role="status">正在读取…</p>
        <template v-if="editing && (!stale || changed)">
          <div v-if="previous" class="flex items-center flex-wrap gap-3">
            <strong>{{ name }}</strong><el-button :disabled="!!busy" @click="download">下载原文件</el-button>
          </div>
          <input v-else v-model="name" class="control" aria-label="文件名" maxlength="110" placeholder="文件名，例如 web.conf" :disabled="stale || !!busy" />
          <select v-if="previous?.history.length" v-model="backup" aria-label="恢复历史备份" class="control" :disabled="!!busy || changed">
            <option value="">当前内容 · 查看历史备份</option>
            <option v-for="item in previous.history" :key="item.id" :value="item.id">恢复至 {{ localTime(item.created_at) }} 修改前 · {{ item.digest.slice(0, 12) }}</option>
          </select>
          <textarea v-model="draft" class="control mono" rows="9" spellcheck="false" aria-label="配置内容" :readonly="stale || !!busy || !!backup" />
          <p class="muted text-sm">当前内容 {{ bytes }} B · 保存前会加密备份原文件，保留最近 10 份。选择恢复后将替换当前内容。</p>
          <p v-if="bytes > 131072" role="alert" class="text-[var(--danger)]">内容超过 128 KiB</p>
          <div class="flex flex-wrap gap-2">
            <el-button type="primary" :disabled="stale || !!busy || !name || (!changed && !restore) || bytes > 131072" @click="confirm = true">{{ action }}</el-button>
            <el-button :disabled="!!busy" @click="clear">{{ changed ? '放弃修改' : '关闭文件' }}</el-button>
          </div>
        </template>
      </template>
    </div>
    <el-dialog v-model="confirm" :title="`确认${action}`" width="min(92vw, 570px)" :close-on-click-modal="false" :close-on-press-escape="!busy" :show-close="!busy">
      <div class="space-y-3 [overflow-wrap:anywhere]">
        <strong>{{ host.name }} · {{ host.ip }}:{{ host.port }} · {{ app.env }} · v{{ target.version }}</strong>
        <p>{{ root }}/{{ name }}</p>
        <p v-if="restore">恢复至 {{ localTime(restore.created_at) }} 修改前的内容 · SHA-256 {{ restore.digest }}</p>
        <pre v-else class="code-panel max-h-64 overflow-auto">{{ draft }}</pre>
        <p>写入后请单独核实应用是否需要重新加载配置。</p>
      </div>
      <template #footer>
        <el-button :disabled="!!busy" @click="confirm = false">取消</el-button>
        <el-button type="primary" :loading="!!busy" @click="save">确认写入</el-button>
      </template>
    </el-dialog>
  </section>
</template>

<style scoped>
.list { display:grid; grid-template-columns:repeat(auto-fit,minmax(min(220px,100%),1fr)); gap:8px; max-height:260px; overflow:auto }
.list button, .control { width:100%; min-width:0; min-height:44px; border-radius:var(--control-radius); padding:10px 12px; background:var(--soft); color:var(--ink); font-size:.875rem }
.list button { display:flex; gap:12px; justify-content:space-between; text-align:left; align-items:center }
.list button[aria-pressed=true] { color:var(--accent); background:var(--selection) }
.list span { flex:none }
textarea { resize:vertical; line-height:1.65 }
</style>
