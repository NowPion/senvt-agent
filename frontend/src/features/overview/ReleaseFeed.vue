<script setup lang="ts">
import { computed } from 'vue';
import type { AppSummary, Overview } from './types';
import { localTime } from '../../shared/time';
import AppIcon from '../../shared/AppIcon.vue';

const props = defineProps<{ apps: AppSummary[]; releases: Overview['releases'] }>();
const changes = computed(() => {
  const names = new Map(props.apps.map(app => [app.id, app.name]));
  return props.releases.filter(item => names.has(item.app_id)).map(item => ({ ...item, name: names.get(item.app_id) }));
});
</script>

<template>
  <section class="panel">
    <div class="panel-head"><h2>近期发布</h2><RouterLink to="/apps">发布管理</RouterLink></div>
    <div v-if="!changes.length" class="empty-state"><AppIcon name="history" />最近 20 次发布中没有匹配记录。</div>
    <ol v-else>
      <li v-for="item in changes" :key="`${item.app_id}:${item.version}`">
        <RouterLink :to="{ name: 'apps', query: { appId: item.app_id } }">
          <div class="version"><strong>{{ item.name }}</strong><span>v{{ item.version }}</span></div>
          <div class="state" :class="{ warning: item.status === 'failed' || item.health?.healthy === false }">
            <template v-if="item.rollback_from_version">回滚至 v{{ item.rollback_from_version }} · </template>
            {{ item.status === 'failed' ? '部署失败' : item.health?.healthy === false ? '发布后检查异常' : item.health?.healthy ? '发布后检查通过' : '已下发，未验证' }}
          </div>
          <p>{{ localTime(item.created_at) }} · {{ item.operator }}</p>
        </RouterLink>
      </li>
    </ol>
  </section>
</template>

<style scoped>
.empty-state { display:grid; justify-items:center; align-content:center; gap:12px; min-height:144px; padding:24px 16px }
.empty-state svg { font-size:2.125rem; stroke-width:1.6 }
ol { max-height:560px; overflow:auto; padding:6px 18px }
li + li { border-top:1px solid var(--line) }
li a { display:block; padding:14px 0; overflow-wrap:anywhere }
li a:hover strong { color:var(--accent); text-decoration:underline }
.version { display:flex; justify-content:space-between; gap:12px; align-items:baseline }
.version strong { font-size:15px; font-weight:600 }
.version span { color:var(--muted); background:var(--soft); padding:2px 8px; font-size:.8125rem; border-radius:7px }
.state { margin-top:5px; font-size:13px; color:var(--ink) }
.warning { color:var(--danger); font-weight:600 }
p { margin-top:3px; color:var(--muted); font-size:12px }
</style>
