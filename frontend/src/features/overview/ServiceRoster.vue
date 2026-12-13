<script setup lang="ts">
import type { AppSummary } from './types';
import { localTime } from '../../shared/time';

const props = defineProps<{ apps: AppSummary[]; asOf: string }>();
function healthLabel(app: AppSummary) {
  if (!app.monitored) return '未配置';
  if (!app.health || app.health.healthy === null) return '未验证';
  if (Date.parse(props.asOf) - Date.parse(app.health.checked_at) > 300_000) return '数据已过期';
  return app.health.healthy ? '健康' : '异常';
}
</script>

<template>
  <section class="panel">
    <div class="panel-head"><h2>应用健康</h2><RouterLink to="/apps">管理应用</RouterLink></div>
    <slot v-if="!apps.length"><div class="empty-state">当前范围内没有应用。</div></slot>
    <ul v-else>
      <li v-for="app in apps" :key="app.id">
        <RouterLink :to="{ name: 'apps', query: { appId: app.id } }" class="name">
          <strong>{{ app.name }}</strong><small>{{ app.env.toUpperCase() }} · {{ app.target_type === 'k8s_manifest' ? 'Kubernetes' : 'Compose' }}</small>
        </RouterLink>
        <span class="version">{{ app.active_version ? `v${app.active_version}` : '未发布' }}</span>
        <div class="check" :title="app.health?.detail">
          <span :class="{ healthy: healthLabel(app) === '健康', issue: healthLabel(app) === '异常' }">{{ healthLabel(app) }}</span>
          <small v-if="app.health">{{ localTime(app.health.checked_at) }}</small>
        </div>
        <RouterLink :to="{ name: 'workbench', query: { mode: 'incidents', appId: app.id } }" :aria-label="`排查 ${app.name}`">排查</RouterLink>
      </li>
    </ul>
  </section>
</template>

<style scoped>
a { color:var(--accent); font-size:.875rem; font-weight:550 }
a:hover { text-decoration:underline }
ul { padding:0 18px; max-height:500px; overflow:auto }
li { display:grid; grid-template-columns:minmax(0,1fr) 15% minmax(105px, 24%) auto; gap:10px; align-items:center; padding:12px 0 }
li + li { border-top:1px solid var(--line) }
.name, .check { display:grid; gap:2px; overflow-wrap:anywhere }
.name strong { font-size:14px; color:var(--ink); font-weight:600 }
small, .version, .check { font-size:12px; color:var(--muted); font-weight:400 }
.check span { font-size:13px; font-weight:550 }
.healthy { color:var(--success) }
.issue { color:var(--danger) }
@media(max-width:767px) {
  li { grid-template-columns:minmax(0,1fr) auto; gap:6px }
  .check { display:flex; flex-wrap:wrap; align-items:baseline; gap:8px }
  .version { text-align:right }
  li > a { min-width:44px; min-height:44px; align-content:center }
  li > a:last-child { text-align:right }
}
</style>
