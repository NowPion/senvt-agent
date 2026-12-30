<script setup lang="ts">
import { onBeforeUnmount, ref, shallowRef } from 'vue';
import { api } from '../../app/api';
import AppIcon from '../../shared/AppIcon.vue';
import ProfileDialog from './ProfileDialog.vue';
import type { ModelProfiles, ProfileAction } from './types';

const data = shallowRef<ModelProfiles>();
const action = shallowRef<ProfileAction>();
const loading = ref(false);
const error = ref('');
const notice = ref('');
const tested = shallowRef<{ id: string; duration: number }>();
const controller = new AbortController();

function invalidate(message: string) {
  action.value = undefined;
  data.value = undefined;
  notice.value = '';
  error.value = message;
}

async function load(message = '') {
  if (loading.value) return;
  loading.value = true;
  notice.value = message;
  error.value = '';
  tested.value = undefined;
  try {
    data.value = await api.getModelProfiles(controller.signal);
  } catch (reason) {
    data.value = undefined;
    error.value = `模型配置加载失败，${reason instanceof Error ? reason.message : '请检查网络连接'}`;
  } finally {
    loading.value = false;
  }
}
void load();
onBeforeUnmount(() => controller.abort());
</script>

<template>
  <section class="panel" aria-labelledby="profiles-title">
    <header class="panel-head">
      <h2 id="profiles-title">模型配置</h2>
      <div class="flex flex-wrap gap-2">
        <el-button :disabled="loading" @click="load()"><AppIcon name="refresh" />刷新</el-button>
        <el-button type="primary" :disabled="loading || !data" @click="action = { kind: 'create' }"><AppIcon name="plus" />添加模型</el-button>
      </div>
    </header>
    <p v-if="notice" role="status" class="notice">{{ notice }}</p>
    <div v-if="error" class="empty-state" role="alert">
      <p class="mb-3 text-[var(--danger)]">{{ error }}</p>
      <el-button @click="load()">重新加载配置</el-button>
    </div>
    <div v-else-if="loading" class="empty-state" role="status">正在加载模型配置…</div>
    <template v-else-if="data">
      <div class="row">
        <div>
          <h3>环境配置 <span class="muted">.env</span><el-tag v-if="data.default_id === null" type="success">全局默认</el-tag></h3>
          <template v-if="data.environment.configured">
            <p>{{ data.environment.model }}</p>
            <p class="muted">{{ data.environment.base_url }}</p>
          </template>
          <p v-else class="muted">{{ data.default_id === null ? '环境中未配置模型，使用本地规则。' : '未配置环境模型' }}</p>
        </div>
        <el-button v-if="data.default_id !== null" @click="action = { kind: 'environment' }">切回环境配置</el-button>
      </div>
      <ul v-if="data.profiles.length">
        <li v-for="item in data.profiles" :key="item.id" class="row">
          <div>
            <h3>{{ item.name }}<el-tag v-if="data.default_id === item.id" type="success">全局默认</el-tag></h3>
            <p>{{ item.model }}</p>
            <p class="muted">{{ item.base_url }} · {{ item.has_key ? '已保存密钥' : '未设置密钥' }}</p>
            <p v-if="tested?.id === item.id" role="status" class="success">连接成功，耗时 {{ tested.duration }} ms</p>
          </div>
          <div class="flex flex-wrap items-center gap-2" role="group" :aria-label="item.name">
            <el-button v-if="data.default_id !== item.id" @click="action = { kind: 'default', profile: item }">设为默认</el-button>
            <el-button @click="tested = undefined; notice = ''; action = { kind: 'test', profile: item }">测试连接</el-button>
            <el-button type="primary" text @click="action = { kind: 'edit', profile: item }">编辑</el-button>
            <el-button v-if="data.default_id !== item.id" type="danger" text @click="action = { kind: 'delete', profile: item }">删除</el-button>
          </div>
        </li>
      </ul>
      <p v-else class="empty-state">还没有保存的模型。添加模型后，可先测试连接，再设为全局默认。</p>
      <ProfileDialog v-if="action" :action="action" :data="data" @close="action = undefined" @conflict="invalidate"
        @saved="message => { action = undefined; load(message); }"
        @tested="result => { tested = result; action = undefined; }" />
    </template>
  </section>
</template>

<style scoped>
.row { display:flex; flex-wrap:wrap; align-items:center; justify-content:space-between; gap:10px 24px; padding:18px 20px; font-size:.875rem }
.row > div:first-child { flex:1 1 270px; min-width:0 }
.row > div.flex { min-width:0 }
.row h3 { display:flex; align-items:center; flex-wrap:wrap; gap:8px; font-size:1rem; font-weight:640 }
.row p { margin-top:4px }
li.row, .row + .empty-state { border-top:1px solid var(--line) }
.notice, .success { color:var(--success) }
.notice { padding:12px 20px; background:var(--success-soft); font-size:.875rem }
@media (max-width:767px) {
  .row { padding:14px 16px }
  .row .el-button { padding-inline:10px }
}
</style>
