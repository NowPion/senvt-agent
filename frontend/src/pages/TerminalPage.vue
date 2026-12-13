<script setup lang="ts">
import { computed, nextTick, onMounted, ref, shallowRef, watch } from 'vue';
import { useRoute, useRouter } from 'vue-router';
import { api } from '../app/api';
import type { HostRead } from '../features/assets/types';
import TerminalSession from '../features/terminal/TerminalSession.vue';

interface SessionTab {
  id: number;
  host: HostRead;
  status: '连接中' | '已连接' | '已断开' | '已退出' | '连接失败';
}

const router = useRouter();
const route = useRoute();
const hosts = shallowRef<HostRead[]>([]);
const loading = ref(true);
const unavailable = ref(false);
const tabs = ref<SessionTab[]>([]);
const activeId = ref<number>();
const tabList = ref<HTMLDivElement>();
const confirmation = shallowRef<{ host: HostRead; replace?: number }>();
const selected = computed(() => {
  const target = route.query.hostId;
  return target === undefined
    ? hosts.value.find(host => host.host_key_fingerprint) ?? hosts.value[0]
    : hosts.value.find(host => host.id === target);
});
let nextId = 1;

async function loadHosts() {
  loading.value = true;
  unavailable.value = false;
  try {
    hosts.value = await api.listHosts();
  } catch {
    unavailable.value = true;
  } finally {
    loading.value = false;
  }
}

function selectHost(id: string) {
  void router.push({ path: '/terminal', query: { hostId: id } });
}

function confirm(host: HostRead | undefined, replace?: number) {
  if (!host?.host_key_fingerprint || loading.value || unavailable.value) return;
  confirmation.value = { host, replace };
}

function start() {
  const pending = confirmation.value;
  if (!pending) return;
  confirmation.value = undefined;
  const tab: SessionTab = { id: nextId++, host: pending.host, status: '连接中' };
  if (pending.replace !== undefined) {
    const index = tabs.value.findIndex(item => item.id === pending.replace);
    if (index < 0) return;
    tabs.value.splice(index, 1, tab);
  } else {
    tabs.value.push(tab);
  }
  activeId.value = tab.id;
  void nextTick(() => tabList.value?.querySelector('[aria-selected="true"]')?.scrollIntoView?.({ block: 'nearest' }));
}

function focusTab() {
  tabList.value?.querySelector<HTMLButtonElement>('[aria-selected="true"]')?.focus();
}

function moveTab(event: KeyboardEvent, index: number) {
  const count = tabs.value.length;
  if (event.key === 'ArrowLeft') index = (index + count - 1) % count;
  else if (event.key === 'ArrowRight') index = (index + 1) % count;
  else if (event.key === 'Home') index = 0;
  else if (event.key === 'End') index = count - 1;
  else return;
  event.preventDefault();
  activeId.value = tabs.value[index].id;
  void nextTick(focusTab);
}

function closeTab(index: number) {
  tabs.value.splice(index, 1);
  activeId.value = (tabs.value[index] ?? tabs.value[index - 1])?.id;
  void nextTick(focusTab);
}

watch(() => route.query.hostId, () => { confirmation.value = undefined; });
onMounted(loadHosts);
</script>

