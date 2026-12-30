<script lang="ts">
import alerts from './assets/icons/alerts.png';
import approvals from './assets/icons/approvals.png';
import apps from './assets/icons/apps.png';
import assets from './assets/icons/assets.png';
import auto from './assets/icons/auto.png';
import automation from './assets/icons/automation.png';
import chart from './assets/icons/chart.png';
import check from './assets/icons/check.png';
import copilot from './assets/icons/copilot.png';
import databases from './assets/icons/databases.png';
import down from './assets/icons/down.png';
import history from './assets/icons/history.png';
import hosts from './assets/icons/hosts.png';
import incidents from './assets/icons/incidents.png';
import inspections from './assets/icons/inspections.png';
import logs from './assets/icons/logs.png';
import monitor from './assets/icons/monitor.png';
import moon from './assets/icons/moon.png';
import more from './assets/icons/more.png';
import overview from './assets/icons/overview.png';
import plus from './assets/icons/plus.png';
import projects from './assets/icons/projects.png';
import refresh from './assets/icons/refresh.png';
import right from './assets/icons/right.png';
import schedules from './assets/icons/schedules.png';
import search from './assets/icons/search.png';
import sun from './assets/icons/sun.png';
import system from './assets/icons/system.png';
import tasks from './assets/icons/tasks.png';
import terminal from './assets/icons/terminal.png';
import warning from './assets/icons/warning.png';

const icons = {
  overview,
  apps,
  projects,
  incidents,
  alerts,
  system,
  inspections,
  hosts,
  k8s: projects,
  assets,
  approvals,
  copilot,
  more,
  search,
  refresh,
  plus,
  right,
  down,
  tasks,
  warning,
  check,
  history,
  logs,
  terminal,
  monitor,
  databases,
  schedules,
  automation,
  models: automation,
  chart,
  sun,
  moon,
  auto,
} as const;

export type IconName = keyof typeof icons;
</script>

<script setup lang="ts">
import { computed } from 'vue';

const props = defineProps<{ name: IconName }>();
const maskStyle = computed(() => {
  const url = `url("${icons[props.name]}")`;
  return {
    WebkitMaskImage: url,
    maskImage: url,
  };
});
</script>

<template>
  <span class="app-icon" aria-hidden="true" :data-icon="name" :style="maskStyle" />
</template>

<style scoped>
.app-icon {
  display: inline-block;
  width: 1em;
  height: 1em;
  flex: none;
  background-color: currentColor;
  -webkit-mask-repeat: no-repeat;
  mask-repeat: no-repeat;
  -webkit-mask-position: center;
  mask-position: center;
  -webkit-mask-size: contain;
  mask-size: contain;
  vertical-align: middle;
}
</style>
