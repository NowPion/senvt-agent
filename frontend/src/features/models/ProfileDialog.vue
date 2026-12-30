<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, ref, shallowRef, watch } from 'vue';
import { api } from '../../app/api';
import { ApiError } from '../../shared/api/http';
import type { ModelPayload, ModelProfiles, ProfileAction } from './types';

const { action, data } = defineProps<{ action: ProfileAction; data: ModelProfiles }>();
const emit = defineEmits<{
  close: [];
  saved: [message: string];
  conflict: [message: string];
  tested: [result: { id: string; duration: number }];
}>();
const titles = {
  create: '添加模型', edit: '编辑模型', default: '设为全局默认', environment: '切回环境配置', delete: '删除模型', test: '测试连接',
};
const labels = {
  create: '保存', edit: '保存', default: '确认切换', environment: '确认切换', delete: '确认删除', test: '确认测试',
};
const profile = 'profile' in action ? action.profile : undefined;
const editing = action.kind === 'create' || action.kind === 'edit';
const name = ref(profile?.name ?? '');
const model = ref(profile?.model ?? '');
const address = ref(profile?.base_url ?? '');
const key = ref('');
const makeDefault = ref(false);
const pending = ref(false);
const error = ref('');
const changedAddress = computed(() => profile && address.value.trim() !== profile.base_url);
const needsKey = computed(() => !profile?.has_key || changedAddress.value);
const endpointReady = computed(() => !!address.value.trim() && (!needsKey.value || !!key.value.trim()));
const discovery = shallowRef<AbortController>();
const choices = shallowRef<string[]>();
const picker = ref<{ focus: () => void }>();
const filtering = ref(false);
const incomplete = computed(() => editing && (!endpointReady.value || !name.value.trim() || !model.value.trim() || !!discovery.value));
const controller = new AbortController();

watch([address, key], () => {
  discovery.value?.abort();
  discovery.value = undefined;
  choices.value = undefined;
  if (!pending.value) error.value = '';
}, { flush: 'sync' });
onBeforeUnmount(() => {
  discovery.value?.abort();
  key.value = '';
  controller.abort();
});

async function discover() {
  if (!endpointReady.value || discovery.value || pending.value) return;
  const request = new AbortController();
  discovery.value = request;
  choices.value = undefined;
  error.value = '';
  try {
    const ids = await api.discoverModels(address.value.trim(), key.value.trim(), profile, request.signal);
    if (request.signal.aborted) return;
    choices.value = ids;
    await nextTick();
    picker.value?.focus();
  } catch (reason) {
    if (request.signal.aborted) return;
    if (profile && reason instanceof ApiError && reason.status === 409) {
      emit('conflict', reason.message);
      return;
    }
    error.value = reason instanceof ApiError ? reason.message : '无法获取模型列表，请检查网络或手动填写模型 ID。';
  } finally {
    if (discovery.value === request) discovery.value = undefined;
  }
}

function suggestions(query: string) {
  const ids = choices.value ?? [];
  const term = query.trim().toLowerCase();
  const matches = filtering.value && term ? ids.filter(id => id.toLowerCase().includes(term)) : ids;
  return matches.map(value => ({ value }));
}

async function submit() {
  if (pending.value || incomplete.value) return;
  pending.value = true;
  error.value = '';
  const { signal } = controller;
  try {
    switch (action.kind) {
      case 'create':
      case 'edit': {
        const payload: ModelPayload = { name: name.value.trim(), model: model.value.trim(), base_url: address.value.trim() };
        if (key.value.trim()) payload.api_key = key.value.trim();
        if (action.kind === 'create') {
          payload.make_default = makeDefault.value;
          await api.createModelProfile(payload, signal);
        } else {
          await api.updateModelProfile(action.profile, payload, signal);
        }
        emit('saved', '模型配置已保存');
        break;
      }
      case 'delete':
        await api.deleteModelProfile(action.profile, signal);
        emit('saved', '模型配置已删除');
        break;
      case 'environment':
      case 'default':
        await api.setDefaultModel(action.kind === 'environment' ? null : action.profile, signal);
        emit('saved', '已切换全局默认配置，新任务生效');
        break;
      case 'test': {
        const result = await api.testModelProfile(action.profile, signal);
        emit('tested', { id: action.profile.id, duration: result.duration_ms });
        break;
      }
    }
  } catch (reason) {
    if (profile && reason instanceof ApiError && reason.status === 409) {
      emit('conflict', reason.message);
      return;
    }
    error.value = reason instanceof ApiError ? reason.message : action.kind === 'test'
      ? '未收到测试结果，请检查网络连接。' : '操作未确认，请刷新模型配置后再试。';
  } finally {
    key.value = '';
    pending.value = false;
  }
}
</script>

