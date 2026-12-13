<script setup lang="ts">
import { computed, onMounted, reactive, ref, shallowRef, watch } from 'vue';
import { useRoute } from 'vue-router';
import { api } from '../../app/api';
import AppIcon from '../../shared/AppIcon.vue';
import type { EnvironmentType } from '../../shared/types';
import type { InspectionRequest, InspectionThresholds } from './types';

const props = defineProps<{ busy: boolean; blocked: boolean }>();
const emit = defineEmits<{ start: [request: InspectionRequest] }>();
const route = useRoute();
const loading = ref(true);
const error = ref('');
const search = ref('');
const environment = ref<EnvironmentType | ''>('');
const thresholds = reactive<InspectionThresholds>({ disk_pct: 85, memory_pct: 90, load_per_core: 1.5 });
const selected = ref(new Set<string>());
interface Target {
  id: string;
  key: string;
  name: string;
  env: EnvironmentType;
  detail: string;
  skipReason: string;
}
const hosts = shallowRef<Target[]>([]);
const apps = shallowRef<Target[]>([]);
const groups = computed(() => {
  const query = search.value.trim().toLowerCase();
  const filtered = (targets: Target[]) => !environment.value && !query ? targets : targets.filter((target) =>
    (!environment.value || target.env === environment.value)
    && (!query || `${target.name} ${target.detail}`.toLowerCase().includes(query)));
  return [
    { icon: 'hosts', title: '主机', targets: filtered(hosts.value) },
    { icon: 'apps', title: '应用', targets: filtered(apps.value) },
  ] as const;
});
const selectedHosts = computed(() => hosts.value.filter((target) => selected.value.has(target.key)));
const selectedApps = computed(() => apps.value.filter((target) => selected.value.has(target.key)));
const chosen = computed(() => [...selectedHosts.value, ...selectedApps.value]);
const skipped = computed(() => chosen.value.filter((target) => target.skipReason).length);
const hidden = computed(() => {
  if (!selected.value.size || (!search.value && !environment.value)) return 0;
  let count = selected.value.size;
  for (const group of groups.value) {
    for (const target of group.targets) if (selected.value.has(target.key)) count--;
  }
  return count;
});
const validThresholds = computed(() => thresholds.disk_pct >= 1 && thresholds.disk_pct <= 100
  && thresholds.memory_pct >= 1 && thresholds.memory_pct <= 100
  && thresholds.load_per_core >= 0.1 && thresholds.load_per_core <= 100);
const ready = computed(() => !props.blocked && !props.busy && !loading.value && validThresholds.value
  && selected.value.size > 0 && selected.value.size <= 100);

watch(() => route.query.env, (env) => {
  environment.value = env === 'prod' || env === 'staging' || env === 'dev' ? env : '';
  search.value = '';
  selected.value.clear();
}, { immediate: true });

async function load() {
  loading.value = true;
  error.value = '';
  const [hostList, appList] = await Promise.allSettled([api.listHosts(), api.listApps()]);
  const missing: string[] = [];
  if (hostList.status === 'fulfilled') {
    hosts.value = hostList.value.map((host) => ({
      id: host.id, key: `host:${host.id}`, name: host.name, env: host.env, detail: `${host.ip}:${host.port}`,
      skipReason: host.host_key_fingerprint ? '' : '指纹未验证',
    }));
  } else {
    hosts.value = [];
    missing.push('主机');
  }
  if (appList.status === 'fulfilled') {
    const verified = hostList.status === 'fulfilled'
      ? new Set(hostList.value.filter(host => host.host_key_fingerprint).map(host => host.id)) : null;
    apps.value = appList.value.map((app) => ({
      id: app.id, key: `app:${app.id}`, name: app.name, env: app.env, detail: app.slug,
      skipReason: !app.healthcheck_url ? '未配置健康检查'
        : app.healthcheck_url.startsWith('docker://') && verified && !verified.has(app.host_id ?? '') ? '所属主机未验证' : '',
    }));
  } else {
    apps.value = [];
    missing.push('应用');
  }
  if (missing.length) error.value = `${missing.join('、')}列表加载失败，请重新加载。`;
  if (selected.value.size) selected.value = new Set(chosen.value.map((target) => target.key));
  loading.value = false;
}

