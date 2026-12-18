<script setup lang="ts">
import { onBeforeUnmount, ref, shallowRef } from 'vue';
import { api } from '../../app/api';
import { ApiError } from '../../shared/api/http';
import type { K8sClusterRead } from './types';

const props = defineProps<{ cluster: K8sClusterRead }>();
const emit = defineEmits<{ close: []; saved: [] }>();
const token = ref('');
const error = ref('');
const pending = shallowRef<AbortController>();

function close() {
  if (pending.value) return;
  token.value = '';
  emit('close');
}
onBeforeUnmount(() => {
  token.value = '';
  pending.value?.abort();
});
async function save() {
  if (pending.value || !token.value.trim() || !props.cluster.can_update_token) return;
  const request = new AbortController();
  pending.value = request;
  error.value = '';
  try {
    const result = await api.updateDiagnosticToken(props.cluster.id, token.value, request.signal);
    if (request.signal.aborted) return;
    if (result.id !== props.cluster.id) throw new Error();
    emit('saved');
  } catch (reason) {
    if (!request.signal.aborted) error.value = reason instanceof ApiError && [400, 403, 404, 409, 422, 502, 504].includes(reason.status)
      ? reason.message : '没有收到更新确认，请先检查连接与权限。';
  } finally {
    token.value = '';
    pending.value = undefined;
  }
}
</script>

<template>
  <el-dialog :model-value="true" title="更新诊断令牌" width="min(480px, 94vw)" :show-close="!pending"
    :close-on-click-modal="false" :close-on-press-escape="!pending" @close="close">
    <div class="space-y-3">
      <p class="font-semibold break-all">{{ cluster.name }} · {{ cluster.env.toUpperCase() }}</p>
      <p class="muted text-sm break-words">命名空间：{{ cluster.allowed_namespaces.join('、') }}</p>
      <p class="text-sm leading-relaxed">仅向已登记的集群验证新令牌。逐个检查命名空间，所查权限符合要求后才替换诊断令牌，不更改执行凭据。</p>
      <label class="block text-sm">新诊断令牌
        <el-input v-model="token" class="mt-1" aria-label="新诊断令牌" type="password" autocomplete="new-password"
          placeholder="只填令牌，不含 Bearer 前缀" :disabled="!!pending" :spellcheck="false" />
      </label>
      <p class="muted text-xs">请使用专用只读身份。权限自查不涵盖所有操作，不能替代 RBAC 限权。</p>
      <el-alert v-if="error" :title="error" type="error" :closable="false" show-icon />
    </div>
    <template #footer>
      <el-button :disabled="!!pending" @click="close">取消</el-button>
      <el-button type="primary" :loading="!!pending" :disabled="!!pending || !token.trim()" @click="save">验证并更新</el-button>
    </template>
  </el-dialog>
</template>
