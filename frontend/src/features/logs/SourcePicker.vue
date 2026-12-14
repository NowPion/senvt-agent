<script setup lang="ts">
import { computed, onBeforeUnmount, ref, shallowRef, watch } from 'vue';
import { useRoute } from 'vue-router';
import { api } from '../../app/api';
import type { ApplicationRead } from '../applications/types';
import type { HostRead } from '../assets/types';
import type { LogContainer, LogSource } from './api';
import type { Selection } from './useLogStream';

const props = defineProps<{ hosts: HostRead[]; apps: ApplicationRead[]; running: boolean }>();
const selected = defineModel<Selection[]>({ required: true });
const route = useRoute();
const mode = ref<'journal' | 'docker' | 'app'>('journal');
const modes = [ ['journal', '系统日志'], ['docker', 'Docker 容器'], ['app', '关联应用'] ] as const;
const containerPattern = /^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$/;
const unitPattern = /^[A-Za-z0-9][A-Za-z0-9_:.@-]{0,254}$/;
const hostId = ref('');
const appId = ref('');
const container = ref('');
const unit = ref('');
const warning = ref('');
const containers = shallowRef<LogContainer[]>([]);
const discovery = shallowRef<AbortController>();
const discoveryNote = ref('');
const discoveryError = ref('');
const host = computed(() => props.hosts.find((item) => item.id === hostId.value));
const apps = computed(() => props.apps.flatMap((app) => {
  if (app.target_type !== 'docker_compose' || !app.healthcheck_url?.startsWith('docker://')) return [];
  const name = app.healthcheck_url.slice(9);
  const machine = props.hosts.find((item) => item.id === app.host_id);
  if (!machine?.host_key_fingerprint || !containerPattern.test(name)) return [];
  return [{ app, name, machine }];
}));
const candidate = computed<Selection | undefined>(() => {
  const link = mode.value === 'app' ? apps.value.find(({ app }) => app.id === appId.value) : undefined;
  const machine = mode.value === 'app' ? link?.machine : host.value;
  if (!machine?.host_key_fingerprint) return;
  const target = { host_id: machine.id, fingerprint: machine.host_key_fingerprint };
  const prefix = `${machine.name} (${machine.ip}:${machine.port})`;
  if (mode.value === 'journal') {
    const name = unit.value.trim();
    if (name && !unitPattern.test(name)) return;
    const source: LogSource = { ...target, kind: 'journal', ...(name && { unit: name }) };
    return { source, key: `${machine.id}/journal/${name}`, label: `${prefix} · ${name || '系统日志'}` };
  }
  const name = link?.name ?? container.value.trim();
  if (!containerPattern.test(name)) return;
  const source: LogSource = { ...target, kind: 'docker', container: name, ...(link && { app_id: link.app.id }) };
  return { source, key: `${machine.id}/docker/${name}`,
    label: `${prefix} · ${link ? `${link.app.name} / ` : ''}${name}` };
});
const duplicate = computed(() => selected.value.some((entry) => entry.key === candidate.value?.key));

function cancelDiscovery() {
  discovery.value?.abort();
  discovery.value = undefined;
  containers.value = [];
  discoveryNote.value = discoveryError.value = '';
}

async function discover() {
  const machine = host.value;
  if (!machine?.host_key_fingerprint || discovery.value || props.running) return;
  cancelDiscovery();
  const active = new AbortController();
  discovery.value = active;
  try {
    const data = await api.discoverLogContainers({ host_id: machine.id, fingerprint: machine.host_key_fingerprint }, active.signal);
    if (active.signal.aborted) return;
    containers.value = data.containers;
    discoveryNote.value = data.truncated ? '仅展示前 500 个容器，其余可手动输入。'
      : data.containers.length ? `发现 ${data.containers.length} 个容器` : '没有找到容器。';
  } catch (error) {
    if (!active.signal.aborted) discoveryError.value = error instanceof Error ? error.message : '容器发现失败';
  } finally {
    if (active === discovery.value) discovery.value = undefined;
  }
}

function add() {
  if (props.running || !candidate.value || duplicate.value || selected.value.length >= 6) return;
  warning.value = '';
  selected.value = [...selected.value, candidate.value];
}

