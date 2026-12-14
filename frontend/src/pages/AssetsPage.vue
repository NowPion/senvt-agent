<script setup lang="ts">
import { inject, ref, watch } from 'vue';
import { routerKey } from 'vue-router';
import { categories, useAssets } from '../features/assets/useAssets';
import type { AssetKind } from '../features/assets/useAssets';
import AssetInventory from '../features/assets/AssetInventory.vue';
import HostForm from '../features/assets/HostForm.vue';
import ServiceAssetForm from '../features/assets/ServiceAssetForm.vue';

const { assets, load } = useAssets();
const router = inject(routerKey, null);
const active = ref<AssetKind>('hosts');
watch(() => router?.currentRoute.value.query.tab, (tab) => {
  active.value = categories.find(item => item.id === tab)?.id ?? 'hosts';
}, { immediate: true });
function selectCategory(kind: AssetKind) {
  active.value = kind;
  if (router) void router.replace({ query: { ...router.currentRoute.value.query, tab: kind } });
}
const webhookEndpoint = `${window.location.origin}/api/v1/webhooks/alertmanager`;
watch(active, (kind) => load(kind), { immediate: true });
</script>

<template>
  <div class="space-y-4">
    <header class="page-head">
      <div>
        <h1>资产与告警通知</h1>
        <p>接入主机、集群和监控服务，管理应用发布所需的凭证。</p>
      </div>
    </header>
    <div class="segmented categories" role="group" aria-label="资产类型">
      <button v-for="item in categories" :key="item.id" class="segmented-btn" type="button" :aria-pressed="active === item.id"
        :class="{ 'is-active': active === item.id }" @click="selectCategory(item.id)">{{ item.label }}</button>
    </div>
    <div class="asset-workspace">
      <AssetInventory :key="active" :kind="active" :collection="assets[active]" @refresh="load(active)" />
      <aside id="connect-asset" class="panel min-w-0">
        <HostForm v-if="active === 'hosts'" @saved="load('hosts')" />
        <ServiceAssetForm v-else :key="active" :kind="active" :hosts="assets.hosts.state" :clusters="assets.k8s.state"
          @retry="load" @saved="load" />
      </aside>
    </div>
    <section class="panel flex flex-wrap gap-x-5 gap-y-2 items-center py-4 px-5 text-sm">
      <h2 class="font-semibold">Alertmanager 告警接入</h2>
      <code class="mono text-[var(--accent)] break-all select-all">{{ webhookEndpoint }}</code>
      <span class="muted text-xs break-all">鉴权 Authorization: Bearer &lt;WEBHOOK_TOKEN&gt;</span>
    </section>
  </div>
</template>

<style scoped>
.asset-workspace { display: grid; grid-template-columns: minmax(0, 1fr); align-items: start; gap: 16px; }
#connect-asset { scroll-margin-top: 90px; }
@media (max-width:767px) {
  .categories { display:grid; grid-template-columns:repeat(2,minmax(0,1fr)) }
  .categories button { padding-inline:4px; font-size:.8125rem }
  .categories button:last-child { grid-column:1/-1 }
}
@media (min-width: 1024px) {
  .asset-workspace { grid-template-columns: minmax(0, 1fr) minmax(350px, 34%); }
}
</style>
