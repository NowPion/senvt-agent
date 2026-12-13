<script setup lang="ts">
import { computed, onBeforeUnmount, reactive, ref } from 'vue';
import { api } from '../../app/api';
import type { HostRead } from './types';
import AssetForm from './AssetForm.vue';

defineEmits<{ saved: [] }>();
const form = reactive({
  name: '', ip: '', port: 22, username: 'root', env: 'prod' as HostRead['env'],
  auth_type: 'private_key' as HostRead['auth_type'], use_sudo: true,
  secret_material: '', passphrase: '',
});
const fileInput = ref<HTMLInputElement>();
const filename = ref('');
const fileError = ref('');
const reading = ref(false);
let reader: FileReader | undefined;
const valid = computed(() => Boolean(form.name.trim() && form.ip.trim() && form.port && form.username.trim()
  && form.secret_material.trim() && !reading.value));
const summary = computed(() => `${form.name} · ${form.env.toUpperCase()} · ${form.username}@${form.ip}:${form.port} · ${form.use_sudo ? '允许' : '禁用'} sudo`);

function clearCredentials() {
  reader?.abort();
  reader = undefined;
  reading.value = false;
  filename.value = '';
  fileError.value = '';
  form.secret_material = '';
  form.passphrase = '';
}

function changeAuth(type: HostRead['auth_type']) {
  if (form.auth_type === type) return;
  clearCredentials();
  form.auth_type = type;
}

function readFile(event: Event) {
  const input = event.target as HTMLInputElement;
  const file = input.files?.[0];
  if (!file) return;
  input.value = '';
  clearCredentials();
  if (file.size > 64 * 1024) {
    fileError.value = '文件超过 64 KB，请检查文件是否正确';
    return;
  }
  reading.value = true;
  const current = new FileReader();
  reader = current;
  current.onload = () => {
    const content = current.result;
    if (typeof content !== 'string' || !content.trim()) {
      fileError.value = '私钥文件内容为空';
    } else {
      form.secret_material = content;
      filename.value = file.name;
    }
    reading.value = false;
  };
  current.onerror = () => {
    fileError.value = '无法读取文件，请重新选择';
    reading.value = false;
  };
  current.readAsText(file);
}

async function save() {
  await api.createHost({
    ...form, name: form.name.trim(), ip: form.ip.trim(), username: form.username.trim(),
    passphrase: form.auth_type === 'private_key' && form.passphrase ? form.passphrase : null,
  });
  clearCredentials();
}
onBeforeUnmount(clearCredentials);
</script>

<template>
  <AssetForm title="接入 SSH 主机" :summary="summary" :valid="valid" :save="save" @saved="$emit('saved')">
    <el-form-item label="主机名称" required><el-input v-model="form.name" placeholder="如 prod-web-01" /></el-form-item>
    <div class="grid grid-cols-[minmax(0,1fr)_108px] gap-x-3">
      <el-form-item label="IP 地址" required><el-input v-model="form.ip" /></el-form-item>
      <el-form-item label="端口" required>
        <el-input-number v-model="form.port" :min="1" :max="65535" :precision="0" controls-position="right" style="width: 100%" />
      </el-form-item>
      <el-form-item label="SSH 用户名" required><el-input v-model="form.username" /></el-form-item>
      <el-form-item label="环境" required>
        <el-select v-model="form.env"><el-option v-for="env in ['prod', 'staging', 'dev']" :key="env" :label="env.toUpperCase()" :value="env" /></el-select>
      </el-form-item>
    </div>
    <div class="segmented mb-3" role="group" aria-label="认证方式">
      <button type="button" class="segmented-btn" :class="{ 'is-active': form.auth_type === 'private_key' }"
        :aria-pressed="form.auth_type === 'private_key'" @click="changeAuth('private_key')">SSH 私钥</button>
      <button type="button" class="segmented-btn" :class="{ 'is-active': form.auth_type === 'password' }"
        :aria-pressed="form.auth_type === 'password'" @click="changeAuth('password')">密码登录</button>
    </div>
    <template v-if="form.auth_type === 'private_key'">
      <input ref="fileInput" data-testid="ssh-key-file-input" class="hidden" type="file" aria-label="选择私钥文件" @change="readFile" />
      <div class="flex flex-wrap gap-2 mb-2 items-center">
        <el-button data-testid="btn-upload-ssh-key" :loading="reading" @click="fileInput?.click()">上传私钥文件</el-button>
        <span v-if="filename" class="muted text-xs break-all">{{ filename }}</span>
        <el-button v-if="form.secret_material" link @click="clearCredentials">清除</el-button>
      </div>
      <p v-if="fileError" role="alert" class="text-xs text-[var(--danger)] mb-2">{{ fileError }}</p>
      <el-form-item label="私钥内容" required>
        <el-input v-model="form.secret_material" :disabled="reading" type="textarea" :rows="3" placeholder="上传文件或粘贴私钥内容"
          autocomplete="off" :spellcheck="false" @input="filename = ''; fileError = ''" />
      </el-form-item>
      <el-form-item label="私钥口令（可选）"><el-input v-model="form.passphrase" type="password" show-password autocomplete="new-password" /></el-form-item>
    </template>
    <el-form-item v-else label="SSH 登录密码" required>
      <el-input v-model="form.secret_material" type="password" show-password autocomplete="new-password" />
    </el-form-item>
    <el-checkbox v-model="form.use_sudo" class="mb-3">允许受控 sudo 提权</el-checkbox>
  </AssetForm>
</template>
