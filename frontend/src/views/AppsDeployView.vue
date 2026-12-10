<script setup lang="ts">
import { nextTick, onMounted, onUnmounted, ref } from 'vue';
import { ElMessage } from 'element-plus';
import * as monaco from 'monaco-editor/esm/vs/editor/editor.api';
import 'monaco-editor/esm/vs/basic-languages/yaml/yaml.contribution';
import { Terminal } from '@xterm/xterm';
import { api } from '../api/client';
import { pickSafePrefillArtifact } from './deployPrefill';
import type { ApplicationRead, AppProbeResult, HostRead, K8sClusterRead, RegistryRead, ReleaseRead } from '../types/domain';

const apps = ref<ApplicationRead[]>([]);
const hosts = ref<HostRead[]>([]);
const clusters = ref<K8sClusterRead[]>([]);
const registries = ref<RegistryRead[]>([]);
const selectedApp = ref<ApplicationRead | null>(null);
const releases = ref<ReleaseRead[]>([]);
const probeResults = ref<Record<string, AppProbeResult>>({});
const probingAppId = ref('');

const createDialogVisible = ref(false);
const appForm = ref({
  name: '',
  slug: '',
  env: 'prod',
  target_type: 'docker_compose',
  host_id: '' as string | null,
  cluster_id: '' as string | null,
  registry_id: '' as string | null,
  namespace: 'default',
  healthcheck_url: '',
});

const deployDrawerVisible = ref(false);
const artifactContent = ref('');
const envPairs = ref<Array<{ key: string; value: string }>>([]);
const secretPairs = ref<Array<{ key: string; value: string }>>([]);
const releaseNote = ref('');
const redactedPrefillWarning = ref(false);
const deploying = ref(false);

const editorEl = ref<HTMLDivElement | null>(null);
const termEl = ref<HTMLDivElement | null>(null);
let monacoEditor: monaco.editor.IStandaloneCodeEditor | null = null;
let xterm: Terminal | null = null;

async function refreshAll() {
  const [a, h, c, r] = await Promise.all([
    api.listApps(),
    api.listHosts(),
    api.listK8sClusters(),
    api.listRegistries(),
  ]);
  apps.value = a;
  hosts.value = h;
  clusters.value = c;
  registries.value = r;
  if (selectedApp.value) {
    releases.value = await api.listReleases(selectedApp.value.id);
  }
}

async function selectApp(app: ApplicationRead) {
  selectedApp.value = app;
  releases.value = await api.listReleases(app.id);
}

async function handleProbeNow(app: ApplicationRead) {
  probingAppId.value = app.id;
  try {
    const res = await api.probeAppNow(app.id);
    probeResults.value[app.id] = res;
    if (res.healthy) {
      ElMessage.success(`${app.name} 巡检健康：${res.detail}`);
    } else {
      ElMessage.warning(`${app.name} 巡检异常：${res.detail}`);
    }
  } catch (err) {
    ElMessage.error(err instanceof Error ? err.message : '巡检失败');
  } finally {
    probingAppId.value = '';
  }
}

async function handleDeleteApp(app: ApplicationRead) {
  try {
    await api.deleteApp(app.id);
    ElMessage.success(`已删除应用 ${app.name}`);
    if (selectedApp.value?.id === app.id) {
      selectedApp.value = null;
      releases.value = [];
    }
    await refreshAll();
  } catch (err) {
    ElMessage.error(err instanceof Error ? err.message : '删除应用失败');
  }
}

async function handleCreateApp() {
  try {
    await api.createApp({
      ...appForm.value,
      host_id: appForm.value.target_type === 'docker_compose' ? appForm.value.host_id || null : null,
      cluster_id: appForm.value.target_type === 'k8s_manifest' ? appForm.value.cluster_id || null : null,
      registry_id: appForm.value.registry_id || null,
      healthcheck_url: appForm.value.healthcheck_url || null,
    });
    createDialogVisible.value = false;
    ElMessage.success('应用创建成功');
    await refreshAll();
  } catch (err) {
    ElMessage.error(err instanceof Error ? err.message : '创建应用失败');
  }
}

