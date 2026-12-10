<script setup lang="ts">
import { useRoute } from 'vue-router';

const route = useRoute();

const navItems = [
  { path: '/workbench', label: '智能排障工作台' },
  { path: '/apps', label: '应用部署中心' },
  { path: '/assets', label: '资产与凭证' },
  { path: '/approvals', label: '审批与审计' },
];
</script>

<template>
  <div class="min-h-screen flex bg-slate-950 text-slate-100">
    <aside class="w-60 shrink-0 border-r border-slate-800 bg-slate-900/70 flex flex-col">
      <div class="px-5 py-5 border-b border-slate-800">
        <div class="flex items-center gap-2.5">
          <div class="h-8 w-8 rounded-lg bg-emerald-500/20 border border-emerald-400/40 flex items-center justify-center text-emerald-300 font-bold">
            S
          </div>
          <div>
            <div class="font-semibold tracking-tight text-slate-100">senvt-agent</div>
            <div class="text-xs text-slate-400">Multi-Agent AIOps</div>
          </div>
        </div>
      </div>

      <nav class="p-3 flex-1 space-y-1">
        <RouterLink
          v-for="item in navItems"
          :key="item.path"
          :to="item.path"
          class="block px-3.5 py-2.5 rounded-lg text-sm font-medium transition-colors"
          :class="
            route.path === item.path
              ? 'bg-emerald-500/15 text-emerald-300 border border-emerald-500/30'
              : 'text-slate-300 hover:bg-slate-800/80 hover:text-white'
          "
        >
          {{ item.label }}
        </RouterLink>
      </nav>

      <div class="p-4 border-t border-slate-800 text-xs text-slate-500">
        部署即纳管 · 告警即排障 · 高危必审批
      </div>
    </aside>

    <main class="flex-1 min-w-0 overflow-y-auto p-6">
      <RouterView />
    </main>
  </div>
</template>
