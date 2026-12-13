<script setup lang="ts">
import { computed, ref } from 'vue';
import { api } from '../../app/api';
import type { ApplicationRead } from './types';

const props = defineProps<{ app: ApplicationRead }>();
const emit = defineEmits<{ saved: [app: ApplicationRead]; cancel: []; busy: [value: boolean] }>();
const address = ref(props.app.healthcheck_url ?? '');
const operator = ref('');
const disable = ref(false);
const busy = ref(false);
const error = ref('');
const next = computed(() => disable.value ? null : address.value.trim());
const dockerUnsupported = computed(() => props.app.target_type === 'k8s_manifest' && next.value?.startsWith('docker://'));
const valid = computed(() => !busy.value && !!operator.value.trim() && !dockerUnsupported.value
  && (disable.value || !!next.value) && next.value !== props.app.healthcheck_url);

async function save() {
  if (!valid.value) return;
  error.value = '';
  busy.value = true;
  emit('busy', true);
  try {
    const current = await api.configureHealthcheck(props.app.id, {
      expected_url: props.app.healthcheck_url, healthcheck_url: next.value, operator: operator.value.trim(),
    });
    emit('saved', current);
  } catch (reason) {
    error.value = reason instanceof Error ? reason.message : '保存失败，请核对应用配置';
  } finally {
    busy.value = false;
    emit('busy', false);
  }
}
</script>

<template>
  <form class="space-y-3 border-t border-[var(--line)] pt-3" @submit.prevent="save">
    <label class="block space-y-1">健康检查地址
      <el-input v-model="address" aria-label="健康检查地址" :disabled="disable || busy" placeholder="https://service.example/health" />
    </label>
    <p v-if="dockerUnsupported" role="alert" class="text-[var(--danger)]">集群应用不能使用 Docker 容器探针。</p>
    <p v-else class="muted">支持 HTTP、HTTPS、TCP{{ app.target_type === 'docker_compose' ? ' 和 docker://容器名' : '' }}。请勿在地址中填写密钥。保存后重新累计自动巡检失败次数，保留以往样本。</p>
    <el-checkbox v-if="app.healthcheck_url" v-model="disable" :disabled="busy">停用探针，停止此应用的自动检查和探测告警</el-checkbox>
    <div class="flex flex-wrap items-end gap-2">
      <label class="min-w-0 flex-1 basis-40 space-y-1">配置人
        <el-input v-model="operator" aria-label="配置人" maxlength="64" :disabled="busy" placeholder="姓名或值班账号" />
      </label>
      <el-button :disabled="busy" @click="emit('cancel')">取消</el-button>
      <el-button native-type="submit" :loading="busy" :disabled="!valid" :type="disable ? 'danger' : 'primary'">
        {{ disable ? '确认停用' : '保存配置' }}
      </el-button>
    </div>
    <p v-if="error" role="alert" class="text-[var(--danger)]">{{ error }}</p>
  </form>
</template>

<style scoped>
.el-checkbox { height:auto; white-space:normal }
</style>
