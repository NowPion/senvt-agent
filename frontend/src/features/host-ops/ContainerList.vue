<script setup lang="ts">
import { computed, onBeforeUnmount, ref, shallowRef } from 'vue';
import { useRouter } from 'vue-router';
import { ElMessage } from 'element-plus';
import { api } from '../../app/api';
import type { HostLiveSnapshot, LiveContainerInfo } from './types';
import ContainerLogs from './ContainerLogs.vue';
import ContainerImport from './ContainerImport.vue';

const props = defineProps<{ snapshot: HostLiveSnapshot }>();
const emit = defineEmits<{ ask: [prompt: string]; refresh: [] }>();
const router = useRouter();
const keyword = ref('');
const containers = computed(() => {
  const term = keyword.value.trim().toLowerCase();
  if (!term) return props.snapshot.containers;
  return props.snapshot.containers.filter((c) => [c.name, c.image, c.ports].some((s) => s.toLowerCase().includes(term)));
});
const logs = ref('');
const importing = ref('');
const target = computed(() => props.snapshot.containers.find((c) => c.id === importing.value && !c.managed_app_id));
const importedId = ref('');
const labels = { restart: '重启', stop: '停止', start: '启动' };
type Action = keyof typeof labels;
const pending = shallowRef<{ container: LiveContainerInfo; action: Action }>();
const changed = computed(() => {
  const expected = pending.value?.container;
  return !expected || !props.snapshot.containers.some((c) =>
    c.id === expected.id && c.name === expected.name && c.state === expected.state,
  );
});
const busy = ref(false);
const failure = ref('');
let active = true;
onBeforeUnmount(() => { active = false; });

function askAbout(container: LiveContainerInfo) {
  const port = container.published_ports[0];
  const hint = port ? `，并探测本机 ${port} 端口 HTTP 返回是否正常` : '';
  emit('ask', `帮我检查容器 ${container.name} 的运行状态、资源占用和最新日志${hint}`);
}

function imported(appId: string) {
  importedId.value = appId;
  importing.value = '';
  emit('refresh');
}

function openApp(appId: string) {
  void router.push({ path: '/apps', query: { appId } });
}

function confirm(container: LiveContainerInfo, action: Action) {
  failure.value = '';
  pending.value = { container, action };
}

async function runAction() {
  if (!pending.value || changed.value || busy.value) return;
  const { container, action } = pending.value;
  busy.value = true;
  failure.value = '';
  try {
    const result = await api.runContainerAction(props.snapshot.host_id, container.name, action);
    if (!active) return;
    if (result.exit_status !== 0) {
      failure.value = result.output || `操作失败，退出码 ${result.exit_status}`;
      return;
    }
    ElMessage.success(`${container.name} 已执行${labels[action]}，正在刷新状态`);
    pending.value = undefined;
    emit('refresh');
  } catch (error) {
    failure.value = error instanceof Error ? error.message : '操作失败，请刷新状态后重试';
  } finally {
    busy.value = false;
  }
}
</script>