<template>
  <el-dialog :model-value="true" :title="titles[action.kind]" width="min(500px, 94vw)" :show-close="!pending"
    :close-on-click-modal="false" :close-on-press-escape="!pending" @close="emit('close')">
    <form v-if="editing" class="space-y-3" autocomplete="off" @submit.prevent="submit">
      <p v-if="profile?.id === data.default_id" class="warning">正在编辑全局默认模型。保存后仅对新任务生效，进行中的任务不受影响。</p>
      <label>配置名称
        <el-input v-model="name" aria-label="配置名称" maxlength="60" :disabled="pending" placeholder="例如：日常运维" />
      </label>
      <label>服务地址
        <el-input v-model="address" aria-label="服务地址" maxlength="512" :disabled="pending" :spellcheck="false" placeholder="https://api.example.com/v1" />
      </label>
      <label>API 密钥
        <el-input v-model="key" aria-label="API 密钥" type="password" autocomplete="new-password" :spellcheck="false" maxlength="4096"
          :disabled="pending" :placeholder="needsKey ? '请输入 API 密钥' : '留空保留现有密钥'" />
      </label>
      <p v-if="changedAddress" class="warning">服务地址已更改，请重新输入密钥。</p>
      <p class="muted">密钥在后端加密保存，不会回显。无需鉴权的本地服务可填写非敏感占位值。</p>
      <div>
        <div class="model-heading">
          <label for="profile-model-id">模型名称</label>
          <el-button native-type="button" type="primary" link :loading="!!discovery" :disabled="pending || !endpointReady"
            @click="discover">获取模型列表</el-button>
        </div>
        <el-autocomplete v-if="choices?.length" id="profile-model-id" ref="picker" v-model="model" aria-label="模型名称"
          :fetch-suggestions="suggestions" :debounce="0" :disabled="pending" :spellcheck="false" maxlength="120"
          clearable fit-input-width placeholder="搜索、选择或手动填写模型 ID" @focus="filtering = false" @input="filtering = true">
          <template #default="{ item }"><span class="model-id">{{ item.value }}</span></template>
        </el-autocomplete>
        <el-input v-else id="profile-model-id" v-model="model" aria-label="模型名称" maxlength="120" :disabled="pending"
          :spellcheck="false" placeholder="手动填写模型 ID，或获取列表后选择" />
        <p v-if="discovery || choices" class="muted mt-1" role="status">
          {{ discovery ? '正在获取模型列表…' : choices?.length ? `已获取 ${choices.length} 个模型，可搜索或手动填写。` : '未返回可用模型，请手动填写模型 ID。' }}
        </p>
      </div>
      <el-checkbox v-if="action.kind === 'create'" v-model="makeDefault" :disabled="pending">设为全局默认（新任务生效）</el-checkbox>
    </form>
    <div v-else class="message space-y-3">
      <div v-if="profile">
        <strong>{{ profile.name }}</strong> · {{ profile.model }}
        <p class="muted">{{ profile.base_url }}</p>
      </div>
      <p v-if="action.kind === 'test'">将向此服务发送一次简短的测试请求，服务商可能计费。不会切换默认模型。</p>
      <p v-else-if="action.kind === 'delete'">确认删除这套配置和已保存的密钥？删除后无法恢复。</p>
      <template v-else>
        <p v-if="action.kind === 'default'">新任务将使用此模型，进行中的任务不受影响。</p>
        <p v-else-if="data.environment.configured">新任务将使用环境配置中的 {{ data.environment.model }}，进行中的任务不受影响。</p>
        <p v-else class="warning">环境中未配置模型。切回后，新任务将使用本地规则，进行中的任务不受影响。</p>
      </template>
    </div>
    <p v-if="error" role="alert" class="mt-3 text-[var(--danger)]">{{ error }}</p>
    <template #footer>
      <el-button :disabled="pending" @click="emit('close')">取消</el-button>
      <el-button :type="action.kind === 'delete' ? 'danger' : 'primary'" :loading="pending" :disabled="pending || incomplete"
        @click="submit">{{ labels[action.kind] }}</el-button>
    </template>
  </el-dialog>
</template>

<style scoped>
label:not(.el-checkbox) { display:block; font-weight:530 }
label .el-input { margin-top:5px }
.model-heading { display:flex; align-items:center; justify-content:space-between; margin-bottom:5px }
.model-heading .el-button { min-height:32px }
.el-autocomplete { width:100% }
.model-id { display:block; white-space:normal; overflow-wrap:anywhere; line-height:1.5; padding-block:7px }
.message, [role="alert"] { overflow-wrap:anywhere; line-height:1.6 }
.warning { color:var(--warning); background:var(--warning-soft); border-radius:var(--control-radius); padding:10px 12px }
</style>