function cleanupDrawerInstances() {
  monacoEditor?.dispose();
  monacoEditor = null;
  xterm?.dispose();
  xterm = null;
}

function defaultTemplateFor(app: ApplicationRead): string {
  if (app.target_type === 'k8s_manifest') {
    return `apiVersion: apps/v1\nkind: Deployment\nmetadata:\n  name: ${app.slug}\n  namespace: ${app.namespace}\nspec:\n  replicas: 2\n  selector:\n    matchLabels:\n      app: ${app.slug}\n  template:\n    metadata:\n      labels:\n        app: ${app.slug}\n    spec:\n      containers:\n        - name: ${app.slug}\n          image: nginx:alpine\n`;
  }
  return `services:\n  ${app.slug}:\n    image: nginx:alpine\n    ports:\n      - "8080:80"\n`;
}

async function openDeployDrawer(app: ApplicationRead) {
  cleanupDrawerInstances();
  selectedApp.value = app;
  envPairs.value = [];
  secretPairs.value = [];
  releaseNote.value = '';
  releases.value = await api.listReleases(app.id);
  const choice = pickSafePrefillArtifact(releases.value, defaultTemplateFor(app));
  artifactContent.value = choice.content;
  redactedPrefillWarning.value = choice.hadRedactedLatest;
  deployDrawerVisible.value = true;
  await nextTick();
  if (editorEl.value) {
    monacoEditor = monaco.editor.create(editorEl.value, {
      value: artifactContent.value,
      language: 'yaml',
      theme: 'vs',
      minimap: { enabled: false },
      automaticLayout: true,
    });
    monacoEditor.onDidChangeModelContent(() => {
      artifactContent.value = monacoEditor?.getValue() || '';
    });
  }
  if (termEl.value) {
    xterm = new Terminal({ rows: 9, theme: { background: '#1c1c1e', foreground: '#f2f2f7' } });
    xterm.open(termEl.value);
    xterm.writeln(`[senvt-deployer] Ready to stream deployment for ${app.slug}...`);
  }
}

async function handleDeploySubmit() {
  if (!selectedApp.value) return;
  deploying.value = true;
  xterm?.writeln(`\r\n$ deploy ${selectedApp.value.slug}`);
  try {
    const env_vars = Object.fromEntries(envPairs.value.filter((p) => p.key).map((p) => [p.key, p.value]));
    const secret_vars = Object.fromEntries(secretPairs.value.filter((p) => p.key).map((p) => [p.key, p.value]));
    const rel = await api.deployReleaseStream(
      selectedApp.value.id,
      {
        artifact_content: artifactContent.value,
        env_vars,
        secret_vars,
        note: releaseNote.value,
      },
      (line) => {
        for (const sub of line.split('\n')) {
          xterm?.writeln(sub);
        }
      },
    );
    xterm?.writeln(`[OK] Published Release v${rel.version} (${rel.status})`);
    ElMessage.success(`发布成功：v${rel.version}`);
    await refreshAll();
  } catch (err) {
    const msg = err instanceof Error ? err.message : '发布失败';
    xterm?.writeln(`[ERROR] ${msg}`);
    ElMessage.error(msg);
  } finally {
    deploying.value = false;
  }
}

async function handleRollback(version: number) {
  if (!selectedApp.value) return;
  try {
    const rel = await api.rollbackRelease(selectedApp.value.id, version);
    ElMessage.success(`已回滚至 v${version}（生成新版本 v${rel.version}）`);
    await refreshAll();
  } catch (err) {
    ElMessage.error(err instanceof Error ? err.message : '回滚失败');
  }
}

onMounted(refreshAll);

onUnmounted(() => {
  cleanupDrawerInstances();
});
</script>

