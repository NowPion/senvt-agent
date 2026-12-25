<script setup lang="ts">
import { computed, onMounted, ref, shallowRef, watch } from 'vue';
import { api } from '../../app/api';
import type { HostGate, InspectionRequest } from '../inspections/types';
import type { DatabaseProfile } from '../databases/api';
import type { BackupMode, Schedule, ScheduleInput, ScheduleRule } from './api';
import { backupChecks, hostGateLabels, weekdays } from './rules';

const props = defineProps<{
  initial?: Schedule;
  copyOf?: Schedule;
  draft?: InspectionRequest;
  busy: boolean;
  error: string;
}>();
const emit = defineEmits<{ save: [body: ScheduleInput]; cancel: [] }>();
const original = props.initial ?? props.copyOf;
const source = original?.inspection ?? props.draft;
const rule = original?.rule;
const title = ref<HTMLHeadingElement>();
const name = ref(props.copyOf ? `${props.copyOf.name.slice(0, 76)}（副本）` : original?.name ?? (props.draft ? '定期巡检' : ''));
const kind = ref<ScheduleInput['kind']>(original?.kind ?? 'inspection');
const enabled = ref(props.copyOf ? false : original?.enabled ?? true);
const frequency = ref<ScheduleRule['frequency']>(rule?.frequency ?? 'daily');
const frequencies = [
  { value: 'daily', label: '每天' }, { value: 'weekly', label: '每周' }, { value: 'interval', label: '固定间隔' },
] as const;
const at = ref(rule && rule.frequency !== 'interval' ? rule.at : '09:00');
const weekday = ref(rule?.frequency === 'weekly' ? rule.weekday : 0);
const minutes = ref(rule?.frequency === 'interval' ? rule.minutes : 30);
const timezone = ref(rule?.timezone ?? Intl.DateTimeFormat().resolvedOptions().timeZone ?? 'Asia/Shanghai');
const zones = [...new Set([timezone.value, 'Asia/Shanghai', 'UTC', ...(Intl.supportedValuesOf?.('timeZone') ?? [])])];
const retention = ref(original?.retention ?? 7);
const backupMode = ref<BackupMode>(original?.backup?.mode ?? 'archive');
const backupDatabaseId = ref(original?.backup?.database_id ?? '');
const replicaDirectory = ref(original?.backup?.replica_directory ?? '');
const databases = shallowRef<DatabaseProfile[]>([]);
const databaseLoadError = ref('');
const thresholds = ref(source ? { ...source.thresholds } : { disk_pct: 85, memory_pct: 90, load_per_core: 1.5 });
const hostIds = ref([...(source?.host_ids ?? [])]);
const appIds = ref([...(source?.app_ids ?? [])]);
const targetCount = computed(() => hostIds.value.length + appIds.value.length);
const order = ref(source?.order ?? 'parallel');
const hostGate = ref<HostGate>(source?.host_gate ?? 'all_ok');
const incompleteStages = computed(() => order.value === 'hosts_first' && (!hostIds.value.length || !appIds.value.length));
const missingDatabase = computed(() => !!backupDatabaseId.value && !databases.value.some(item => item.id === backupDatabaseId.value));
const targetsValid = computed(() => kind.value === 'backup' ? !missingDatabase.value
  : targetCount.value > 0 && targetCount.value <= 100 && !incompleteStages.value);
const loading = ref(false);
const loadError = ref('');
const query = ref('');
interface Target { id: string; label: string; note: string }
const hosts = shallowRef<Target[]>([]);
const apps = shallowRef<Target[]>([]);
const groups = computed(() => {
  const filter = query.value.trim().toLowerCase();
  return [
    { label: '主机', inventory: hosts.value, selected: hostIds.value },
    { label: '应用', inventory: apps.value, selected: appIds.value },
  ].map(({ label, inventory, selected }) => {
    const available = new Set(inventory.map((target) => target.id));
    const removed = selected.filter((id) => !available.has(id)).map((id) => ({
      id, label: id, note: loading.value ? '正在核对' : '未在列表中，仍将保留原 ID',
    }));
    const visible = inventory.filter((item) => !filter || item.label.toLowerCase().includes(filter));
    return { label, items: [...removed, ...visible] };
  });
});

async function loadDatabases() {
  databaseLoadError.value = '';
  try {
    databases.value = (await api.listDatabases()).filter(profile => profile.engine === 'postgresql' && !profile.ssh);
  } catch {
    databaseLoadError.value = '数据库连接列表读取失败，请重试。';
  }
}