watch(hostId, () => {
  cancelDiscovery();
  unit.value = container.value = '';
}, { flush: 'sync' });
watch([mode, () => props.running], cancelDiscovery, { flush: 'sync' });
watch(() => route.fullPath, () => {
  cancelDiscovery();
  warning.value = appId.value = unit.value = container.value = '';
  const query = route.query;
  mode.value = query.appId !== undefined ? 'app' : query.container !== undefined ? 'docker' : 'journal';
  hostId.value = typeof query.hostId === 'string' ? query.hostId : '';
  if (query.appId !== undefined) {
    appId.value = typeof query.appId === 'string' ? query.appId : '';
    if (!candidate.value) warning.value = '应用未关联有效的 docker:// 容器，或主机尚未完成探测。';
    else if ((query.hostId !== undefined && query.hostId !== candidate.value.source.host_id) ||
      (query.container !== undefined && (candidate.value.source.kind !== 'docker' || query.container !== candidate.value.source.container))) {
      warning.value = '应用与原主机或容器的关联已变更，请核对历史来源后重新选择。';
      appId.value = '';
    }
  } else if (query.hostId !== undefined || query.container !== undefined) {
    if (!host.value?.host_key_fingerprint) warning.value = '未找到链接中的主机，或该主机尚未完成探测。';
    else if (query.container !== undefined) {
      if (typeof query.container === 'string' && containerPattern.test(query.container)) container.value = query.container;
      else warning.value = '链接中的容器名无效，请重新选择。';
    }
  } else {
    hostId.value = props.hosts.find((machine) => machine.host_key_fingerprint)?.id ?? '';
    return;
  }
  if (!warning.value) add();
}, { immediate: true });
onBeforeUnmount(cancelDiscovery);
</script>

<template>
  <div v-if="!running" class="space-y-3">
    <div class="segmented" role="group" aria-label="日志类型">
      <button v-for="[value, label] in modes" :key="value" class="segmented-btn" :class="{ 'is-active': mode === value }"
        :aria-pressed="mode === value" @click="mode = value">{{ label }}</button>
    </div>
    <div class="flex flex-wrap items-end gap-3">
      <label v-if="mode === 'app'" class="grow-field">Docker 应用
        <select v-model="appId" aria-label="Docker 应用">
          <option value="" disabled>选择关联应用</option>
          <option v-for="item in apps" :key="item.app.id" :value="item.app.id">
            {{ item.app.name }} · {{ item.machine.name }} / {{ item.name }}
          </option>
        </select>
      </label>
      <template v-else>
        <label class="grow-field">SSH 主机
          <select v-model="hostId" aria-label="SSH 主机">
            <option value="" disabled>选择已探测主机</option>
            <option v-for="item in hosts" :key="item.id" :value="item.id" :disabled="!item.host_key_fingerprint">
              {{ item.name }} · {{ item.ip }}:{{ item.port }} · {{ item.host_key_fingerprint ? item.env : '待探测' }}
            </option>
          </select>
        </label>
        <label v-if="mode === 'journal'" class="grow-field">systemd 单元（选填）
          <input v-model="unit" maxlength="255" aria-label="systemd 单元" placeholder="留空读取全部，如 nginx.service" @keyup.enter="add" />
        </label>
        <template v-else>
          <label class="grow-field">容器名
            <input v-model="container" maxlength="128" aria-label="容器名" placeholder="输入容器名或点击发现容器" @keyup.enter="add" />
          </label>
          <el-button :disabled="!host?.host_key_fingerprint" :loading="!!discovery" @click="discover">发现容器</el-button>
        </template>
      </template>
      <el-button :disabled="!candidate || duplicate || selected.length >= 6" @click="add">
        {{ duplicate ? '已添加' : selected.length >= 6 ? '已选满' : '添加来源' }}
      </el-button>
    </div>
    <p v-if="warning" role="alert" class="notice">{{ warning }}</p>
    <p v-else-if="mode === 'app' && !apps.length" class="muted">没有可用的关联应用。仅支持已探测主机上使用 docker://容器名 的应用。</p>
    <p v-else-if="mode === 'journal' && unit.trim() && !unitPattern.test(unit.trim())" class="notice" role="alert">请输入具体单元名，不能包含路径或通配符。</p>
    <p v-else-if="mode === 'docker' && container.trim() && !containerPattern.test(container.trim())" class="notice" role="alert">请以字母或数字开头，只使用字母、数字、点、下划线或短横线。</p>
    <p v-if="discoveryError" role="alert" class="notice">{{ discoveryError }}</p>
    <p v-if="discoveryNote" role="status" class="muted">{{ discoveryNote }}</p>
    <label v-if="containers.length" class="grow-field">已发现容器
      <select v-model="container" aria-label="已发现容器">
        <option disabled value="">从列表选择容器</option>
        <option v-for="item in containers" :key="item.name" :value="item.name">{{ item.name }} · {{ item.state }}</option>
      </select>
    </label>
  </div>
  <ul v-if="!running && selected.length" class="mt-3 divide-y divide-[var(--line)]" aria-label="已选日志来源">
    <li v-for="item in selected" :key="item.key" class="flex items-center justify-between gap-2 py-1">
      <span class="break-all">{{ item.label }}</span>
      <el-button text type="primary" :aria-label="`移除 ${item.label}`" @click="selected = selected.filter((value) => value.key !== item.key)">移除</el-button>
    </li>
  </ul>
</template>
