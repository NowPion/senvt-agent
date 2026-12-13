<script setup lang="ts">
import type { AppProbeResult } from '../applications/types';

defineProps<{
  check?: (Pick<AppProbeResult, 'healthy' | 'detail'> & { checked_at?: string }) | null;
  label: string;
}>();
</script>

<template>
  <div class="muted flex flex-wrap items-baseline gap-x-2 gap-y-1 text-[13px] [overflow-wrap:anywhere]">
    <span>{{ label }}</span>
    <strong v-if="check?.healthy === true" class="text-[var(--success)]">健康</strong>
    <strong v-else-if="check?.healthy === false" class="text-[var(--danger)]">异常</strong>
    <strong v-else>未知</strong>
    <span v-if="check?.detail">{{ check.detail }}</span>
    <time v-if="check?.checked_at" :datetime="check.checked_at" class="text-xs">
      {{ new Date(check.checked_at).toLocaleString('zh-CN') }}
    </time>
  </div>
</template>