function selectFiltered(include: boolean) {
  for (const group of groups.value) {
    for (const target of group.targets) {
      if (include) selected.value.add(target.key);
      else selected.value.delete(target.key);
    }
  }
}

function start() {
  if (!ready.value) return;
  emit('start', {
    host_ids: selectedHosts.value.map(({ id }) => id), app_ids: selectedApps.value.map(({ id }) => id),
    thresholds: { ...thresholds },
  });
}

onMounted(load);
</script>

<template>
  <section class="panel" aria-label="新建巡检">
    <div class="panel-head">
      <h2>选择巡检目标</h2>
      <span class="muted text-sm">每批最多 100 个</span>
    </div>
    <div v-if="loading" class="empty-state" role="status">正在加载主机和应用…</div>
    <div v-else class="space-y-3 p-4 sm:p-5">
      <div v-if="error" role="alert" class="flex flex-wrap items-center gap-2 text-sm text-[var(--danger)]">
        {{ error }}<el-button :disabled="busy" @click="load">重新加载</el-button>
      </div>
      <div class="grid grid-cols-[minmax(0,1fr)_108px] gap-2">
        <el-input v-model="search" clearable aria-label="搜索巡检目标" placeholder="名称、IP 或应用标识" :disabled="busy">
          <template #prefix><AppIcon name="search" /></template>
        </el-input>
        <el-select v-model="environment" aria-label="筛选环境" placeholder="全部环境" :disabled="busy">
          <el-option label="全部环境" value="" />
          <el-option label="生产" value="prod" />
          <el-option label="预发" value="staging" />
          <el-option label="开发" value="dev" />
        </el-select>
      </div>
      <div class="flex flex-wrap items-center gap-x-4 gap-y-1">
        <el-button type="primary" link :disabled="busy || !groups.some(g => g.targets.length)" @click="selectFiltered(true)">全选筛选结果</el-button>
        <el-button type="primary" link :disabled="busy || selected.size === hidden" @click="selectFiltered(false)">取消筛选结果</el-button>
        <el-button v-if="search || environment" link :disabled="busy" @click="search = ''; environment = ''">清空筛选</el-button>
      </div>
      <div class="targets">
        <section v-for="group in groups" :key="group.icon" class="min-w-0">
          <h3 class="flex items-center gap-2 pb-2 text-sm font-semibold">
            <AppIcon :name="group.icon" />{{ group.title }}<span class="muted">{{ group.targets.length }}</span>
          </h3>
          <div v-if="group.targets.length" class="target-list">
            <label v-for="target in group.targets" :key="target.key" class="target" :class="{ chosen: selected.has(target.key) }">
              <input v-model="selected" type="checkbox" :value="target.key" :disabled="busy" />
              <span class="min-w-0 grow">
                <span class="flex flex-wrap items-baseline justify-between gap-x-2">
                  <strong>{{ target.name }}</strong><span class="muted text-xs">{{ target.env.toUpperCase() }}</span>
                </span>
                <span class="flex flex-wrap gap-x-2 text-[13px]">
                  <span class="muted mono">{{ target.detail }}</span>
                  <span v-if="target.skipReason" class="text-[var(--warning)]">{{ target.skipReason }}</span>
                </span>
              </span>
            </label>
          </div>
          <p v-else class="muted py-3 text-sm">
            暂无匹配的{{ group.title }}
            <router-link :to="group.icon === 'hosts' ? '/assets' : '/apps'" class="text-[var(--accent)]">管理{{ group.title }}</router-link>
          </p>
        </section>
      </div>
      <p class="muted text-[13px]">主机指纹未验证或应用未配置健康检查时，只记录为已跳过，不会连接。</p>
      <details class="thresholds">
        <summary class="text-sm font-semibold">告警阈值 <span class="muted font-normal">磁盘 {{ thresholds.disk_pct }}% · 内存 {{ thresholds.memory_pct }}% · 每核负载 {{ thresholds.load_per_core }}</span></summary>
        <p class="muted mt-1 text-[13px]">仅用于本次报告，任一指标达到阈值时标为警告。磁盘按根分区计算，内存按总量减去可用量计算。</p>
        <div class="threshold-grid">
          <label>磁盘使用率 (%)<input v-model.number="thresholds.disk_pct" aria-label="磁盘使用率阈值" type="number" min="1" max="100" step="any" :disabled="busy" /></label>
          <label>内存使用率 (%)<input v-model.number="thresholds.memory_pct" aria-label="内存使用率阈值" type="number" min="1" max="100" step="any" :disabled="busy" /></label>
          <label>1 分钟每核负载<input v-model.number="thresholds.load_per_core" aria-label="每核负载阈值" type="number" min="0.1" max="100" step="any" :disabled="busy" /></label>
        </div>
      </details>
      <p v-if="!validThresholds" role="alert" class="text-sm text-[var(--danger)]">使用率需为 1 到 100，每核负载需为 0.1 到 100。</p>
      <div class="flex flex-wrap items-center justify-between gap-3">
        <div class="min-w-0 text-sm">
          <p role="status" aria-atomic="true">
            <strong>已选 {{ selectedHosts.length }} 台主机、{{ selectedApps.length }} 个应用</strong>
            <span v-if="hidden" class="text-[var(--warning)]"> · 筛选外 {{ hidden }}</span>
            <span v-if="skipped" class="text-[var(--warning)]"> · 预计跳过 {{ skipped }}</span>
          </p>
          <p v-if="selected.size > 100" role="alert" class="text-[var(--danger)]">已超出上限，请减少 {{ selected.size - 100 }} 个目标。</p>
          <details v-if="selected.size" class="mt-1">
            <summary class="text-[var(--accent)]">查看已选目标</summary>
            <ul class="chosen-list">
              <li v-for="target in chosen" :key="target.key" class="flex items-center justify-between gap-3">
                <span>{{ target.name }} · {{ target.env.toUpperCase() }} · {{ target.detail }}</span>
                <el-button link type="primary" :aria-label="`移除 ${target.name}`" :disabled="busy" @click="selected.delete(target.key)">移除</el-button>
              </li>
            </ul>
          </details>
        </div>
        <div class="flex flex-wrap gap-2">
          <el-button v-if="selected.size" text :disabled="busy" @click="selected.clear()">清空选择</el-button>
          <el-button type="primary" :loading="busy" :disabled="!ready" @click="start">
            <AppIcon name="check" />开始巡检{{ selected.size ? `（${selected.size}）` : '' }}
          </el-button>
        </div>
      </div>
    </div>
  </section>
