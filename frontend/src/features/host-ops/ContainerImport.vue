<script setup lang="ts">
import { onBeforeUnmount, ref } from 'vue';
import { api } from '../../app/api';
import type { HostLiveSnapshot, LiveContainerInfo } from './types';

const props = defineProps<{ snapshot: HostLiveSnapshot; container: LiveContainerInfo }>();
const emit = defineEmits<{ close: []; imported: [appId: string] }>();
const visible = ref(true);
const displayName = ref(props.container.name);
const port = props.container.published_ports[0];
const ip = props.snapshot.host_ip;
const address = ref(port && ip ? `http://${ip.includes(':') ? `[${ip}]` : ip}:${port}` : `docker://${props.container.name}`);
const saving = ref(false);
const errorText = ref('');
let active = true;
onBeforeUnmount(() => { active = false; });

async function submit() {
  if (saving.value || !displayName.value.trim() || !address.value.trim()) return;
  saving.value = true;
  errorText.value = '';
  try {
    const app = await api.importContainerAsApp(props.snapshot.host_id, props.container.name, {
      display_name: displayName.value.trim(), healthcheck_url: address.value.trim(),
    });
    if (active) emit('imported', app.id);
  } catch (error) {
    errorText.value = error instanceof Error ? error.message : '纳管失败，请检查巡检地址';
  } finally {
    saving.value = false;
  }
}
</script>

<template>
  <el-dialog v-model="visible" title="纳管容器并开启巡检" width="min(480px, 94vw)" :show-close="!saving"
    :close-on-click-modal="false" :close-on-press-escape="!saving" @closed="$emit('close')">
    <p class="mb-2 break-all">{{ snapshot.host_name }} · {{ snapshot.host_ip }} / <strong>{{ container.name }}</strong></p>
    <p class="muted mb-4">确认后会创建应用并启用健康巡检。请核对巡检地址和协议。</p>
    <el-form label-position="top" :disabled="saving" @submit.prevent>
      <el-form-item label="应用显示名称" required><el-input v-model="displayName" /></el-form-item>
      <el-form-item label="健康巡检地址" required>
        <el-input v-model="address" />
        <span class="muted text-xs mt-2">支持 HTTP(S)、tcp://主机:端口 或 docker://容器名</span>
      </el-form-item>
    </el-form>
    <el-alert v-if="errorText" type="error" :title="errorText" :closable="false" />
    <template #footer>
      <el-button :disabled="saving" @click="visible = false">取消</el-button>
      <el-button type="primary" :disabled="!displayName.trim() || !address.trim()" :loading="saving" @click="submit">确认纳管并开启巡检</el-button>
    </template>
  </el-dialog>
</template>