async function load() {
  loading.value = true;
  loadError.value = '';
  const [hostList, appList] = await Promise.allSettled([api.listHosts(), api.listApps()]);
  const missing: string[] = [];
  if (hostList.status === 'fulfilled') {
    hosts.value = hostList.value.map((host) => ({
      id: host.id, label: `${host.name} · ${host.env} · ${host.ip}:${host.port}`,
      note: host.host_key_fingerprint ? '' : '主机指纹未验证，将跳过',
    }));
  } else missing.push('主机');
  if (appList.status === 'fulfilled') {
    apps.value = appList.value.map((app) => ({
      id: app.id, label: `${app.name} · ${app.env} · ${app.slug}`,
      note: app.healthcheck_url ? '' : '未配置健康检查，将跳过',
    }));
  } else missing.push('应用');
  if (missing.length) loadError.value = `${missing.join('、')}列表加载失败，原有选择已保留。`;
  loading.value = false;
}

function save() {
  if (props.busy || !targetsValid.value || !name.value.trim()) return;
  const zone = timezone.value;
  const scheduleRule: ScheduleRule = frequency.value === 'interval'
    ? { frequency: 'interval', minutes: minutes.value, timezone: zone }
    : frequency.value === 'weekly'
      ? { frequency: 'weekly', at: at.value, weekday: weekday.value, timezone: zone }
      : { frequency: 'daily', at: at.value, timezone: zone };
  emit('save', {
    name: name.value.trim(), enabled: enabled.value, kind: kind.value, rule: scheduleRule,
    inspection: kind.value === 'inspection' ? {
      host_ids: hostIds.value, app_ids: appIds.value, thresholds: thresholds.value,
      ...(order.value === 'hosts_first' ? { order: order.value, host_gate: hostGate.value } : {}),
    } : null,
    retention: kind.value === 'backup' ? retention.value : null,
    backup: kind.value === 'backup' ? {
      mode: backupMode.value,
      database_id: backupDatabaseId.value || null,
      replica_directory: replicaDirectory.value.trim() || null,
    } : null,
  });
}

watch(kind, (value) => {
  if (value === 'inspection') void load();
  else void loadDatabases();
});

onMounted(() => {
  title.value?.focus();
  if (kind.value === 'inspection') void load();
  else void loadDatabases();
});
</script>

