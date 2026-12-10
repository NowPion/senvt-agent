<script setup lang="ts">
import { computed, onMounted, onUnmounted, ref, watch } from 'vue';
import { useRouter } from 'vue-router';
import { ElMessage } from 'element-plus';
import { api } from '../api/client';
import type { HostCommandResponse, HostLiveSnapshot, HostRead, LiveContainerInfo } from '../types/domain';

const router = useRouter();
const hosts = ref<HostRead[]>([]);
const selectedHostId = ref<string>('');
const snapshot = ref<HostLiveSnapshot | null>(null);
const loading = ref(false);
const errorText = ref('');
const autoRefresh = ref(false);
let refreshTimer: ReturnType<typeof setInterval> | null = null;

// Container log drawer
const logDrawerVisible = ref(false);
const activeLogContainer = ref('');
const logTail = ref(150);
const logFilter = ref('');
const logContent = ref('');
const logLoading = ref(false);

// Container action loading
const busyContainer = ref('');

// One-click reverse import dialog
const importDialogVisible = ref(false);
const importTarget = ref<LiveContainerInfo | null>(null);
const importForm = ref({
  display_name: '',
  healthcheck_url: '',
});
const importSubmitting = ref(false);

// Bottom tabs: quick terminal / ports / processes
const bottomTab = ref<'terminal' | 'ports' | 'processes'>('terminal');
const cmdInput = ref('');
const cmdRunning = ref(false);
const cmdHistory = ref<HostCommandResponse[]>([]);

const quickPresets = [
  { label: '系统负载', cmd: 'uptime' },
  { label: '内存使用', cmd: 'free -h' },
  { label: '磁盘空间', cmd: 'df -h' },
  { label: '监听端口', cmd: 'ss -tulnp' },
  { label: '内核 OOM 日志', cmd: 'dmesg -T' },
  { label: 'Docker 镜像', cmd: 'docker images' },
];

const runningCount = computed(() => (snapshot.value?.containers ?? []).filter((c) => c.state === 'running').length);
const totalCount = computed(() => snapshot.value?.containers.length ?? 0);

const filteredLogText = computed(() => {
  const kw = logFilter.value.trim().toLowerCase();
  if (!kw) return logContent.value;
  return logContent.value
    .split('\n')
    .filter((line) => line.toLowerCase().includes(kw))
    .join('\n');
});

function barColor(pct: number) {
  if (pct >= 85) return 'bg-[#ff3b30]';
  if (pct >= 65) return 'bg-[#ff9500]';
  return 'bg-[#34c759]';
}

function loadPct(load1: number, cores: number) {
  return Math.min(100, Math.round((load1 / Math.max(1, cores)) * 100));
}

function formatTime(iso: string) {
  const d = new Date(iso);
  return Number.isNaN(d.getTime()) ? iso : d.toLocaleTimeString('zh-CN', { hour12: false });
}

async function loadHosts() {
  hosts.value = await api.listHosts();
  if (!selectedHostId.value && hosts.value.length > 0) {
    const connected = hosts.value.find((h) => h.host_key_fingerprint) ?? hosts.value[0];
    selectedHostId.value = connected.id;
  }
}

async function refreshLive(silent = false) {
  if (!selectedHostId.value) return;
  if (!silent) loading.value = true;
  errorText.value = '';
  try {
    snapshot.value = await api.getHostLive(selectedHostId.value);
  } catch (err) {
    errorText.value = err instanceof Error ? err.message : '拉取主机实时状态失败';
  } finally {
    if (!silent) loading.value = false;
  }
}

async function openLogs(container: LiveContainerInfo) {
  activeLogContainer.value = container.name;
  logFilter.value = '';
  logDrawerVisible.value = true;
  await fetchLogs();
}

async function fetchLogs() {
  if (!selectedHostId.value || !activeLogContainer.value) return;
  logLoading.value = true;
  try {
    const res = await api.getContainerLogs(selectedHostId.value, activeLogContainer.value, logTail.value);
    logContent.value = res.logs || '(该容器暂无日志输出)';
  } catch (err) {
    ElMessage.error(err instanceof Error ? err.message : '拉取日志失败');
  } finally {
    logLoading.value = false;
  }
}

