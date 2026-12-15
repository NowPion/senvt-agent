<script setup lang="ts">
import { computed, reactive, ref } from 'vue';
import { api } from '../../app/api';
import type { HostRead } from '../assets/types';
import { connectionModes, engines, sameSshRoute, type ConnectionFields, type DatabaseProfile, type DatabaseSsh, type DatabaseWrite, type Engine } from './api';

const props = defineProps<{
  profile?: DatabaseProfile;
  hosts: HostRead[];
  hostState: 'idle' | 'loading' | 'ready' | 'failed';
}>();
const emit = defineEmits<{ saved: [profile: DatabaseProfile]; cancel: []; busy: [saving: boolean]; loadHosts: [] }>();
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
const mode = ref<keyof typeof connectionModes>(profile?.ssh?.target ?? 'direct');
const hostId = ref(profile?.ssh?.host_id ?? '');
const network = ref(profile?.ssh?.network ?? '');
const container = computed(() => mode.value === 'container');
const ssh = computed<DatabaseSsh | null>(() => mode.value === 'direct' ? null : {
  host_id: hostId.value, target: mode.value,
  ...(container.value && network.value ? { network: network.value } : {}),
});
const hostAvailable = computed(() => props.hostState === 'ready' && props.hosts.some(host => host.id === hostId.value));
const dockerName = /^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}$/;
function validAddress(address: string) {
  if (address.includes(':')) return /^[a-f0-9:.]+$/i.test(address) && URL.canParse(`http://[${address}]/`);
  if (/^[0-9.]+$/.test(address)) {
    const parts = address.split('.');
    return parts.length === 4 && parts.every(part => /^(0|[1-9]\d{0,2})$/.test(part) && Number(part) <= 255);
  }
  return address.replace(/\.$/, '').split('.').every(part => /^[a-z0-9_](?:[a-z0-9_-]{0,61}[a-z0-9_])?$/i.test(part));
}
const targetError = computed(() => {
  if (!fields.host || !ssh.value) return '';
  if (container.value) return dockerName.test(fields.host) ? '' : '请填写准确的 Docker 容器名，最多 128 个字符，不含端口或路径。';
  return validAddress(fields.host) ? '' : '请填写完整的内网 IP 或内部域名，不含协议或端口。';
});
const invalidNetwork = computed(() => container.value && !!network.value && !dockerName.test(network.value));
const passwordTargetChanged = computed(() => profile?.has_password && (
  profile.engine !== fields.engine || profile.host !== fields.host || profile.port !== fields.port ||
  profile.username !== fields.username || profile.tls !== fields.tls || !sameSshRoute(profile.ssh, ssh.value)
));
const requireDecision = computed(() => passwordTargetChanged.value && !password.value && !clearPassword.value);
const valid = computed(() => Boolean(fields.name && fields.host && Number.isInteger(fields.port) &&
  (!ssh.value || (hostAvailable.value && !targetError.value && !invalidNetwork.value)) &&
  fields.port >= 1 && fields.port <= 65535 && !requireDecision.value && (redis.value
    ? /^\d{1,5}$/.test(fields.database) && Number(fields.database) <= 65535
    : fields.username && (fields.engine !== 'postgresql' || fields.database))));