<template>
  <section class="panel editor" aria-label="任务设置">
    <div class="panel-head">
      <h2 ref="title" tabindex="-1">{{ initial ? '编辑任务' : '新建任务' }}</h2>
      <el-button text :disabled="busy" @click="emit('cancel')">取消</el-button>
    </div>
    <form class="space-y-4 p-4 sm:p-5" @submit.prevent="save">
      <fieldset :disabled="busy" class="space-y-4 min-w-0">
        <p v-if="copyOf" class="hint">已复制「{{ copyOf.name }}」的时间、目标、顺序和阈值。副本默认暂停，原任务不变。</p>
        <p v-else-if="draft" class="hint">已带入巡检目标和阈值，请核对后选择执行时间。保存前不会安排任务。</p>
        <div v-if="!original" class="segmented" role="group" aria-label="任务类型">
          <button type="button" class="segmented-btn" :class="{ 'is-active': kind === 'inspection' }"
                  :aria-pressed="kind === 'inspection'" @click="kind = 'inspection'">定期巡检</button>
          <button type="button" class="segmented-btn" :class="{ 'is-active': kind === 'backup' }"
                  :aria-pressed="kind === 'backup'" @click="kind = 'backup'">数据库备份</button>
        </div>
        <label class="field">任务名称
          <input v-model="name" required maxlength="80" aria-label="任务名称" :placeholder="kind === 'backup' ? '例如：控制台夜间备份' : '例如：生产环境晨检'" />
        </label>
        <div class="segmented" role="group" aria-label="执行频率">
          <button v-for="option in frequencies" :key="option.value" type="button" class="segmented-btn"
                  :class="{ 'is-active': frequency === option.value }" :aria-pressed="frequency === option.value"
                  @click="frequency = option.value">{{ option.label }}</button>
        </div>
        <div class="fields">
          <label v-if="frequency === 'weekly'" class="field">星期
            <select v-model.number="weekday" aria-label="星期">
              <option v-for="(label, index) in weekdays" :key="index" :value="index">{{ label }}</option>
            </select>
          </label>
          <label v-if="frequency === 'interval'" class="field">间隔分钟数（1–10080）
            <input v-model.number="minutes" type="number" min="1" max="10080" step="1" required />
          </label>
          <label v-else class="field">执行时间<input v-model="at" type="time" required /></label>
          <label class="field">时区
            <select v-model="timezone" required aria-label="时区">
              <option v-for="zone in zones" :key="zone" :value="zone">{{ zone }}</option>
            </select>
          </label>
        </div>
        <p class="muted">{{ frequency === 'interval' ? '从启用或更改规则时开始计时。' : '按所选时区执行。夏令时跳过不存在的时间，重复时间仅运行一次。' }}</p>
        <template v-if="kind === 'inspection'">
          <div class="section-line flex flex-wrap items-center justify-between gap-2">
            <h3 class="font-semibold">巡检目标</h3>
            <span role="status" :class="targetCount > 100 ? 'text-[var(--danger)]' : 'muted'">已选 {{ hostIds.length }} 台主机、{{ appIds.length }} 个应用，共选 1–100 个</span>
          </div>
          <p v-if="loadError" role="alert" class="text-[var(--warning)]">{{ loadError }} <el-button link type="primary" @click="load">重试</el-button></p>
          <input v-model="query" type="search" aria-label="搜索巡检目标" placeholder="按名称、IP、标识或环境筛选" />
          <div class="targets">
            <div v-for="group in groups" :key="group.label" class="min-w-0">
              <h4 class="font-semibold mb-1">{{ group.label }}</h4>
              <div class="options">
                <label v-for="target in group.items" :key="target.id" class="choice">
                  <input v-if="group.label === '主机'" v-model="hostIds" type="checkbox" :value="target.id" />
                  <input v-else v-model="appIds" type="checkbox" :value="target.id" />
                  <span>{{ target.label }}<small v-if="target.note" class="block text-[var(--warning)]">{{ target.note }}</small></span>
                </label>
                <p v-if="!group.items.length" class="muted py-2">{{ loading ? '正在加载…' : '没有匹配的目标' }}</p>
              </div>
            </div>
          </div>
          <div class="fields">
            <label class="field">巡检顺序
              <select v-model="order" aria-label="巡检顺序">
                <option value="parallel">并行巡检</option>
                <option value="hosts_first">先主机后应用</option>
              </select>
            </label>
            <label v-if="order === 'hosts_first'" class="field">主机门槛
              <select v-model="hostGate" aria-label="主机门槛" aria-describedby="gate-hint">
                <option v-for="(label, value) in hostGateLabels" :key="value" :value="value">{{ label }}</option>
              </select>
            </label>
          </div>
          <p v-if="order === 'hosts_first'" id="gate-hint" class="muted" role="status">
            <span v-if="incompleteStages" class="text-[var(--warning)]">请至少选择一台主机和一个应用。</span>
            先检查所有主机。任一主机{{ hostGate === 'all_ok' ? '警告、' : '' }}严重、未知或跳过，全部应用都会跳过。
          </p>
          <h3 class="font-semibold">告警阈值</h3>
          <div class="fields">
            <label class="field">磁盘使用率（%）<input v-model.number="thresholds.disk_pct" type="number" step="any" min="1" max="100" required /></label>
            <label class="field">内存使用率（%）<input v-model.number="thresholds.memory_pct" type="number" step="any" min="1" max="100" required /></label>
            <label class="field">1 分钟每核负载<input v-model.number="thresholds.load_per_core" type="number" step="any" min="0.1" max="100" required /></label>
          </div>
        </template>
        <template v-else>
          <label class="field section-line">备份目标
            <select v-model="backupDatabaseId" aria-label="备份目标">
              <option value="">控制台数据库（兼容既有任务）</option>
              <option v-if="missingDatabase" disabled :value="backupDatabaseId">{{ initial?.backup?.database_name || '原数据库连接' }} · 需重新选择</option>
              <option v-for="profile in databases" :key="profile.id" :value="profile.id">
                {{ profile.name }} · {{ profile.database }} · {{ profile.host }}:{{ profile.port }}
              </option>
            </select>
          </label>
          <p v-if="databaseLoadError" role="alert" class="text-[var(--warning)]">{{ databaseLoadError }} <el-button link type="primary" @click="loadDatabases">重试</el-button></p>
          <label class="field">备份模式
            <select v-model="backupMode" aria-label="备份模式" aria-describedby="backup-mode-hint">
              <option v-for="(label, mode) in backupChecks" :key="mode" :value="mode">
                {{ label }}（{{ mode === 'sql' ? '.sql' : '.dump' }}）
              </option>
            </select>
          </label>
          <p id="backup-mode-hint" class="muted" role="status">
            <template v-if="backupMode === 'archive'">用 pg_restore 完整解码归档，不新建容器，也不执行还原。</template>
            <template v-else-if="backupMode === 'sql'">导出可用 psql 导入的 SQL 脚本，只检查导出结果和文件首尾，不新建容器，也不执行还原。</template>
            <template v-else>每次都会启动断网的临时 PostgreSQL 容器，完整还原归档并读取表数据，再移除容器。需要本机 Docker。</template>
          </p>
          <label class="field">异地副本目录（可选）
            <input v-model="replicaDirectory" type="text" aria-label="异地副本目录" maxlength="4096"
                   placeholder="后端可访问的已挂载本机目录" autocomplete="off" />
          </label>
          <label class="field">每种模式保留最近几份（1–90）
            <input v-model.number="retention" type="number" aria-label="保留份数" min="1" max="90" required />
          </label>
          <div class="hint space-y-1">
            <p>仅支持直连 PostgreSQL，SSH 内网和容器连接无法用于本机备份。不选时沿用控制台数据库。凭据只从受管连接读取，不写入任务。</p>
            <p>优先使用本机 PostgreSQL 客户端。缺少工具时，仅对本机回环地址复用发布端口匹配的运行中 PostgreSQL 容器。</p>
            <p>所选检查和已配置的副本校验都通过后，才清理同一模式的旧备份。切换模式不会删除其他模式的文件。</p>
            <p>文件保存在后端用户的 <span class="mono">~/.senvt-agent/backups/</span>。异地目录可在此设置，也可由后端环境变量 <span class="mono">SENVT_BACKUP_REPLICA_DIR</span> 提供默认值；复制后会校验 SHA-256。</p>
            <p>备份文件未额外加密，请妥善保管，并单独保存控制台的主加密密钥。</p>
          </div>
        </template>
        <label class="choice"><input v-model="enabled" type="checkbox" />保存后启用定时执行</label>
        <p v-if="kind === 'inspection'" class="muted">保存不会立即巡检。需要单次执行时，请在任务列表选择“立即运行”。</p>
      </fieldset>
      <p v-if="error" role="alert" class="text-[var(--danger)]">{{ error }}</p>
      <div class="flex flex-wrap justify-end gap-2">
        <el-button :disabled="busy" @click="emit('cancel')">取消</el-button>
        <el-button native-type="submit" type="primary" :loading="busy" :disabled="!targetsValid || !name.trim()">保存任务</el-button>
      </div>
    </form>
  </section>