<template>
  <section class="panel">
    <div class="panel-head flex-wrap gap-3">
      <h2>Docker 容器 <span class="muted font-normal text-sm">{{ snapshot.containers.length }}</span></h2>
      <el-input v-if="snapshot.containers.length" v-model="keyword" placeholder="筛选名称、镜像或端口" aria-label="筛选容器"
        clearable style="width: min(264px, 100%)" />
    </div>
    <div v-if="importedId" class="flex flex-wrap items-center gap-2 px-4 py-2 bg-[var(--soft)]">
      已纳管并开启巡检 <el-button link type="primary" @click="openApp(importedId)">查看应用</el-button>
    </div>
    <div v-if="!snapshot.containers.length" class="empty-state">本次未采集到容器信息，请检查主机上的 Docker 服务和访问权限。</div>
    <div v-else-if="!containers.length" class="empty-state">没有匹配的容器，请修改筛选条件。</div>
    <article v-for="item in containers" :key="item.id" data-testid="live-container-row" class="container-row">
      <div class="min-w-0 break-all space-y-2">
        <div class="flex flex-wrap gap-2 items-center">
          <h3 class="text-sm font-semibold">{{ item.name }}</h3>
          <el-tag size="small" :type="item.state === 'running' ? 'success' : 'info'">{{ item.status || item.state }}</el-tag>
          <el-tag v-if="item.health && item.health !== 'none'" size="small" :type="item.health === 'unhealthy' ? 'danger' : 'info'">{{ item.health }}</el-tag>
          <el-button v-if="item.managed_app_id" link type="primary" @click="openApp(item.managed_app_id)">查看关联应用</el-button>
        </div>
        <p class="muted mono text-xs">{{ item.image }}<span v-if="item.ports"> · {{ item.ports }}</span></p>
        <p v-if="item.compose_workdir" class="muted mono text-xs">目录 {{ item.compose_workdir }}</p>
        <div class="flex flex-wrap gap-x-4 gap-y-1 text-xs tabular-nums">
          <span>CPU {{ item.cpu_pct || '—' }}</span>
          <span>内存 {{ item.mem_usage || '—' }} {{ item.mem_pct }}</span>
          <span>网络 {{ item.net_io || '—' }}</span><span>PIDs {{ item.pids || '—' }}</span>
        </div>
      </div>
      <div class="actions flex flex-wrap gap-2 items-center">
        <el-button @click="logs = item.name">日志</el-button>
        <el-button @click="askAbout(item)">问 AI</el-button>
        <el-button v-if="!item.managed_app_id" data-testid="btn-import-container" type="primary" plain @click="importing = item.id">纳管监控</el-button>
        <el-button text @click="confirm(item, 'restart')">重启</el-button>
        <el-button v-if="item.state === 'running'" text type="danger" @click="confirm(item, 'stop')">停止</el-button>
        <el-button v-else text type="primary" @click="confirm(item, 'start')">启动</el-button>
      </div>
    </article>
    <ContainerLogs v-if="logs" :key="logs" :host-id="snapshot.host_id" :host-name="snapshot.host_name" :container="logs" @close="logs = ''" />
    <ContainerImport v-if="target" :key="target.id" :snapshot="snapshot" :container="target" @close="importing = ''" @imported="imported" />
    <el-dialog v-if="pending" :model-value="true" :title="`确认${labels[pending.action]}容器`" width="min(440px, 94vw)"
      :close-on-click-modal="false" :show-close="!busy" :close-on-press-escape="!busy" @close="pending = undefined">
      <p class="break-all">{{ snapshot.env.toUpperCase() }} · {{ snapshot.host_name }} ({{ snapshot.host_ip }}) / <strong>{{ pending.container.name }}</strong></p>
      <p class="mt-2">{{ pending.action === 'start' ? '启动后将占用主机资源。' : '操作可能中断正在处理的请求。' }}</p>
      <p v-if="changed || failure" role="alert" class="mt-3 break-all text-[var(--danger)]">{{ changed ? '容器状态已变化，请重新选择。' : failure }}</p>
      <template #footer>
        <el-button :disabled="busy" @click="pending = undefined">取消</el-button>
        <el-button :disabled="changed" :loading="busy" :type="pending.action === 'start' ? 'primary' : 'danger'" @click="runAction">
          确认{{ labels[pending.action] }}
        </el-button>
      </template>
    </el-dialog>
  </section>
</template>

<style scoped>
.container-row { display: flex; justify-content: space-between; align-items: center; flex-wrap: wrap; padding: 16px 18px; gap: 14px; }
.container-row > :first-child { flex: 1 1 340px; }
.container-row + .container-row { border-top: 1px solid var(--line); }
.actions .el-button { margin: 0; padding-inline: 10px; }
</style>