async function triggerContainerAction(container: LiveContainerInfo, action: 'restart' | 'start' | 'stop') {
  if (!selectedHostId.value) return;
  busyContainer.value = `${container.name}:${action}`;
  try {
    const res = await api.runContainerAction(selectedHostId.value, container.name, action);
    if (res.exit_status === 0) {
      ElMessage.success(`容器 ${container.name} 已执行 ${action}（已记入审计日志）`);
      await refreshLive(true);
    } else {
      ElMessage.error(res.output || '容器操作失败');
    }
  } catch (err) {
    ElMessage.error(err instanceof Error ? err.message : '容器操作失败');
  } finally {
    busyContainer.value = '';
  }
}

function openImportDialog(container: LiveContainerInfo) {
  importTarget.value = container;
  const hostIp = snapshot.value?.host_ip ?? '';
  const defaultUrl =
    container.published_ports.length > 0 && hostIp
      ? `http://${hostIp}:${container.published_ports[0]}`
      : `docker://${container.name}`;
  importForm.value = {
    display_name: container.name,
    healthcheck_url: defaultUrl,
  };
  importDialogVisible.value = true;
}

async function submitImportContainer() {
  if (!selectedHostId.value || !importTarget.value) return;
  importSubmitting.value = true;
  try {
    await api.importContainerAsApp(selectedHostId.value, importTarget.value.name, {
      display_name: importForm.value.display_name,
      healthcheck_url: importForm.value.healthcheck_url,
    });
    ElMessage.success(`已将 ${importTarget.value.name} 一键纳管并开启健康巡检`);
    importDialogVisible.value = false;
    await refreshLive(true);
  } catch (err) {
    ElMessage.error(err instanceof Error ? err.message : '纳管失败');
  } finally {
    importSubmitting.value = false;
  }
}

function askAiAboutContainer(container: LiveContainerInfo) {
  const portHint = container.published_ports.length
    ? `，并探测本机 ${container.published_ports[0]} 端口 HTTP 返回是否正常`
    : '';
  router.push({
    path: '/workbench',
    query: {
      hostId: selectedHostId.value,
      prompt: `帮我检查容器 ${container.name} 的运行状态、资源占用和最新日志${portHint}`,
    },
  });
}

function askAiAboutHost() {
  router.push({
    path: '/workbench',
    query: {
      hostId: selectedHostId.value,
      prompt: '全面巡检这台服务器的负载、内存、磁盘、Docker 容器和业务端口是否健康',
    },
  });
}

async function executeQuickCommand(customCmd?: string) {
  const command = (customCmd ?? cmdInput.value).trim();
  if (!command || !selectedHostId.value) return;
  cmdRunning.value = true;
  try {
    const res = await api.runHostQuickCommand(selectedHostId.value, command);
    cmdHistory.value.unshift(res);
    if (cmdHistory.value.length > 10) cmdHistory.value.pop();
    if (!customCmd) cmdInput.value = '';
  } catch (err) {
    ElMessage.error(err instanceof Error ? err.message : '命令执行被拦截或失败');
  } finally {
    cmdRunning.value = false;
  }
}

watch(selectedHostId, () => {
  cmdHistory.value = [];
  refreshLive();
});

watch(autoRefresh, (enabled) => {
  if (refreshTimer) {
    clearInterval(refreshTimer);
    refreshTimer = null;
  }
  if (enabled) {
    refreshTimer = setInterval(() => {
      refreshLive(true);
    }, 15000);
  }
});

onMounted(async () => {
  await loadHosts();
  if (selectedHostId.value) {
    await refreshLive();
  }
});

onUnmounted(() => {
  if (refreshTimer) {
    clearInterval(refreshTimer);
    refreshTimer = null;
  }
});
</script>