<template>
  <div class="space-y-4">
    <header class="page-head">
      <div>
        <h1>在线 SSH 终端</h1>
        <p>每个标签独立连接一台主机。离开本页将断开所有会话。</p>
      </div>
      <el-button @click="router.push('/assets')">管理主机资产</el-button>
    </header>

    <section v-if="loading && !hosts.length" class="panel empty-state" role="status">正在加载主机列表…</section>
    <section v-else-if="unavailable" class="panel empty-state space-y-3">
      <p role="alert">主机列表加载失败，请检查本地服务。</p>
      <el-button :loading="loading" @click="loadHosts">重试</el-button>
    </section>
    <section v-else-if="!hosts.length" class="panel empty-state space-y-3">
      <h2 class="text-base font-semibold">还没有 SSH 主机</h2>
      <p>先保存主机登录信息，再执行连通探测以验证 SSH 指纹。</p>
      <el-button type="primary" @click="router.push('/assets')">前往接入主机</el-button>
    </section>
    <section v-else class="panel">
      <div class="chooser">
        <el-select :model-value="selected?.id" aria-label="选择 SSH 主机" placeholder="选择 SSH 主机" filterable
          style="flex: 1 1 290px; min-width:0" :disabled="loading" @change="selectHost">
          <el-option v-for="host in hosts" :key="host.id" :value="host.id"
            :label="`${host.name} · ${host.username}@${host.ip}:${host.port} · ${host.env.toUpperCase()}${host.host_key_fingerprint ? '' : ' · 未探测'}`" />
        </el-select>
        <div class="flex flex-wrap gap-2">
          <el-button :loading="loading" @click="loadHosts">刷新主机</el-button>
          <el-button type="primary" :disabled="loading || !selected?.host_key_fingerprint || tabs.length >= 6"
            @click="confirm(selected)">新建会话</el-button>
        </div>
      </div>
      <div v-if="!selected || !selected.host_key_fingerprint || tabs.length >= 6" class="hint" role="status">
        <span v-if="!selected">未找到链接中的主机，请重新选择。</span>
        <template v-else-if="!selected.host_key_fingerprint">
          {{ selected.name }} 尚未验证 SSH 指纹。<router-link to="/assets">前往资产页完成连通探测</router-link>
        </template>
        <span v-else>最多同时保留 6 个标签，请先断开并关闭一个标签。</span>
      </div>
      <div v-else-if="!tabs.length" class="preview">
        <div class="target-line">
          <h2>{{ selected.name }}</h2>
          <span class="verified">已固定 SSH 指纹</span>
        </div>
        <dl class="details">
          <dt>登录账号</dt><dd>{{ selected.username }}</dd>
          <dt>主机地址</dt><dd>{{ selected.ip }}:{{ selected.port }}</dd>
          <dt>主机指纹</dt><dd>{{ selected.host_key_fingerprint }}</dd>
        </dl>
        <p class="muted text-sm">核对目标后，点击「新建会话」确认连接。终端仅记录会话信息，不保存输入和回显。</p>
      </div>
    </section>

    <section v-if="tabs.length" class="panel">
      <div ref="tabList" class="tab-list" role="tablist" aria-label="SSH 会话">
        <button v-for="(tab, index) in tabs" :id="`tab-${tab.id}`" :key="tab.id" type="button" role="tab"
          :aria-controls="`shell-${tab.id}`" :aria-selected="activeId === tab.id" :tabindex="activeId === tab.id ? 0 : -1"
          @click="activeId = tab.id" @keydown="moveTab($event, index)">
          <span class="tab-name">{{ tab.host.name }} #{{ tab.id }}</span>
          <span class="tab-state" :class="{ verified: tab.status === '已连接', warning: tab.status === '连接失败' }">{{ tab.status }}</span>
        </button>
      </div>
      <div class="sessions">
        <TerminalSession v-for="(tab, index) in tabs" :key="tab.id" :tab-id="tab.id" :host="tab.host" :active="activeId === tab.id"
          :can-reconnect="!loading && !unavailable && hosts.some(host => host.id === tab.host.id && host.host_key_fingerprint)"
          @status="tab.status = $event" @focus-tab="focusTab" @close="closeTab(index)"
          @reconnect="confirm(hosts.find(host => host.id === tab.host.id), tab.id)" />
      </div>
    </section>
    <p v-if="hosts.length" class="muted text-xs px-1">30 分钟无输入或连接满 4 小时后自动断开。关闭标签或重连将清除该标签的回显。</p>

    <el-dialog :model-value="!!confirmation" title="确认 SSH 连接" width="min(460px, calc(100% - 32px))"
      :close-on-click-modal="false" @update:model-value="confirmation = undefined">
      <template v-if="confirmation">
        <p>将以以下账号登录，操作会直接作用于远程主机。</p>
        <dl class="details">
          <dt>目标主机</dt><dd>{{ confirmation.host.name }} · {{ confirmation.host.env.toUpperCase() }}</dd>
          <dt>主机地址</dt><dd>{{ confirmation.host.ip }}:{{ confirmation.host.port }}</dd>
          <dt>登录账号</dt><dd>{{ confirmation.host.username }}</dd>
          <dt>主机指纹</dt><dd>{{ confirmation.host.host_key_fingerprint }}</dd>
        </dl>
      </template>
      <template #footer>
        <el-button @click="confirmation = undefined">取消</el-button>
        <el-button type="primary" @click="start">确认连接</el-button>
      </template>
    </el-dialog>
  </div>
</template>

<style scoped>
.chooser, .target-line, .tab-list, .tab-list button { display:flex; align-items:center; gap:12px }
.chooser { padding:16px 18px; flex-wrap:wrap }
.preview, .hint { border-top:1px solid var(--line); padding:18px; overflow-wrap:anywhere }
.target-line { flex-wrap:wrap }
.target-line h2 { font-size:1.125rem; font-weight:660 }
.verified { color:var(--success); font-size:.8125rem }
.hint, .warning { color:var(--warning); font-size:.875rem }
.hint a { color:var(--accent); text-decoration:underline; text-underline-offset:3px }
.details { display:grid; grid-template-columns:auto minmax(0, 1fr); gap:10px 18px; margin:16px 0; font-size:.875rem }
.details dt { color:var(--muted) }
.details dd { font-family:ui-monospace, 'SF Mono', Menlo, Consolas, monospace; overflow-wrap:anywhere; color:var(--ink) }
.tab-list { padding:8px 12px; gap:6px; overflow-x:auto; border-bottom:1px solid var(--line) }
.tab-list button { padding:8px 14px; gap:8px; flex:none; border-radius:var(--control-radius); font-weight:580; font-size:.875rem; min-height:44px }
.tab-list button:hover { background:var(--fill) }
.tab-list button[aria-selected="true"] { background:var(--selection); color:var(--accent) }
.tab-name { max-width:14em; white-space:nowrap; overflow:hidden; text-overflow:ellipsis }
.tab-state { font-weight:500; font-size:.75rem }
.sessions { display:grid; grid-template-columns:minmax(0, 1fr) }
@media (max-width:767px) {
  .chooser, .preview, .hint { padding:14px }
  .tab-name { max-width:9em }
}
</style>
