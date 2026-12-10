<script setup lang="ts">
import { nextTick, onMounted, onUnmounted, ref } from 'vue';
import { ElMessage } from 'element-plus';
import * as monaco from 'monaco-editor/esm/vs/editor/editor.api';
import 'monaco-editor/esm/vs/basic-languages/yaml/yaml.contribution';
import { Terminal } from '@xterm/xterm';
import { api } from '../api/client';
import { pickSafePrefillArtifact } from './deployPrefill';
import type { ApplicationRead, HostRead, K8sClusterRead, RegistryRead, ReleaseRead } from '../types/domain';

const apps = ref<ApplicationRead[]>([]);
const hosts = ref<HostRead[]>([]);
const clusters = ref<K8sClusterRead[]>([]);
const registries = ref<RegistryRead[]>([]);
const selectedApp = ref<ApplicationRead | null>(null);
const releases = ref<ReleaseRead[]>([]);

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
      theme: 'vs-dark',
      minimap: { enabled: false },
      automaticLayout: true,
    });
    monacoEditor.onDidChangeModelContent(() => {
      artifactContent.value = monacoEditor?.getValue() || '';
    });
  }
  if (termEl.value) {
    xterm = new Terminal({ rows: 9, theme: { background: '#020617' } });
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
  <div class="space-y-5">
    <header class="flex items-center justify-between">
      <div>
        <h1 class="text-xl font-semibold text-white">轻量制品应用部署中心（路线 A）</h1>
        <p class="text-sm text-slate-400">Docker Compose / K8s YAML 零客户端发布 · 不可变快照与一键回滚 · 实时流式发布日志</p>
      </div>
      <el-button type="primary" @click="createDialogVisible = true">新建应用</el-button>
    </header>

    <div class="grid grid-cols-1 lg:grid-cols-12 gap-5">
      <div class="lg:col-span-5 space-y-3">
        <div
          v-for="app in apps"
          :key="app.id"
          class="rounded-xl border p-4 cursor-pointer transition-colors"
          :class="selectedApp?.id === app.id ? 'border-emerald-500/60 bg-emerald-500/10' : 'border-slate-800 bg-slate-900/70'"
          @click="selectApp(app)"
        >
          <div class="flex items-center justify-between">
            <div>
              <div class="font-semibold text-white">{{ app.name }}</div>
              <div class="text-xs font-mono text-slate-400">{{ app.slug }} · {{ app.target_type }}</div>
            </div>
            <el-tag :type="app.env === 'prod' ? 'danger' : 'info'" size="small">{{ app.env.toUpperCase() }}</el-tag>
          </div>
          <div class="mt-3 flex items-center justify-between text-xs text-slate-400">
            <span>当前活跃版本：v{{ app.active_version }}</span>
            <el-button size="small" type="primary" plain @click.stop="openDeployDrawer(app)">发布新版本</el-button>
          </div>
        </div>
      </div>

      <div class="lg:col-span-7 rounded-xl border border-slate-800 bg-slate-900/70 p-5 space-y-4">
        <div class="text-sm font-medium text-slate-200">
          {{ selectedApp ? `${selectedApp.name} — 版本快照与脱敏 Diff` : '请选择左侧应用查看发布历史' }}
        </div>
        <div v-for="rel in releases" :key="rel.id" class="rounded-lg border border-slate-800 bg-slate-950/70 p-4 space-y-2">
          <div class="flex items-center justify-between">
            <div class="flex items-center gap-2">
              <span class="font-mono font-semibold text-emerald-300">v{{ rel.version }}</span>
              <el-tag :type="rel.status === 'succeeded' ? 'success' : 'danger'" size="small">{{ rel.status }}</el-tag>
              <span v-if="rel.rollback_from_version" class="text-xs text-amber-300">回滚自 v{{ rel.rollback_from_version }}</span>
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
          <div class="text-xs text-slate-400">操作人：{{ rel.operator }} · 备注：{{ rel.note || '-' }}</div>
          <div v-if="Object.keys(rel.secret_change_flags).length" class="flex flex-wrap gap-2 text-xs">
            <span
              v-for="(flag, key) in rel.secret_change_flags"
              :key="key"
              class="px-2 py-0.5 rounded bg-amber-500/15 text-amber-300 font-mono"
            >
              {{ key }}: {{ flag }}
            </span>
          </div>
          <pre
            v-if="rel.artifact_unified_diff"
            class="text-xs font-mono text-slate-300 bg-slate-900 p-3 rounded overflow-x-auto"
          >{{ rel.artifact_unified_diff }}</pre>
        </div>
      </div>
    </div>

    <el-dialog v-model="createDialogVisible" title="新建平台纳管应用" width="520px">
      <el-form label-position="top">
        <el-form-item label="应用名称"><el-input v-model="appForm.name" /></el-form-item>
        <el-form-item label="应用标识 Slug (小写字母/数字/横线)"><el-input v-model="appForm.slug" /></el-form-item>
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
        <el-form-item label="关联私有镜像仓库 (可选)">
          <el-select v-model="appForm.registry_id" clearable class="w-full">
            <el-option v-for="r in registries" :key="r.id" :label="`${r.name} (${r.url})`" :value="r.id" />
          </el-select>
        </el-form-item>
        <el-form-item label="健康检查探针 URL (可选，内置巡检兜底报警)">
          <el-input v-model="appForm.healthcheck_url" placeholder="http://10.0.1.15:8080/healthz" />
        </el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="createDialogVisible = false">取消</el-button>
        <el-button type="primary" @click="handleCreateApp">创建</el-button>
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
          <div class="text-xs text-slate-400 mb-1">YAML / Docker Compose 制品清单 (Monaco Editor)</div>
          <div ref="editorEl" class="h-64 rounded border border-slate-700 overflow-hidden" />
        </div>
        <el-input v-model="releaseNote" placeholder="本次发布说明（严禁填写明文密钥）" />
        <div class="grid grid-cols-2 gap-4">
          <div class="space-y-2">
            <div class="flex items-center justify-between text-xs text-slate-300">
              <span>普通环境变量</span>
              <el-button size="small" text @click="envPairs.push({ key: '', value: '' })">+ 添加</el-button>
            </div>
            <div v-for="(item, idx) in envPairs" :key="idx" class="flex gap-2">
              <el-input v-model="item.key" placeholder="KEY" size="small" />
              <el-input v-model="item.value" placeholder="VALUE" size="small" />
            </div>
          </div>
          <div class="space-y-2">
            <div class="flex items-center justify-between text-xs text-amber-300">
              <span>加密业务 Secret (Diff 自动掩码)</span>
              <el-button size="small" text @click="secretPairs.push({ key: '', value: '' })">+ 添加</el-button>
            </div>
            <div v-for="(item, idx) in secretPairs" :key="idx" class="flex gap-2">
              <el-input v-model="item.key" placeholder="SECRET_KEY" size="small" />
              <el-input v-model="item.value" type="password" show-password placeholder="SECRET_VAL" size="small" />
            </div>
          </div>
        </div>
        <el-button type="primary" :loading="deploying" @click="handleDeploySubmit">执行流式发布并固化快照</el-button>
        <div>
          <div class="text-xs text-slate-400 mb-1">实时远端发布日志流 (Xterm.js)</div>
          <div ref="termEl" class="rounded border border-slate-800 p-2 bg-slate-950" />
        </div>
      </div>
    </el-drawer>
  </div>
</template>
