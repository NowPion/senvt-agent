<script setup lang="ts">
import type { ResourceStatus } from './types';

defineProps<{ title: string; status: ResourceStatus; summary: string; empty: boolean; scope?: string; namespace?: string }>();
const messages: Record<Exclude<ResourceStatus, 'ok' | 'truncated'>, string> = {
  forbidden: '未授权', unconfirmed: '未能确认权限', unauthenticated: '认证失败，请核对凭据及有效期',
  timeout: '读取超时', failed: '读取失败，请检查 API 和响应范围', tls_failed: 'TLS 校验失败，请核对证书',
};
</script>

<template>
  <section class="panel resource">
    <header class="panel-head">
      <h2>{{ title }}</h2>
      <span v-if="status === 'ok' || status === 'truncated'" class="summary">{{ summary }}</span>
      <span v-else class="muted">—</span>
    </header>
    <p v-if="status === 'truncated'" class="notice">仅显示部分数据，统计限于已读取的条目。</p>
    <p v-if="status !== 'ok' && status !== 'truncated'" class="empty-state">
      {{ messages[status] }}<span v-if="scope && (status === 'forbidden' || status === 'unconfirmed')"> · {{ scope }}</span>
    </p>
    <p v-else-if="empty" class="empty-state">
      <template v-if="status === 'ok'">{{ namespace ? `${namespace} 命名空间` : '' }}暂无 {{ title }}</template>
      <template v-else>已读取的页面中没有条目</template>
    </p>
    <div v-else class="content"><slot /></div>
  </section>
</template>

<style scoped>
.resource { display: flex; flex-direction: column; min-width: 0; }
.summary { font-size: .875rem; font-weight: 580; }
.notice { padding: 8px 18px; font-size: .8125rem; color: var(--warning); background: var(--warning-soft); }
.content { flex: 1 1 auto; max-height: 440px; overflow: auto; scrollbar-width: thin; }
</style>