<template>
  <div class="space-y-5">
    <!-- Top Header & Host Switcher -->
    <header class="flex flex-wrap items-center justify-between gap-4">
      <div>
        <h1 class="text-[26px] font-bold tracking-[-0.025em] text-[#1c1c1e] leading-tight">
          主机实时运维看板
        </h1>
        <p class="text-[13px] text-[#6e6e73] mt-0.5">
          秒级直连查看宿主机资源、Docker 容器运行状态、实时日志，一键启停或反向纳管监控
        </p>
      </div>

      <div class="flex flex-wrap items-center gap-2.5">
        <el-select
          v-model="selectedHostId"
          placeholder="选择目标主机"
          style="width: 240px"
        >
          <el-option
            v-for="h in hosts"
            :key="h.id"
            :label="`${h.name} (${h.ip})`"
            :value="h.id"
          />
        </el-select>
        <el-checkbox v-model="autoRefresh" label="15秒自动刷新" border size="default" />
        <el-button :loading="loading" @click="refreshLive()">刷新数据</el-button>
        <el-button type="primary" :disabled="!selectedHostId" @click="askAiAboutHost">
          AI 一键体检
        </el-button>
      </div>
    </header>

    <!-- Empty state when no hosts -->
    <div v-if="hosts.length === 0" class="ios-card p-12 text-center space-y-3">
      <div class="text-[16px] font-semibold text-[#1c1c1e]">尚未接入任何 SSH 主机</div>
      <div class="text-[13px] text-[#6e6e73]">前往「资产与告警通知」上传私钥或密码接入服务器，即可立即解锁实时看板</div>
      <el-button type="primary" @click="router.push('/assets')">前往接入主机</el-button>
    </div>

    <el-alert v-else-if="errorText" :title="errorText" type="error" show-icon :closable="false" />

    <template v-else-if="snapshot">
      <!-- Host Identity Strip -->
      <div class="ios-card px-5 py-3 flex flex-wrap items-center justify-between gap-3 text-[13px]">
        <div class="flex flex-wrap items-center gap-3">
          <span class="flex items-center gap-1.5 font-semibold text-[#1c1c1e]">
            <span class="h-2.5 w-2.5 rounded-full bg-[#34c759]" />
            {{ snapshot.metrics.hostname || snapshot.host_name }}
          </span>
          <span class="font-mono text-[#6e6e73]">{{ snapshot.host_ip }}</span>
          <span class="px-2 py-0.5 rounded-full bg-[#007aff]/10 text-[#0062cc] text-[11px] font-semibold uppercase">
            {{ snapshot.env }}
          </span>
          <span class="text-[#6e6e73]">{{ snapshot.metrics.os_kernel }}</span>
          <span class="text-[#6e6e73]">运行时间：{{ snapshot.metrics.uptime_text }}</span>
        </div>
        <span class="text-[12px] text-[#aeaeb2]">采集时间 {{ formatTime(snapshot.collected_at) }}</span>
      </div>

      <!-- 4 Live Metric Cards -->
      <div class="grid grid-cols-1 sm:grid-cols-2 xl:grid-cols-4 gap-4">
        <div class="ios-card p-4 space-y-2.5">
          <div class="flex items-center justify-between text-[12px] text-[#6e6e73]">
            <span>CPU 负载 ({{ snapshot.metrics.cpu_cores }} 核)</span>
            <span class="font-mono font-semibold text-[#1c1c1e]">{{ snapshot.metrics.load_1m.toFixed(2) }}</span>
          </div>
          <div class="text-[22px] font-bold tracking-tight text-[#1c1c1e]">
            {{ loadPct(snapshot.metrics.load_1m, snapshot.metrics.cpu_cores) }}%
          </div>
          <div class="h-1.5 rounded-full bg-black/[0.06] overflow-hidden">
            <div
              class="h-full rounded-full transition-all"
              :class="barColor(loadPct(snapshot.metrics.load_1m, snapshot.metrics.cpu_cores))"
              :style="{ width: `${Math.max(4, loadPct(snapshot.metrics.load_1m, snapshot.metrics.cpu_cores))}%` }"
            />
          </div>
          <div class="text-[11px] text-[#6e6e73] font-mono">
            1/5/15m: {{ snapshot.metrics.load_1m }} / {{ snapshot.metrics.load_5m }} / {{ snapshot.metrics.load_15m }}
          </div>
        </div>

        <div class="ios-card p-4 space-y-2.5">
          <div class="flex items-center justify-between text-[12px] text-[#6e6e73]">
            <span>内存使用率</span>
            <span class="font-mono font-semibold text-[#1c1c1e]">{{ snapshot.metrics.mem_used_pct }}%</span>
          </div>
          <div class="text-[22px] font-bold tracking-tight text-[#1c1c1e]">
            {{ snapshot.metrics.mem_used_mb }} <span class="text-[13px] font-normal text-[#6e6e73]">/ {{ snapshot.metrics.mem_total_mb }} MB</span>
          </div>
          <div class="h-1.5 rounded-full bg-black/[0.06] overflow-hidden">
            <div
              class="h-full rounded-full transition-all"
              :class="barColor(snapshot.metrics.mem_used_pct)"
              :style="{ width: `${Math.max(4, snapshot.metrics.mem_used_pct)}%` }"
            />
          </div>
          <div class="text-[11px] text-[#6e6e73]">可用内存 {{ snapshot.metrics.mem_available_mb }} MB</div>
        </div>

        <div class="ios-card p-4 space-y-2.5">
          <div class="flex items-center justify-between text-[12px] text-[#6e6e73]">
            <span>根分区磁盘 (/)</span>
            <span class="font-mono font-semibold text-[#1c1c1e]">{{ snapshot.metrics.disk_used_pct }}%</span>
          </div>
          <div class="text-[22px] font-bold tracking-tight text-[#1c1c1e]">
            {{ snapshot.metrics.disk_used }} <span class="text-[13px] font-normal text-[#6e6e73]">/ {{ snapshot.metrics.disk_size }}</span>
          </div>
          <div class="h-1.5 rounded-full bg-black/[0.06] overflow-hidden">
            <div
              class="h-full rounded-full transition-all"
              :class="barColor(snapshot.metrics.disk_used_pct)"
              :style="{ width: `${Math.max(4, snapshot.metrics.disk_used_pct)}%` }"
            />
          </div>
          <div class="text-[11px] text-[#6e6e73]">剩余空间 {{ snapshot.metrics.disk_avail }}</div>
        </div>

        <div class="ios-card p-4 space-y-2.5">
          <div class="flex items-center justify-between text-[12px] text-[#6e6e73]">
            <span>Docker 容器</span>
            <span class="text-[#1f8b3c] font-semibold">在线</span>
          </div>
          <div class="text-[22px] font-bold tracking-tight text-[#1c1c1e]">
            {{ runningCount }} <span class="text-[13px] font-normal text-[#6e6e73]">/ {{ totalCount }} 运行中</span>
          </div>
          <div class="h-1.5 rounded-full bg-black/[0.06] overflow-hidden">
            <div
              class="h-full rounded-full bg-[#007aff] transition-all"
              :style="{ width: totalCount ? `${Math.round((runningCount / totalCount) * 100)}%` : '0%' }"
            />
          </div>
          <div class="text-[11px] text-[#6e6e73]">支持一键查看日志、重启与反向纳管</div>
        </div>
      </div>

      <!-- Docker Containers Real-time Table -->
      <section class="ios-card p-5 space-y-4">
        <div class="flex flex-wrap items-center justify-between gap-2">
          <div>
            <h2 class="text-[16px] font-semibold text-[#1c1c1e]">Docker 容器实时列表</h2>
            <p class="text-[12px] text-[#6e6e73] mt-0.5">直连宿主机采集，所有重启/启停操作自动写入审计日志</p>
          </div>
          <span class="text-[12px] text-[#6e6e73]">共 {{ snapshot.containers.length }} 个容器</span>
        </div>

        <div v-if="snapshot.containers.length === 0" class="ios-grouped-item p-8 text-center text-[13px] text-[#6e6e73]">
          该主机当前未检测到任何 Docker 容器
        </div>

        <div v-else class="space-y-2.5">
          <div
            v-for="c in snapshot.containers"
            :key="c.id"
            data-testid="live-container-row"
            class="ios-grouped-item p-4 flex flex-wrap items-center justify-between gap-4"
          >
            <div class="min-w-0 flex-1 space-y-1">
              <div class="flex flex-wrap items-center gap-2">
                <span
                  class="h-2.5 w-2.5 rounded-full shrink-0"
                  :class="c.state === 'running' ? 'bg-[#34c759]' : 'bg-[#ff3b30]'"
                />
                <span class="text-[15px] font-semibold text-[#1c1c1e]">{{ c.name }}</span>
                <span class="px-2 py-0.5 rounded-full text-[11px] font-medium bg-black/[0.05] text-[#3a3a3c]">
                  {{ c.status }}
                </span>
                <span
                  v-if="c.managed_app_id"
                  class="px-2 py-0.5 rounded-full text-[11px] font-semibold bg-[#34c759]/14 text-[#1f8b3c]"
                >
                  已纳管监控
                </span>
              </div>
              <div class="flex flex-wrap items-center gap-x-4 gap-y-1 text-[12px] text-[#6e6e73]">
                <span class="font-mono">镜像：{{ c.image }}</span>
                <span v-if="c.ports" class="font-mono text-[#007aff]">端口：{{ c.ports }}</span>
                <span v-if="c.compose_workdir" class="font-mono">目录：{{ c.compose_workdir }}</span>
              </div>
              <div class="flex flex-wrap items-center gap-4 text-[12px] font-mono text-[#3a3a3c]">
                <span>CPU {{ c.cpu_pct }}</span>
                <span>内存 {{ c.mem_usage }} ({{ c.mem_pct }})</span>
                <span>网络 {{ c.net_io }}</span>
                <span>PIDs {{ c.pids }}</span>
              </div>
            </div>

            <div class="flex flex-wrap items-center gap-1.5 shrink-0">
              <el-button size="small" plain @click="openLogs(c)">实时日志</el-button>
              <el-button size="small" type="primary" plain @click="askAiAboutContainer(c)">问 AI</el-button>
              <el-button
                v-if="!c.managed_app_id"
                data-testid="btn-import-container"
                size="small"
                type="success"
                plain
                @click="openImportDialog(c)"
              >
                纳管监控
              </el-button>
              <el-popconfirm
                :title="`确认重启容器 ${c.name}？`"
                confirm-button-text="重启"
                cancel-button-text="取消"
                @confirm="triggerContainerAction(c, 'restart')"
              >
                <template #reference>
                  <el-button
                    size="small"
                    type="warning"
                    plain
                    :loading="busyContainer === `${c.name}:restart`"
                  >
                    重启
                  </el-button>
                </template>
              </el-popconfirm>
              <el-popconfirm
                v-if="c.state === 'running'"
                :title="`确认停止容器 ${c.name}？`"
                confirm-button-text="停止"
                cancel-button-text="取消"
                @confirm="triggerContainerAction(c, 'stop')"
              >
                <template #reference>
                  <el-button
                    size="small"
                    type="danger"
                    plain
                    :loading="busyContainer === `${c.name}:stop`"
                  >
                    停止
                  </el-button>
                </template>
              </el-popconfirm>
              <el-button
                v-else
                size="small"
                type="success"
                plain
                :loading="busyContainer === `${c.name}:start`"
                @click="triggerContainerAction(c, 'start')"
              >
                启动
              </el-button>
            </div>
          </div>
        </div>
      </section>

      <!-- Bottom Quick Terminal / Ports / Processes -->
      <section class="ios-card p-5 space-y-4">
        <div class="flex flex-wrap items-center justify-between gap-3">
          <div class="ios-segmented">
            <button
              type="button"
              class="ios-segmented-btn"
              :class="{ 'is-active': bottomTab === 'terminal' }"
              @click="bottomTab = 'terminal'"
            >
              快捷命令终端
            </button>
            <button
              type="button"
              class="ios-segmented-btn"
              :class="{ 'is-active': bottomTab === 'ports' }"
              @click="bottomTab = 'ports'"
            >
              监听端口 ({{ Math.max(0, snapshot.listening_ports.length - 1) }})
            </button>
            <button
              type="button"
              class="ios-segmented-btn"
              :class="{ 'is-active': bottomTab === 'processes' }"
              @click="bottomTab = 'processes'"
            >
              Top 内存进程
            </button>
          </div>
          <span class="text-[12px] text-[#6e6e73]">只读命令直出结果，变更命令写审计日志，L3 毁灭性命令强制拦截</span>
        </div>

        <div v-if="bottomTab === 'terminal'" class="space-y-3">
          <div class="flex flex-wrap gap-2">
            <button
              v-for="p in quickPresets"
              :key="p.cmd"
              type="button"
              class="px-3 py-1 rounded-full text-[12px] font-medium bg-[#007aff]/10 text-[#0062cc] hover:bg-[#007aff]/18 transition-colors"
              @click="executeQuickCommand(p.cmd)"
            >
              {{ p.label }} ({{ p.cmd }})
            </button>
          </div>
          <div class="flex gap-2.5">
            <el-input
              v-model="cmdInput"
              placeholder="输入命令直接在此主机执行，例如：curl -I http://127.0.0.1:80 或 docker ps -a"
              @keyup.enter="executeQuickCommand()"
            />
            <el-button type="primary" :loading="cmdRunning" @click="executeQuickCommand()">执行</el-button>
          </div>

          <div v-if="cmdHistory.length" class="space-y-2.5">
            <div v-for="(item, idx) in cmdHistory" :key="idx" class="ios-code-panel p-4 space-y-2">
              <div class="flex items-center justify-between text-[12px]">
                <span class="text-[#30d158] font-semibold">$ {{ item.command }}</span>
                <span class="text-[#98989d]">
                  退出码 {{ item.exit_status }} · {{ item.risk_level }}
                </span>
              </div>
              <pre class="text-[12px] leading-relaxed whitespace-pre-wrap break-words text-[#f2f2f7] m-0">{{ item.output || '(无输出)' }}</pre>
            </div>
          </div>
        </div>

        <div v-else-if="bottomTab === 'ports'" class="ios-code-panel p-4">
          <pre class="text-[12px] leading-relaxed whitespace-pre-wrap break-words m-0">{{ snapshot.listening_ports.join('\n') || '无监听端口数据' }}</pre>
        </div>

        <div v-else class="ios-code-panel p-4">
          <pre class="text-[12px] leading-relaxed whitespace-pre-wrap break-words m-0">{{ snapshot.top_processes.join('\n') || '无进程数据' }}</pre>
        </div>
      </section>
    </template>

    <!-- Live Container Logs Drawer -->
    <el-drawer v-model="logDrawerVisible" :title="`容器实时日志 — ${activeLogContainer}`" size="60%">
      <div class="space-y-3">
        <div class="flex flex-wrap items-center gap-2.5">
          <el-input v-model="logFilter" placeholder="关键字过滤（如 error / 502 / warn）" class="flex-1" clearable />
          <el-select v-model="logTail" style="width: 120px" @change="fetchLogs">
            <el-option label="最近 100 行" :value="100" />
            <el-option label="最近 150 行" :value="150" />
            <el-option label="最近 300 行" :value="300" />
            <el-option label="最近 500 行" :value="500" />
          </el-select>
          <el-button type="primary" :loading="logLoading" @click="fetchLogs">刷新日志</el-button>
        </div>
        <div class="ios-code-panel p-4 min-h-[420px]">
          <pre class="text-[12px] leading-relaxed whitespace-pre-wrap break-words m-0">{{ filteredLogText }}</pre>
        </div>
      </div>
    </el-drawer>

    <!-- One-Click Reverse Import Dialog -->
    <el-dialog v-model="importDialogVisible" title="一键纳管存量容器并开启健康巡检" width="480px">
      <div class="space-y-3">
        <p class="text-[13px] text-[#6e6e73]">
          纳管后，平台后台探针将持续监测该服务的可用性（支持 HTTP/TCP 或 <code>docker://容器名</code> 存活检查），异常时自动推送告警并触发 AI 诊断。
        </p>
        <div>
          <div class="text-[12px] font-medium text-[#6e6e73] mb-1">应用显示名称</div>
          <el-input v-model="importForm.display_name" />
        </div>
        <div>
          <div class="text-[12px] font-medium text-[#6e6e73] mb-1">健康巡检地址</div>
          <el-input
            v-model="importForm.healthcheck_url"
            placeholder="例如 http://192.0.2.42:80 或 docker://demo-api"
          />
          <div class="text-[11px] text-[#6e6e73] mt-1">
            支持 <code>http(s)://...</code>、<code>tcp://ip:port</code> 或 <code>docker://容器名</code>
          </div>
        </div>
      </div>
      <template #footer>
        <el-button @click="importDialogVisible = false">取消</el-button>
        <el-button type="primary" :loading="importSubmitting" @click="submitImportContainer">
          确认纳管并开启监控
        </el-button>
      </template>
    </el-dialog>
  </div>
</template>
