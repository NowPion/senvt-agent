<script lang="ts">
const paths = {
  overview: 'M5 3h4a1 1 0 0 1 1 1v6a1 1 0 0 1-1 1H4a1 1 0 0 1-1-1V5a2 2 0 0 1 2-2ZM15 3h4a2 2 0 0 1 2 2v2a1 1 0 0 1-1 1h-5a1 1 0 0 1-1-1V4a1 1 0 0 1 1-1ZM4 15h5a1 1 0 0 1 1 1v4a1 1 0 0 1-1 1H5a2 2 0 0 1-2-2v-3a1 1 0 0 1 1-1ZM15 12h5a1 1 0 0 1 1 1v6a2 2 0 0 1-2 2h-4a1 1 0 0 1-1-1v-7a1 1 0 0 1 1-1Z',
  apps: 'm12 2 10 5-10 5L2 7zM2 12l10 5 10-5M2 17l10 5 10-5',
  projects: 'M3 7V5a1 1 0 0 1 1-1h5l3 3h8a1 1 0 0 1 1 1v10a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2ZM3 10h18',
  incidents: 'M2 12h5l3-9 4 18 3-9h5',
  alerts: 'M18 10a6 6 0 0 0-12 0c0 5-3 5-3 7h18c0-2-3-2-3-7M10 20a2.4 2.4 0 0 0 4 0M12 4V2',
  system: 'M3 12a9 9 0 1 1 18 0 9 9 0 1 1-18 0ZM7 12h3l2-5 2 10 2-5h1',
  inspections: 'M9 5H7a3 3 0 0 0-3 3v11a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8a3 3 0 0 0-3-3h-2M10 3h4a1 1 0 0 1 1 1v3H9V4a1 1 0 0 1 1-1Zm-2 11 3 3 5-6',
  hosts: 'M5 3h14q2 0 2 2v3q0 2-2 2H5q-2 0-2-2V5q0-2 2-2ZM5 14h14q2 0 2 2v3q0 2-2 2H5q-2 0-2-2v-3q0-2 2-2ZM7 6.5h.1M7 17.5h.1',
  assets: 'M10 3h4q1 0 1 1v4H9V4q0-1 1-1ZM3 16h6v5H3zM15 16h6v5h-6zM12 8v4M6 16v-4h12v4',
  approvals: 'M12 2l8 3v6c0 5-4 9-8 11-4-2-8-6-8-11V5zM8.5 11.5l2.6 2.7 4.8-5',
  copilot: 'M10 3c.8 5.9 2.4 8.2 8 9-5.6.8-7.2 3.1-8 9-.8-5.9-2.4-8.2-8-9 5.6-.8 7.2-3.1 8-9ZM19 2v6m-3-3h6M19 16v5m-2.5-2.5h5',
  more: 'M5 12a1 1 0 1 1-2 0 1 1 0 1 1 2 0M13 12a1 1 0 1 1-2 0 1 1 0 1 1 2 0M21 12a1 1 0 1 1-2 0 1 1 0 1 1 2 0',
  search: 'M18 10.5a7.5 7.5 0 1 1-15 0 7.5 7.5 0 0 1 15 0ZM16 16l5 5',
  refresh: 'M20 10a8.5 8.5 0 1 0-.6 6M20 4v6h-6',
  plus: 'M12 4v16M4 12h16',
  right: 'm9 5 7 7-7 7',
  down: 'm6 9 6 6 6-6',
  tasks: 'M4 6h1M4 12h1M4 18h1M10 6h10M10 12h10M10 18h10',
  warning: 'M10.3 4.2a2 2 0 0 1 3.4 0l8.2 14a1.8 1.8 0 0 1-1.6 2.7H3.7a1.8 1.8 0 0 1-1.6-2.7zM12 9v5m0 3h.01',
  check: 'm5 12 4.5 4.5L19 7',
  history: 'M3 11a9 9 0 1 1 2 7M3 5v6h6M12 7v5l3 2',
  logs: 'M6 3h12q2 0 2 2v14q0 2-2 2H6q-2 0-2-2V5q0-2 2-2ZM8 8h8M8 12h8M8 16h4',
  terminal: 'm4 6 6 6-6 6m9 0h7',
  monitor: 'M5 4h14a2 2 0 0 1 2 2v10a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V6a2 2 0 0 1 2-2ZM6 12h3l2-5 3 8 2-4h2M12 18v3m-4 0h8',
  databases: 'M4 6a8 3 0 1 0 16 0 8 3 0 1 0-16 0v12a8 3 0 0 0 16 0V6M4 12a8 3 0 0 0 16 0',
  schedules: 'M8 3v4m8-4v4M3 10h18M5 5h14q2 0 2 2v12q0 2-2 2H5q-2 0-2-2V7q0-2 2-2ZM8 15l3 3 5-5',
  automation: 'm13 2-9 12h7l-1 8 10-13h-8z',
  chart: 'M5 19V9m7 10V4m7 15v-6',
  sun: 'M17 12a5 5 0 1 1-10 0 5 5 0 1 1 10 0ZM12 2v2m0 16v2M2 12h2m16 0h2M5 5l1.4 1.4m11.2 11.2L19 19M5 19l1.4-1.4M17.6 6.4 19 5',
  moon: 'M20.8 14.1A9 9 0 1 1 9.9 3.2a7.6 7.6 0 0 0 10.9 10.9Z',
  auto: 'M21 12a9 9 0 1 1-18 0 9 9 0 0 1 18 0ZM12 3v18',
};
</script>

<script setup lang="ts">
defineProps<{ name: keyof typeof paths }>();
</script>

<template>
  <svg width="1em" height="1em" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9"
    stroke-linecap="round" stroke-linejoin="round" aria-hidden="true" focusable="false">
    <path :d="paths[name]" />
    <path v-if="name === 'auto'" d="M12 3a9 9 0 0 1 0 18Z" fill="currentColor" stroke="none" />
  </svg>
</template>
