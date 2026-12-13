<script setup lang="ts">
import { computed, reactive, ref } from 'vue';
import { api } from '../../app/api';
import { engines, type ConnectionFields, type DatabaseProfile, type DatabaseWrite, type Engine } from './api';

const props = defineProps<{ profile?: DatabaseProfile }>();
const emit = defineEmits<{ saved: [profile: DatabaseProfile]; cancel: []; busy: [saving: boolean] }>();
const defaults = {
  postgresql: { port: 5432, database: 'postgres' },
  mysql: { port: 3306, database: '' },
  redis: { port: 6379, database: '0' },
};
const profile = props.profile;
const fields = reactive<ConnectionFields>({
  name: profile?.name ?? '', engine: profile?.engine ?? 'postgresql', host: profile?.host ?? '',
  port: profile?.port ?? 5432, database: profile?.database ?? 'postgres', username: profile?.username ?? '',
  tls: profile?.tls ?? true,
});
const password = ref('');
const clearPassword = ref(false);
const saving = ref(false);
const error = ref('');
const redis = computed(() => fields.engine === 'redis');
const requireDecision = computed(() => profile?.has_password && (
  profile.engine !== fields.engine || profile.host !== fields.host || profile.port !== fields.port ||
  profile.username !== fields.username || profile.tls !== fields.tls
) && !password.value && !clearPassword.value);
const valid = computed(() => Boolean(fields.name && fields.host && Number.isInteger(fields.port) &&
  fields.port >= 1 && fields.port <= 65535 && !requireDecision.value && (redis.value
    ? /^\d{1,5}$/.test(fields.database) && Number(fields.database) <= 65535
    : fields.username && (fields.engine !== 'postgresql' || fields.database))));

function switchEngine(engine: Engine) {
  if (fields.engine === engine) return;
  Object.assign(fields, { engine, ...defaults[engine] });
  password.value = '';
  clearPassword.value = false;
  error.value = '';
}
async function save() {
  if (!valid.value || saving.value) return;
  error.value = '';
  saving.value = true;
  emit('busy', true);
  const payload: DatabaseWrite = { ...fields };
  if (clearPassword.value) payload.clear_password = true;
  else if (password.value) payload.password = password.value;
  try {
    const saved = profile ? await api.updateDatabase(profile.id, payload) : await api.createDatabase(payload);
    password.value = '';
    emit('saved', saved);
  } catch (cause) {
    error.value = cause instanceof Error ? cause.message : '连接保存失败，请稍后重试';
  } finally {
    saving.value = false;
    emit('busy', false);
  }
}
</script>

<template>
  <form class="panel" @submit.prevent="save">
    <header class="panel-head"><h2>{{ profile ? '编辑连接' : '新建连接' }}</h2></header>
    <fieldset :disabled="saving" class="editor">
      <div class="segmented" role="group" aria-label="数据库类型">
        <button v-for="(title, engine) in engines" :key="engine" type="button" class="segmented-btn"
          :aria-pressed="engine === fields.engine" :class="{ 'is-active': engine === fields.engine }"
          @click="switchEngine(engine)">{{ title }}</button>
      </div>
      <label>连接名称<input v-model.trim="fields.name" name="name" required maxlength="80" placeholder="例如，订单只读库" /></label>
      <div class="address">
        <label>主机<input v-model.trim="fields.host" name="host" autocomplete="off" required maxlength="253" placeholder="域名或 IP 地址" /></label>
        <label>端口<input v-model.number="fields.port" name="port" type="number" inputmode="numeric" min="1" max="65535" required /></label>
      </div>
      <div class="columns">
        <label>{{ redis ? '数据库编号（0–65535）' : fields.engine === 'mysql' ? '默认库（可选）' : '数据库名' }}
          <input v-model.trim="fields.database" name="database" :maxlength="redis ? 5 : 128" :required="fields.engine !== 'mysql'"
            :placeholder="fields.engine === 'mysql' ? '留空查看所有可见库' : ''" />
        </label>
        <label>{{ redis ? 'ACL 账号（可选）' : '只读账号' }}
          <input v-model.trim="fields.username" name="username" autocomplete="off" :required="!redis" maxlength="128" />
        </label>
      </div>
      <label>{{ profile?.has_password ? '新密码（留空保留原密码）' : '密码（可选）' }}
        <input v-model="password" type="password" autocomplete="new-password" :disabled="clearPassword" maxlength="4096" />
      </label>
      <label v-if="profile?.has_password" class="choice">
        <input v-model="clearPassword" type="checkbox" @change="password = ''" />清除已存密码
      </label>
      <label class="choice"><input v-model="fields.tls" type="checkbox" />使用 TLS，验证证书和主机名</label>
      <p v-if="!fields.tls" class="warning">连接未加密，密码和诊断信息可能在网络中暴露。仅在可信网络使用。</p>
      <p v-if="requireDecision" class="warning" role="status">目标、账号或 TLS 设置有变化，请重新填写密码或勾选清除已存密码。</p>
      <p class="muted">密码由本机密钥加密保存。保存后可单独测试连接，不会自动访问数据库。</p>
      <p v-if="error" role="alert" class="text-[var(--danger)]">{{ error }}</p>
      <div class="flex flex-wrap gap-2 justify-end">
        <el-button :disabled="saving" @click="emit('cancel')">取消</el-button>
        <el-button type="primary" native-type="submit" :disabled="!valid || saving" :loading="saving">保存连接</el-button>
      </div>
    </fieldset>
  </form>
</template>

<style scoped>
.editor, .columns, .address, label { display:grid; gap:14px; min-width:0 }
.editor { padding:20px; font-size:.875rem }
.address { grid-template-columns:minmax(0,1fr) 90px }
.columns { grid-template-columns:repeat(auto-fit,minmax(min(100%,210px),1fr)) }
label { gap:6px; font-weight:550 }
input:not([type=checkbox]) { min-width:0; width:100%; border-radius:var(--control-radius); background:var(--soft); border:1px solid var(--line); min-height:44px; padding:8px 12px; font-weight:400 }
input:disabled { opacity:.55 }
input::placeholder { color:var(--muted) }
.choice { display:flex; align-items:center; gap:10px; min-height:38px; cursor:pointer }
.choice input { width:18px; height:18px; accent-color:var(--accent) }
.warning { color:var(--warning) }
@media(max-width:767px){ .editor { padding:16px } input { font-size:1rem } .segmented-btn { padding-inline:7px } .choice { min-height:44px } }
</style>
