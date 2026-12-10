<script setup lang="ts">
import { useRoute } from 'vue-router';

const route = useRoute();

const navItems = [
  { path: '/workbench', label: '智能排障工作台', icon: 'M12 3v3m0 12v3m9-9h-3M6 12H3m15.36-6.36l-2.12 2.12M8.76 15.24l-2.12 2.12m12.72 0l-2.12-2.12M8.76 8.76L6.64 6.64' },
  { path: '/apps', label: '应用部署中心', icon: 'M20 7l-8-4-8 4m16 0l-8 4m8-4v10l-8 4m0-10L4 7m8 4v10M4 7v10l8 4' },
  { path: '/assets', label: '资产与凭证', icon: 'M5 12h14M5 12a2 2 0 01-2-2V6a2 2 0 012-2h14a2 2 0 012 2v4a2 2 0 01-2 2M5 12a2 2 0 00-2 2v4a2 2 0 002 2h14a2 2 0 002-2v-4a2 2 0 00-2-2' },
  { path: '/approvals', label: '审批与审计', icon: 'M9 12l2 2 4-4m5.618-4.016A11.955 11.955 0 0112 2.944a11.955 11.955 0 01-8.618 3.04A12.02 12.02 0 003 9c0 5.591 3.824 10.29 9 11.622 5.176-1.332 9-6.03 9-11.622 0-1.042-.133-2.052-.382-3.016z' },
];
</script>

<template>
  <div class="min-h-screen flex bg-[#f2f2f7] text-[#1c1c1e]">
    <aside class="w-64 shrink-0 ios-glass-sidebar flex flex-col sticky top-0 h-screen">
      <div class="px-5 pt-6 pb-5">
        <div class="flex items-center gap-3">
          <div
            class="h-10 w-10 rounded-[11px] flex items-center justify-center text-white font-semibold text-lg shadow-sm"
            style="background: linear-gradient(145deg, #0a84ff 0%, #005ecb 100%)"
          >
            S
          </div>
          <div>
            <div class="text-[16px] font-semibold tracking-tight text-[#1c1c1e] leading-tight">senvt-agent</div>
            <div class="text-[12px] text-[#6e6e73] mt-0.5">智能运维控制中心</div>
          </div>
        </div>
      </div>

      <nav class="px-3 flex-1 space-y-1">
        <RouterLink
          v-for="item in navItems"
          :key="item.path"
          :to="item.path"
          class="flex items-center gap-3 px-3.5 py-2.5 rounded-[12px] text-[14px] font-medium transition-colors"
          :class="
            route.path === item.path
              ? 'bg-[#007aff] text-white shadow-sm'
              : 'text-[#3a3a3c] hover:bg-black/[0.045]'
          "
        >
          <svg
            class="w-[18px] h-[18px] shrink-0"
            :class="route.path === item.path ? 'text-white' : 'text-[#007aff]'"
            fill="none"
            viewBox="0 0 24 24"
            stroke="currentColor"
            stroke-width="1.8"
          >
            <path stroke-linecap="round" stroke-linejoin="round" :d="item.icon" />
          </svg>
          <span>{{ item.label }}</span>
        </RouterLink>
      </nav>

      <div class="p-4">
        <div class="rounded-[14px] bg-white/80 border border-black/[0.06] px-3.5 py-2.5 space-y-1">
          <div class="flex items-center gap-2 text-[12px] font-medium text-[#1c1c1e]">
            <span class="h-2 w-2 rounded-full bg-[#34c759]" />
            <span>控制面在线</span>
          </div>
          <div class="text-[11px] text-[#6e6e73]">部署即纳管，高危操作人工审批</div>
        </div>
      </div>
    </aside>

    <main class="flex-1 min-w-0 overflow-y-auto px-7 py-6">
      <div class="max-w-[1380px] mx-auto">
        <RouterView />
      </div>
    </main>
  </div>
</template>
