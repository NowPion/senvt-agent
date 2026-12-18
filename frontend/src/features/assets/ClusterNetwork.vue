<script setup lang="ts">
import { onBeforeUnmount, ref, shallowRef } from 'vue';
import { api } from '../../app/api';
import { ApiError } from '../../shared/api/http';
import ClusterSection from './ClusterSection.vue';
import type { NetworkState } from './types';

const props = defineProps<{ clusterId: string; namespace: string }>();
const snapshot = shallowRef<NetworkState>();
const pending = shallowRef<AbortController>();
const error = ref('');
onBeforeUnmount(() => pending.value?.abort());
async function load() {
  if (pending.value) return;
  const request = new AbortController();
  pending.value = request;
  snapshot.value = undefined;
  error.value = '';
  try {
    const response = await api.readClusterNetwork(props.clusterId, props.namespace, request.signal);
    if (!request.signal.aborted) snapshot.value = response;
  } catch (reason) {
    if (!request.signal.aborted) error.value = reason instanceof ApiError ? reason.message : '未取得服务入口';
  } finally {
    pending.value = undefined;
  }
}
</script>

<template>
  <section class="panel network-panel" aria-label="服务入口">
    <header class="panel-head network-head">
      <h2>服务入口</h2>
      <el-button :loading="!!pending" aria-label="读取 Service 和 Ingress" @click="load">{{ snapshot ? '重新读取' : '读取 Service 和 Ingress' }}</el-button>
    </header>
    <p v-if="error" class="network-error" role="alert">{{ error }}</p>
    <div v-if="snapshot" class="network-grid">
      <ClusterSection data-section="services" title="Service" :namespace="namespace" :status="snapshot.services.status"
        :empty="!snapshot.services.items.length" :summary="`${snapshot.services.items.length} 个服务`" scope="需要 list services 权限">
        <div v-for="item in snapshot.services.items" :key="item.name" class="endpoint">
          <strong>{{ item.name }}</strong><span class="muted">{{ item.type }}</span><span>{{ item.ports.join('、') || '无端口' }}</span>
        </div>
      </ClusterSection>
      <ClusterSection data-section="ingresses" title="Ingress" :namespace="namespace" :status="snapshot.ingresses.status"
        :empty="!snapshot.ingresses.items.length" :summary="`${snapshot.ingresses.items.length} 条入口`" scope="需要 list ingresses 权限">
        <div v-for="item in snapshot.ingresses.items" :key="item.name" class="endpoint">
          <strong>{{ item.name }}</strong><span class="muted">服务后端</span><span>{{ item.backends.join('、') || '未指定 Service' }}</span>
        </div>
      </ClusterSection>
    </div>
    <p v-else-if="!error" class="network-hint muted">按需读取当前命名空间的 Service 端口与 Ingress 路由后端。</p>
  </section>
</template>

<style scoped>
.network-panel { overflow: hidden; }
.network-head, .endpoint { display: flex; align-items: center; flex-wrap: wrap; gap: 6px 12px; }
.network-head { justify-content: space-between; }
.network-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(min(100%, 360px), 1fr)); gap: 16px; padding: 16px 18px 18px; }
.network-hint { padding: 14px 18px; font-size: .85rem; }
.network-error { padding: 12px 18px; color: var(--warning); font-size: .85rem; }
.endpoint { padding: 12px 18px; font-size: .875rem; overflow-wrap: anywhere; }
.endpoint + .endpoint { border-top: 1px solid var(--line); }
</style>
