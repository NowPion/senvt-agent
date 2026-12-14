<script setup lang="ts">
import { computed } from 'vue';
import type { AppSummary, Overview } from './types';
import { localTime } from '../../shared/time';
import { releaseLabel } from './status';
import AppIcon from '../../shared/AppIcon.vue';

const props = defineProps<{ apps: AppSummary[]; releases: Overview['releases']; filtered: boolean }>();
const changes = computed(() => {
  const names = new Map(props.apps.map(app => [app.id, app.name]));
  return props.releases.filter(item => names.has(item.app_id)).map(item => ({ ...item, name: names.get(item.app_id) }));
});
</script>

<template>
  <section class="panel">
    <div class="panel-head"><h2>近期发布</h2><RouterLink to="/apps">发布管理</RouterLink></div>
    <div v-if="!changes.length" class="release-hint">
      <template v-if="releases.length || filtered"><AppIcon name="search" />没有匹配的发布记录。</template>
      <template v-else><AppIcon name="history" />暂无发布记录，可在发布管理中发起发布。</template>
    </div>
    <ol v-else>
      <li v-for="item in changes" :key="`${item.app_id}:${item.version}`">
        <RouterLink :to="{ name: 'apps', query: { appId: item.app_id } }">
          <div class="version"><strong>{{ item.name }}</strong><span>v{{ item.version }}</span></div>
          <div class="state" :class="{ warning: item.status === 'failed' || item.health?.healthy === false }">
            {{ releaseLabel(item) }}
          </div>
          <p>{{ localTime(item.created_at) }} · {{ item.operator }}</p>
        </RouterLink>
      </li>
    </ol>
  </section>
</template>

<style scoped>
.release-hint { display:flex; align-items:center; gap:8px; padding:14px 20px; font-size:.875rem; color:var(--muted) }
.release-hint .app-icon { font-size:1.125rem }
@media (max-width:767px) { .release-hint { padding:12px 16px } }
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