</template>

<style scoped>
.editor { font-size:.875rem; overflow-wrap:anywhere }
.fields, .targets { display:grid; grid-template-columns:repeat(auto-fit,minmax(min(100%,10rem),1fr)); gap:14px }
.targets { grid-template-columns:repeat(auto-fit,minmax(min(100%,15rem),1fr)) }
.section-line { border-top:1px solid var(--line); padding-top:16px }
.field { display:grid; gap:6px; min-width:0; font-weight:520 }
input:not([type=checkbox]), select { width:100%; min-width:0; padding:8px 12px; font-size:1rem; font-weight:400; min-height:var(--el-component-size); border-radius:var(--control-radius); background:var(--soft); color:var(--ink); border:1px solid var(--line) }
.options { max-height:14rem; overflow:auto; overscroll-behavior:contain }
.choice { min-height:44px; display:flex; align-items:center; gap:10px; padding:6px; border-radius:var(--control-radius); cursor:pointer }
.choice:has(input:checked), .hint { background:var(--selection) }
.choice:focus-within { outline:2px solid var(--accent); outline-offset:-2px }
.choice input { width:18px; height:18px; accent-color:var(--primary-fill); flex:none }
.choice small { font-size:.8125rem }
.hint { padding:12px 14px; border-radius:var(--control-radius) }
@media (max-width:767px), (pointer:coarse) {
  .field select, .field input { min-height:44px }
}
</style>
