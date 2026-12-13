<script setup lang="ts">
import { ref } from 'vue';
import { api } from '../../app/api';
import type { HostLiveSnapshot, HostCommandResponse } from './types';

const props = defineProps<{ snapshot: HostLiveSnapshot }>();
const tabs = [
  { id: 'terminal', label: '快捷命令终端' },
  { id: 'ports', label: '监听端口' },
  { id: 'processes', label: 'Top 内存进程' },
] as const;
const tab = ref<(typeof tabs)[number]['id']>('terminal');
const presets = [
  { label: '系统负载', cmd: 'uptime' },
  { label: '内存使用', cmd: 'free -h' },
  { label: '磁盘空间', cmd: 'df -h' },
  { label: '监听端口', cmd: 'ss -tulnp' },
  { label: '内核 OOM 日志', cmd: 'dmesg -T' },
  { label: 'Docker 镜像', cmd: 'docker images' },
];
const input = ref('');
const confirming = ref(false);
const running = ref(false);
const history = ref<HostCommandResponse[]>([]);
const errorText = ref('');

async function execute(preset?: string) {
  const command = preset ?? input.value.trim();
  if (running.value || !command) return;
  confirming.value = false;
  running.value = true;
  errorText.value = '';
  try {
    const result = await api.runHostQuickCommand(props.snapshot.host_id, command);
    history.value.unshift(result);
    if (history.value.length > 10) history.value.pop();
    if (!preset) input.value = '';
  } catch (error) {
    errorText.value = error instanceof Error ? error.message : '命令被拦截或执行失败';
  } finally {
    running.value = false;
  }
}
</script>

<template>
  <section class="panel">
    <div class="panel-head flex-wrap gap-3">
      <h2>主机诊断</h2>
      <div class="segmented flex-wrap" role="group" aria-label="诊断内容">
        <button v-for="item in tabs" :key="item.id" type="button" class="segmented-btn" :class="{ 'is-active': tab === item.id }"
          :aria-pressed="tab === item.id" @click="tab = item.id">{{ item.label }}</button>
      </div>
    </div>
    <div v-if="tab === 'terminal'" class="p-4 space-y-3">
      <p class="muted text-xs break-all">目标 {{ snapshot.host_name }} ({{ snapshot.host_ip }}) · 预设命令点击即执行，手动输入的命令需要确认。</p>
      <div class="flex flex-wrap gap-2 presets">
        <el-button v-for="item in presets" :key="item.cmd" :disabled="running" @click="execute(item.cmd)">
          {{ item.label }} <span class="mono ml-2 text-xs">{{ item.cmd }}</span>
        </el-button>
      </div>
      <form class="flex items-center gap-2" @submit.prevent="confirming = !!input.trim() && !running">
        <el-input v-model="input" aria-label="主机命令" placeholder="输入主机命令" :disabled="running" />
        <el-button native-type="submit" type="primary" :loading="running" :disabled="!input.trim()">执行</el-button>
      </form>
      <el-alert v-if="errorText" :title="errorText" type="error" :closable="false" />
      <div v-for="(item, i) in history" :key="i" class="space-y-1">
        <div class="flex flex-wrap justify-between gap-2 text-xs">
          <strong class="mono break-all">$ {{ item.command }}</strong>
          <span :class="item.exit_status === 0 ? 'muted' : 'text-[var(--danger)]'">退出码 {{ item.exit_status }} · {{ item.risk_level }}</span>
        </div>
        <pre class="code-panel">{{ item.output || '（无输出）' }}</pre>
      </div>
    </div>
    <div v-else class="p-4">
      <pre v-if="tab === 'ports'" class="code-panel">{{ snapshot.listening_ports.join('\n') || '未采集到监听端口' }}</pre>
      <pre v-else class="code-panel">{{ snapshot.top_processes.join('\n') || '未采集到进程信息' }}</pre>
    </div>
    <el-dialog v-model="confirming" title="确认执行命令" width="min(480px, 94vw)" :close-on-click-modal="false">
      <p class="mb-3 break-all">目标 {{ snapshot.env.toUpperCase() }} · {{ snapshot.host_name }} ({{ snapshot.host_ip }})</p>
      <pre class="code-panel">{{ input.trim() }}</pre>
      <template #footer>
        <el-button @click="confirming = false">取消</el-button>
        <el-button type="primary" @click="execute()">确认执行</el-button>
      </template>
    </el-dialog>
  </section>
</template>

<style scoped>
.presets .el-button { margin: 0; }
</style>