</template>

<style scoped>
.targets, .threshold-grid { display:grid; grid-template-columns:repeat(auto-fit,minmax(min(100%,15rem),1fr)); gap:16px }
.target-list, .chosen-list { max-height:min(36vh,22rem); overflow:auto; overscroll-behavior:contain; padding:2px }
.target, .chosen-list li { overflow-wrap:anywhere; padding:10px; font-size:.875rem }
.target { display:flex; align-items:center; gap:12px; cursor:pointer; border-radius:var(--control-radius) }
.target:hover { background:var(--soft) }
.target.chosen { background:var(--selection) }
.target + .target { margin-top:3px }
.target input { flex:none; width:18px; height:18px; accent-color:var(--primary-fill); cursor:pointer }
.target:focus-within { outline:2px solid var(--accent); outline-offset:-2px }
.thresholds { border-block:1px solid var(--line); padding-block:10px }
.threshold-grid { grid-template-columns:repeat(auto-fit,minmax(min(100%,9rem),1fr)); padding-block:10px 4px; font-size:.8125rem }
.threshold-grid input { display:block; width:100%; margin-top:6px; min-height:var(--el-component-size); padding:6px 12px; background:var(--soft); border:1px solid var(--line); border-radius:var(--control-radius); font-size:1rem }
.threshold-grid input:invalid { border-color:var(--danger) }
@media (max-width:639px) { .target-list { max-height:12rem } .thresholds { padding-block:2px } }
</style>
