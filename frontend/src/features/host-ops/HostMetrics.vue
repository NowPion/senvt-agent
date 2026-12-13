<script setup lang="ts">
import { computed } from 'vue';
import type { HostLiveSnapshot } from './types';

const props = defineProps<{ snapshot: HostLiveSnapshot }>();
const metrics = computed(() => props.snapshot.metrics);
const hasLoad = computed(() => {
  const m = metrics.value;
  return Boolean(m.uptime_text || m.load_1m || m.load_5m || m.load_15m);
});
const running = computed(() => props.snapshot.containers.filter((item) => item.state === 'running').length);
const time = computed(() => new Date(props.snapshot.collected_at).toLocaleString('zh-CN', { hour12: false }));
const capacity = computed(() => {
  const m = metrics.value;
  return [
    { name: '内存', percent: m.mem_total_mb > 0 ? m.mem_used_pct : null,
      detail: `${m.mem_used_mb} / ${m.mem_total_mb} MB · 可用 ${m.mem_available_mb} MB` },
    { name: '根分区 /', percent: m.disk_size && m.disk_size !== '-' ? m.disk_used_pct : null,
      detail: `${m.disk_used} / ${m.disk_size} · 可用 ${m.disk_avail}` },
  ];
});
</script>

<template>
  <section class="panel">
    <div class="panel-head flex-wrap gap-2">
      <div class="flex flex-wrap items-center gap-x-3 gap-y-1 min-w-0">
        <h2 class="break-all">{{ metrics.hostname || snapshot.host_name }}</h2>
        <span class="mono">{{ snapshot.host_ip }}</span>
        <el-tag effect="plain" size="small">{{ snapshot.env.toUpperCase() }}</el-tag>
        <span class="muted text-xs">{{ metrics.os_kernel }}</span>
        <span v-if="metrics.uptime_text" class="muted text-xs">运行时间 {{ metrics.uptime_text }}</span>
      </div>
      <time :datetime="snapshot.collected_at" class="muted text-xs">采集于 {{ time }}</time>
    </div>
    <dl class="grid sm:grid-cols-2 xl:grid-cols-4 gap-px bg-[var(--line)] overflow-hidden rounded-b-[inherit]">
      <div class="metric">
        <dt>系统负载 <span v-if="hasLoad">· {{ metrics.cpu_cores }} 核</span></dt>
        <dd>{{ hasLoad ? metrics.load_1m.toFixed(2) : '—' }} <span v-if="hasLoad">1 分钟</span></dd>
        <p v-if="hasLoad">5 分钟 {{ metrics.load_5m }} · 15 分钟 {{ metrics.load_15m }}</p>
        <p v-else>未采集到负载信息</p>
      </div>
      <div v-for="item in capacity" :key="item.name" class="metric">
        <dt>{{ item.name }}</dt>
        <dd v-if="item.percent !== null" :class="{ critical: item.percent >= 85, elevated: item.percent >= 65 && item.percent < 85 }">
          {{ item.percent }}%
          <span class="track" aria-hidden="true"><i :style="{ width: `${item.percent}%` }" /></span>
        </dd>
        <dd v-else>—</dd>
        <p>{{ item.percent === null ? '未采集到容量信息' : item.detail }}</p>
      </div>
      <div class="metric">
        <dt>Docker 容器</dt>
        <dd>{{ running }} <span>/ {{ snapshot.containers.length }} 运行中</span></dd>
        <p>{{ snapshot.containers.length ? `非运行状态 ${snapshot.containers.length - running} 个` : '本次未采集到容器' }}</p>
      </div>
    </dl>
  </section>
</template>

<style scoped>
.metric { padding:18px 20px; background:var(--surface); font-variant-numeric:tabular-nums; min-width:0; overflow-wrap:anywhere }
dt, dd span, .metric p { font-size: 12px; color: var(--muted); font-weight: 400; }
dd { margin:6px 0; display:flex; gap:12px; align-items:baseline; font-size:1.75rem; font-weight:640; letter-spacing:-.02em }
.track { flex: 1; align-self: center; background: var(--line); border-radius: 4px; overflow: hidden; color: var(--accent); }
.track i { display:block; height:7px; border-radius:inherit; background:currentColor }
.critical, .critical .track { color: var(--danger); }
.elevated, .elevated .track { color:var(--warning) }
</style>
