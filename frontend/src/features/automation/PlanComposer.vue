<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from 'vue';
import { useRouter } from 'vue-router';
import { api } from '../../app/api';
import AppIcon from '../../shared/AppIcon.vue';
import type { EnvironmentType } from '../../shared/types';
import type { InspectionPlan } from './types';

const router = useRouter();
const env = ref<EnvironmentType | ''>('');
const instruction = ref('');
const plan = ref<InspectionPlan>();
const selected = ref<number[]>([]);
const busy = ref<'planning' | 'running' | ''>('');
const error = ref('');
const examples = ['检查所有应用的健康状态', '巡检全部主机，根盘达到 80% 时提示', '检查生产环境全部主机和应用'];
const fields = [
  { key: 'disk_pct', label: '磁盘阈值', unit: '%', min: 1 },
  { key: 'memory_pct', label: '内存阈值', unit: '%', min: 1 },
  { key: 'load_per_core', label: '每核负载', unit: '', min: 0.1 },
] as const;
const valid = computed(() => selected.value.length && plan.value && fields.every(({ key, min }) => {
  const value = plan.value!.thresholds[key];
  return value >= min && value <= 100;
}));
let request: AbortController | undefined;
let mounted = true;
onBeforeUnmount(() => { mounted = false; request?.abort(); });
watch([env, instruction], () => { plan.value = undefined; error.value = ''; });

async function propose() {
  if (!instruction.value.trim() || busy.value) return;
  plan.value = undefined;
  error.value = '';
  busy.value = 'planning';
  request = new AbortController();
  try {
    const result = await api.createInspectionPlan(instruction.value.trim(), env.value || null, request.signal);
    plan.value = result;
    selected.value = result.targets.map((_, index) => index);
  } catch (reason) {
    error.value = reason instanceof Error ? reason.message : '生成计划失败';
  } finally { busy.value = ''; }
}

async function confirm(schedule: boolean) {
  if (!valid.value || !plan.value || busy.value) return;
  const payload = { host_ids: [] as string[], app_ids: [] as string[], thresholds: { ...plan.value.thresholds } };
  for (const index of selected.value) {
    const target = plan.value.targets[index];
    (target.kind === 'host' ? payload.host_ids : payload.app_ids).push(target.id);
  }
  error.value = '';
  busy.value = 'running';
  try {
    if (schedule) {
      sessionStorage.setItem('senvt.scheduleDraft', JSON.stringify(payload));
      await router.push({ path: '/schedules', query: { draft: 'ai' } });
    } else {
      const report = await api.startInspection(payload);
      if (mounted) await router.push({ path: '/inspections', query: { runId: report.id } });
    }
  } catch (reason) {
    error.value = reason instanceof Error ? reason.message : '提交未确认，请核对巡检历史';
  } finally { busy.value = ''; }
}
</script>

<template>
  <section class="panel">
    <div class="panel-head">
      <h2>编排巡检</h2>
      <select v-model="env" class="scope" aria-label="限定计划环境" :disabled="!!busy">
        <option value="">全部环境</option><option value="prod">生产</option><option value="staging">预发</option><option value="dev">开发</option>
      </select>
    </div>
    <div class="space-y-4 p-4 sm:p-5">
      <el-input v-model="instruction" type="textarea" :rows="3" aria-label="巡检要求" maxlength="1200" :disabled="!!busy"
        placeholder="例如，检查生产环境的订单服务和全部主机，内存超过 85% 提醒我" />
      <div class="examples">
        <button v-for="item in examples" :key="item" :disabled="!!busy" @click="instruction = item">{{ item }}</button>
      </div>
      <div class="flex items-center justify-between gap-3 flex-wrap">
        <p class="muted text-sm flex-1 min-w-40">仅向模型提供要求和可巡检资源的名称、标识与环境。确认后才会运行。</p>
        <el-button type="primary" :loading="busy === 'planning'" :disabled="!!busy || !instruction.trim()" @click="propose">
          <AppIcon name="automation" />生成计划
        </el-button>
      </div>
      <p v-if="error" class="text-[var(--danger)] text-sm" role="alert">{{ error }}</p>
    </div>
  </section>
  <section v-if="plan" class="panel">
    <div class="panel-head"><h2>核对计划</h2><span class="muted text-sm">已选 {{ selected.length }} / {{ plan.targets.length }}</span></div>
    <div class="p-4 space-y-4 sm:p-5">
      <p class="[overflow-wrap:anywhere]">{{ plan.summary }}</p>
      <div class="max-h-72 overflow-auto">
        <label v-for="(target, index) in plan.targets" :key="target.kind + target.id" class="target">
          <input v-model="selected" type="checkbox" :value="index" :disabled="!!busy" />
          <span class="muted text-sm">{{ target.kind === 'app' ? '应用' : '主机' }}</span>
          <span class="min-w-0"><strong>{{ target.name }}</strong><span class="block muted mono text-xs">{{ target.identifier }} · #{{ target.id.slice(0, 8) }}</span></span>
          <span class="muted text-xs ml-auto">{{ target.env.toUpperCase() }}</span>
        </label>
      </div>
      <div v-if="plan.targets.some(t => t.kind === 'host')" class="limits">
        <label v-for="field in fields" :key="field.key">{{ field.label }} {{ field.unit }}
          <input v-model.number="plan.thresholds[field.key]" type="number" :aria-label="field.label" :min="field.min" max="100" step="any" :disabled="!!busy" />
        </label>
      </div>
      <p v-if="!valid" role="alert" class="text-[var(--warning)] text-sm">请至少选择一项。百分比须在 1 到 100 之间，负载须在 0.1 到 100 之间。</p>
      <div class="flex flex-wrap justify-end gap-2">
        <el-button :disabled="!valid || !!busy" @click="confirm(true)">设为定时任务</el-button>
        <el-button type="primary" :loading="busy === 'running'" :disabled="!valid || !!busy" @click="confirm(false)">确认巡检（{{ selected.length }}）</el-button>
      </div>
    </div>
  </section>
</template>

<style scoped>
.scope,.examples button,.limits input { border-radius:var(--control-radius); background:var(--soft); min-height:40px; padding:8px 12px; color:var(--ink) }
.scope { font-size:.875rem }
.examples { display:flex; flex-wrap:wrap; gap:8px }
.examples button { color:var(--accent); font-size:.8125rem; text-align:left }
.examples button:hover,.target:hover { background:var(--selection) }
.target { display:flex; align-items:center; gap:10px; min-height:44px; padding:6px 10px; cursor:pointer; border-radius:10px; overflow-wrap:anywhere }
.target input { flex:none; width:18px; height:18px; accent-color:var(--blue) }
.limits { display:grid; grid-template-columns:repeat(auto-fit,minmax(110px,1fr)); gap:10px; font-size:.875rem }
.limits input { width:100%; display:block; margin-top:6px }
@media(max-width:767px) { .scope,.examples button,.limits input { min-height:44px } }
</style>