<template>
  <div class="space-y-6">
    <header class="flex flex-wrap items-end justify-between gap-4">
      <div>
        <h1 class="text-[28px] font-bold tracking-[-0.025em] text-[#1c1c1e] leading-tight">
          应用部署中心
        </h1>
        <p class="text-[14px] text-[#6e6e73] mt-1">
          零客户端发布 Docker Compose 与 Kubernetes 清单，保留不可变版本快照并支持一键回滚
        </p>
      </div>
      <el-button type="primary" @click="createDialogVisible = true">新建应用</el-button>
    </header>

    <div class="grid grid-cols-1 lg:grid-cols-12 gap-5 items-start">
      <!-- Left: App List -->
      <div class="lg:col-span-5 ios-card overflow-hidden">
        <div class="px-5 py-3.5 border-b border-black/[0.06] flex items-center justify-between">
          <span class="text-[14px] font-semibold text-[#1c1c1e]">已纳管应用</span>
          <span class="text-[12px] font-medium px-2 py-0.5 rounded-full bg-black/[0.05] text-[#6e6e73]">
            {{ apps.length }}
          </span>
        </div>

        <div v-if="apps.length === 0" class="px-6 py-12 text-center space-y-1.5">
          <div class="text-[14px] font-medium text-[#3a3a3c]">尚未创建应用</div>
          <div class="text-[12px] text-[#6e6e73]">点击右上角「新建应用」绑定主机或 K8s 集群开始发布</div>
        </div>

        <div v-else class="divide-y divide-black/[0.06]">
          <div
            v-for="app in apps"
            :key="app.id"
            class="px-5 py-4 cursor-pointer transition-colors"
            :class="selectedApp?.id === app.id ? 'bg-[#007aff]/[0.07]' : 'hover:bg-black/[0.02]'"
            @click="selectApp(app)"
          >
            <div class="flex items-center justify-between gap-2">
              <div>
                <div class="text-[15px] font-semibold text-[#1c1c1e]">{{ app.name }}</div>
                <div class="text-[12px] font-mono text-[#6e6e73] mt-0.5">{{ app.slug }} ({{ app.target_type }})</div>
              </div>
              <span
                class="px-2.5 py-0.5 rounded-full text-[11px] font-semibold uppercase"
                :class="app.env === 'prod' ? 'bg-[#ff3b30]/14 text-[#c81e15]' : 'bg-[#007aff]/12 text-[#0062cc]'"
              >
                {{ app.env }}
              </span>
            </div>
            <div v-if="app.healthcheck_url" class="mt-2 flex flex-wrap items-center gap-2 text-[11px]">
              <span class="font-mono text-[#6e6e73] truncate">探针：{{ app.healthcheck_url }}</span>
              <span
                v-if="probeResults[app.id]"
                class="px-2 py-0.5 rounded-full font-semibold"
                :class="probeResults[app.id].healthy ? 'bg-[#34c759]/14 text-[#1f8b3c]' : 'bg-[#ff3b30]/14 text-[#c81e15]'"
              >
                {{ probeResults[app.id].healthy ? '健康' : '异常' }} · {{ probeResults[app.id].detail }}
              </span>
            </div>
            <div class="mt-3 flex flex-wrap items-center justify-between gap-2 text-[12px]">
              <span class="text-[#6e6e73]">当前版本：<strong class="text-[#1c1c1e] font-mono">v{{ app.active_version }}</strong></span>
              <div class="flex items-center gap-1.5">
                <el-button
                  v-if="app.healthcheck_url"
                  size="small"
                  type="success"
                  plain
                  :loading="probingAppId === app.id"
                  @click.stop="handleProbeNow(app)"
                >
                  立即巡检
                </el-button>
                <el-button size="small" type="primary" plain @click.stop="openDeployDrawer(app)">发布</el-button>
                <el-popconfirm
                  :title="`确认移除应用 ${app.name}？`"
                  confirm-button-text="删除"
                  cancel-button-text="取消"
                  @confirm="handleDeleteApp(app)"
                >
                  <template #reference>
                    <el-button size="small" type="danger" plain @click.stop>删</el-button>
                  </template>
                </el-popconfirm>
              </div>
            </div>
          </div>
        </div>
      </div>

      <!-- Right: Release Snapshots -->
      <div class="lg:col-span-7 ios-card p-6 space-y-4">
        <div class="text-[15px] font-semibold text-[#1c1c1e]">
          {{ selectedApp ? `${selectedApp.name} — 版本快照与脱敏 Diff` : '请选择左侧应用查看发布历史' }}
        </div>

        <div v-if="selectedApp && releases.length === 0" class="py-10 text-center text-[13px] text-[#6e6e73]">
          该应用暂无发布记录，点击「发布新版本」推送首个制品快照
        </div>

        <div
          v-for="rel in releases"
          :key="rel.id"
          class="ios-grouped-item p-4 space-y-2.5"
        >
          <div class="flex flex-wrap items-center justify-between gap-2">
            <div class="flex items-center gap-2">
              <span class="font-mono font-semibold text-[#007aff] text-[14px]">v{{ rel.version }}</span>
              <span
                class="px-2 py-0.5 rounded-full text-[11px] font-semibold"
                :class="rel.status === 'succeeded' ? 'bg-[#34c759]/14 text-[#1f8b3c]' : 'bg-[#ff3b30]/14 text-[#c81e15]'"
              >
                {{ rel.status }}
              </span>
              <span v-if="rel.rollback_from_version" class="text-[12px] text-[#b26200] font-medium">
                回滚自 v{{ rel.rollback_from_version }}
              </span>
            </div>
            <el-button
              v-if="rel.status === 'succeeded' && selectedApp && rel.version !== selectedApp.active_version"
              size="small"
              type="warning"
              plain
              @click="handleRollback(rel.version)"
            >
              一键回滚到此版本
            </el-button>
          </div>
          <div class="text-[12px] text-[#6e6e73]">操作人：{{ rel.operator }}，备注：{{ rel.note || '无' }}</div>
          <div v-if="Object.keys(rel.secret_change_flags).length" class="flex flex-wrap gap-2 text-[11px]">
            <span
              v-for="(flag, key) in rel.secret_change_flags"
              :key="key"
              class="px-2 py-0.5 rounded-full bg-[#ff9500]/16 text-[#9a5400] font-mono"
            >
              {{ key }}: {{ flag }}
            </span>
          </div>
          <pre
            v-if="rel.artifact_unified_diff"
            class="ios-code-panel text-[12px] p-3.5 overflow-x-auto"
          >{{ rel.artifact_unified_diff }}</pre>
        </div>
      </div>
    </div>

    <el-dialog v-model="createDialogVisible" title="新建平台纳管应用" width="520px">
      <el-form label-position="top">
        <el-form-item label="应用名称"><el-input v-model="appForm.name" /></el-form-item>
        <el-form-item label="应用标识 Slug（小写字母、数字与横线）"><el-input v-model="appForm.slug" /></el-form-item>
        <div class="grid grid-cols-2 gap-3">
          <el-form-item label="环境">
            <el-select v-model="appForm.env" class="w-full">
              <el-option label="PROD" value="prod" />
              <el-option label="STAGING" value="staging" />
              <el-option label="DEV" value="dev" />
            </el-select>
          </el-form-item>
          <el-form-item label="部署载体">
            <el-select v-model="appForm.target_type" class="w-full">
              <el-option label="Docker Compose (SSH)" value="docker_compose" />
              <el-option label="Kubernetes YAML" value="k8s_manifest" />
            </el-select>
          </el-form-item>
        </div>
        <el-form-item v-if="appForm.target_type === 'docker_compose'" label="目标主机">
          <el-select v-model="appForm.host_id" class="w-full">
            <el-option v-for="h in hosts" :key="h.id" :label="`${h.name} (${h.ip})`" :value="h.id" />
          </el-select>
        </el-form-item>
        <el-form-item v-else label="目标 K8s 集群">
          <el-select v-model="appForm.cluster_id" class="w-full">
            <el-option v-for="c in clusters" :key="c.id" :label="c.name" :value="c.id" />
          </el-select>
        </el-form-item>
        <el-form-item label="关联私有镜像仓库（可选）">
          <el-select v-model="appForm.registry_id" clearable class="w-full">
            <el-option v-for="r in registries" :key="r.id" :label="`${r.name} (${r.url})`" :value="r.id" />
          </el-select>
        </el-form-item>
        <el-form-item label="健康检查探针 URL（可选，内置巡检兜底报警）">
          <el-input v-model="appForm.healthcheck_url" placeholder="http://10.0.1.15:8080/healthz" />
        </el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="createDialogVisible = false">取消</el-button>
        <el-button type="primary" @click="handleCreateApp">创建应用</el-button>
      </template>
    </el-dialog>

    <el-drawer
      v-model="deployDrawerVisible"
      :title="`发布新版本 — ${selectedApp?.name || ''}`"
      size="55%"
      destroy-on-close
      @closed="cleanupDrawerInstances"
    >
      <div class="space-y-4">
        <el-alert
          v-if="redactedPrefillWarning"
          type="warning"
          show-icon
          :closable="false"
          title="上一成功版本包含已脱敏的内联敏感值，已自动跳过脱敏文本以避免误发布 [REDACTED]；请通过下方「加密业务 Secret」安全注入密钥。"
        />
        <div>
          <div class="text-[12px] font-medium text-[#6e6e73] mb-1.5">YAML / Docker Compose 制品清单</div>
          <div ref="editorEl" class="h-64 rounded-[14px] border border-black/[0.12] overflow-hidden" />
        </div>
        <el-input v-model="releaseNote" placeholder="本次发布说明（请勿填写明文密钥）" />
        <div class="grid grid-cols-2 gap-4">
          <div class="ios-grouped-item p-3 space-y-2">
            <div class="flex items-center justify-between text-[12px] font-medium text-[#3a3a3c]">
              <span>普通环境变量</span>
              <el-button size="small" text type="primary" @click="envPairs.push({ key: '', value: '' })">+ 添加</el-button>
            </div>
            <div v-for="(item, idx) in envPairs" :key="idx" class="flex gap-2">
              <el-input v-model="item.key" placeholder="KEY" size="small" />
              <el-input v-model="item.value" placeholder="VALUE" size="small" />
            </div>
          </div>
          <div class="ios-grouped-item p-3 space-y-2">
            <div class="flex items-center justify-between text-[12px] font-medium text-[#b26200]">
              <span>加密业务 Secret</span>
              <el-button size="small" text type="warning" @click="secretPairs.push({ key: '', value: '' })">+ 添加</el-button>
            </div>
            <div v-for="(item, idx) in secretPairs" :key="idx" class="flex gap-2">
              <el-input v-model="item.key" placeholder="SECRET_KEY" size="small" />
              <el-input v-model="item.value" type="password" show-password placeholder="SECRET_VAL" size="small" />
            </div>
          </div>
        </div>
        <el-button type="primary" :loading="deploying" @click="handleDeploySubmit">执行流式发布并固化快照</el-button>

        <!-- macOS Window Styled Live Xterm Output -->
        <div class="rounded-[16px] overflow-hidden border border-black/[0.14] bg-[#1c1c1e]">
          <div class="px-3.5 py-2 bg-[#2c2c2e] flex items-center gap-1.5">
            <span class="h-2.5 w-2.5 rounded-full bg-[#ff5f57]" />
            <span class="h-2.5 w-2.5 rounded-full bg-[#febc2e]" />
            <span class="h-2.5 w-2.5 rounded-full bg-[#28c840]" />
            <span class="ml-2 text-[11px] text-[#aeaeb2] font-mono">实时远端发布日志流</span>
          </div>
          <div ref="termEl" class="p-2.5" />
        </div>
      </div>
    </el-drawer>
  </div>
</template>