function resetPasswordChoice() {
  password.value = '';
  clearPassword.value = false;
  error.value = '';
}
function switchMode(next: keyof typeof connectionModes) {
  if (mode.value === next) return;
  mode.value = next;
  fields.host = '';
  network.value = '';
  if (next === 'direct') hostId.value = '';
  else if (props.hostState === 'idle') emit('loadHosts');
  resetPasswordChoice();
}
function switchHost(event: Event) {
  const next = (event.target as HTMLSelectElement).value;
  if (hostId.value && hostId.value !== next) {
    network.value = '';
    resetPasswordChoice();
  }
  hostId.value = next;
}
function switchEngine(engine: Engine) {
  if (fields.engine === engine) return;
  Object.assign(fields, { engine, ...defaults[engine] });
  resetPasswordChoice();
}
async function save() {
  if (!valid.value || saving.value) return;
  error.value = '';
  saving.value = true;
  emit('busy', true);
  const payload: DatabaseWrite = { ...fields };
  if (ssh.value || profile?.ssh) payload.ssh = ssh.value;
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
      <div class="modes">
        <span>连接方式</span>
        <div class="segmented" role="group" aria-label="连接方式">
          <button v-for="(title, key) in connectionModes" :key="key" type="button" class="segmented-btn"
            :aria-pressed="mode === key" :class="{ 'is-active': mode === key }" @click="switchMode(key)">{{ title }}</button>
        </div>
      </div>
      <div v-if="ssh" class="space-y-2">
        <label>SSH 主机
          <select name="ssh_host_id" aria-label="SSH 主机" aria-describedby="ssh-hint" required autocomplete="off"
            :value="hostAvailable ? hostId : ''" :disabled="hostState !== 'ready' || !hosts.length" @change="switchHost">
            <option value="" disabled>{{ hostState === 'loading' ? '正在加载主机…' : '请选择已验证指纹的主机' }}</option>
            <option v-for="host in hosts" :key="host.id" :value="host.id">{{ host.name }} · {{ host.ip }}:{{ host.port }} · {{ host.env }}</option>
          </select>
        </label>
        <div v-if="hostState === 'failed'" role="alert" class="text-[var(--danger)]">
          SSH 主机列表加载失败 <el-button text @click="emit('loadHosts')">重试</el-button>
        </div>
        <div v-else-if="hostState === 'ready' && (!hosts.length || (hostId && !hostAvailable))" role="status" class="warning">
          {{ hosts.length ? '原 SSH 主机已移除或指纹未验证，请重新选择。' : '暂无可用主机，请先在资产页验证 SSH 指纹。' }}
          <el-button text @click="emit('loadHosts')">刷新主机</el-button>
        </div>
        <p id="ssh-hint" class="muted">{{ container ? '填写该主机上的 Docker 容器名和容器内端口。' : '填写从 SSH 主机可访问的内网 IP 或内部域名和端口。' }}无需向公网开放 {{ engines[fields.engine] }} 端口。</p>
      </div>
      <div class="address">
        <label>{{ container ? 'Docker 容器名' : ssh ? '内网地址' : '主机' }}
          <input v-model.trim="fields.host" name="host" autocomplete="off" required :maxlength="container ? 128 : 253"
            :aria-invalid="!!targetError" :aria-describedby="targetError ? 'target-error' : undefined"
            :placeholder="container ? `例如 ${fields.engine}-server` : ssh ? '例如 db.internal' : '域名或 IP 地址'" />
        </label>
        <label>{{ ssh ? `${engines[fields.engine]} 端口` : '端口' }}<input v-model.number="fields.port" name="port" type="number" inputmode="numeric" min="1" max="65535" required /></label>
      </div>
      <p v-if="targetError" id="target-error" role="alert" class="text-[var(--danger)]">{{ targetError }}</p>
      <div v-if="container" class="space-y-2">
        <label>Docker 网络名（可选）
          <input v-model.trim="network" name="network" autocomplete="off" maxlength="128" placeholder="例如 orders_net"
            :aria-invalid="invalidNetwork" aria-describedby="network-hint" />
        </label>
        <p id="network-hint" :class="invalidNetwork ? 'warning' : 'muted'">{{ invalidNetwork ? '请填写准确的网络名，最多 128 个字符，不含空格或路径。' : '单个网络留空即可自动判定。容器加入多个网络时，请指定 Docker 网络名。' }}</p>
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
      <p v-if="redis" class="muted">仅提供运行状态、键空间统计、活动连接和慢日志诊断，不读取键值。</p>
      <p v-else class="muted">{{ fields.engine === 'postgresql' ? '请填写可连接的默认库，并使用只读账号。' : '请使用只读账号。' }}保存后可点击“同步库名”，在运维助手中分别选择各个数据库。</p>
      <label>{{ passwordTargetChanged ? '新密码' : profile?.has_password ? '新密码（留空保留原密码）' : '密码（可选）' }}
        <input v-model="password" type="password" autocomplete="new-password" :disabled="clearPassword" maxlength="4096" />
      </label>
      <label v-if="profile?.has_password" class="choice">
        <input v-model="clearPassword" type="checkbox" @change="password = ''" />清除已存密码
      </label>
      <label class="choice"><input v-model="fields.tls" type="checkbox" />使用 TLS，验证证书和{{ container ? '服务器名称（默认使用容器名）' : ssh ? '原目标地址' : '主机名' }}</label>
      <p v-if="!fields.tls" class="warning">{{ ssh ? `SSH 主机到 ${engines[fields.engine]} 的连接未使用 TLS。` : '连接未加密，' }}密码和诊断信息可能在网络中暴露。仅在可信网络使用。</p>
      <p v-else-if="container" class="muted">测试连接时如需信任证书，请先通过可信渠道核实数据库证书指纹。确认后会自动重试。{{ redis ? '' : '重试成功后会同步库名。' }}</p>
      <p v-if="requireDecision" class="warning" role="status">连接方式、目标、账号或 TLS 设置有变化，请重新填写密码或勾选清除已存密码。</p>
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
.editor, .columns, .address, label, .modes { display:grid; gap:14px; min-width:0 }
.editor { padding:20px; font-size:.875rem; grid-template-columns:minmax(0,1fr) }
.address { grid-template-columns:minmax(0,1fr) 96px; align-items:end }
.columns { grid-template-columns:repeat(auto-fit,minmax(min(100%,210px),1fr)) }
label, .modes { gap:6px; font-weight:550 }
input:not([type=checkbox]), select { min-width:0; width:100%; border-radius:var(--control-radius); background:var(--soft); border:1px solid var(--line); min-height:44px; padding:8px 12px; font-weight:400 }
select { color:var(--ink); text-overflow:ellipsis }
input:disabled, select:disabled { opacity:.55 }
input::placeholder { color:var(--muted) }
.choice { display:flex; align-items:center; gap:10px; min-height:38px; cursor:pointer }
.choice input { width:18px; height:18px; accent-color:var(--accent) }
.warning { color:var(--warning) }
@media(max-width:767px){ .editor { padding:16px } input, select { font-size:1rem } .segmented-btn { padding-inline:7px } .choice { min-height:44px } }
</style>
