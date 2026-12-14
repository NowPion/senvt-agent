<script setup lang="ts">
import { ref } from 'vue';
import type { Overview } from './types';
import { handoverText } from './handover';
import AppIcon from '../../shared/AppIcon.vue';

const props = defineProps<{ data: Overview; env: string; stale: boolean }>();
const open = ref(false);
const text = ref('');
const feedback = ref('');
const filename = ref('');
const editor = ref<HTMLTextAreaElement>();

function prepare() {
  const { data, env } = props;
  text.value = handoverText(data, env);
  filename.value = `handover-${env || 'all'}-${data.updated_at.slice(0, 16).replace(':', '-')}.txt`;
  feedback.value = '';
  open.value = true;
}

async function copy() {
  const snapshot = text.value;
  try {
    await navigator.clipboard.writeText(snapshot);
    if (snapshot === text.value) feedback.value = '交班摘要已复制';
  } catch {
    editor.value?.focus();
    editor.value?.select();
    feedback.value = '浏览器未允许复制，请手动复制选中的文字或下载文本。';
  }
}

function download() {
  const url = URL.createObjectURL(new Blob([text.value], { type: 'text/plain;charset=utf-8' }));
  const link = document.createElement('a');
  link.href = url;
  link.download = filename.value;
  link.click();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}
</script>

<template>
  <button class="handover" :disabled="stale" :title="stale ? '请先刷新值班数据' : '按当前环境生成交班摘要'" @click="prepare">
    <AppIcon name="logs" />交班摘要
  </button>
  <el-dialog v-model="open" title="交班摘要" width="690px" top="7vh" append-to-body :close-on-click-modal="false" @closed="text = ''">
    <p id="handover-hint" class="muted text-sm mb-3">按生成时的环境汇总全部待办，不受搜索和分类影响。请核对内容并补充交接事项，关闭后不保留修改。</p>
    <textarea ref="editor" v-model="text" aria-label="交班内容" aria-describedby="handover-hint" @input="feedback = ''" />
    <p v-if="feedback" class="mt-2 text-sm" role="status">{{ feedback }}</p>
    <template #footer>
      <el-button @click="open = false">关闭</el-button>
      <el-button :disabled="!text.trim()" @click="download">下载文本</el-button>
      <el-button type="primary" :disabled="!text.trim()" @click="copy">复制摘要</el-button>
    </template>
  </el-dialog>
</template>

<style scoped>
.handover { display:inline-flex; align-items:center; gap:5px; min-height:44px; color:var(--accent); font-size:.875rem; font-weight:550 }
.handover:hover:not(:disabled) { text-decoration:underline }
.handover:disabled { color:var(--muted) }
.handover .app-icon { font-size:1.125rem }
textarea { display:block; width:100%; height:clamp(200px,49dvh,580px); padding:15px; border-radius:var(--control-radius); color:var(--ink); background:var(--soft); font-size:1rem; line-height:1.7; resize:vertical }
</style>
