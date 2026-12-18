<script setup lang="ts">
import { computed, inject, ref } from 'vue';
import { routerKey, type LocationQuery } from 'vue-router';
import { useWorkbenchMode } from '../app/router/workbench';
import IncidentWorkspace from '../features/incidents/IncidentWorkspace.vue';
import CopilotWorkspace from '../features/copilot/CopilotWorkspace.vue';

const router = inject(routerKey, null);
const localQuery = ref<LocationQuery>({});
const query = computed(() => router?.currentRoute.value.query ?? localQuery.value);
function param(key: string) {
  const value = query.value[key];
  return typeof value === 'string' ? value : '';
}
const mode = useWorkbenchMode(query);
const invalidClusterLink = computed(() => {
  const params = query.value;
  if (!('clusterId' in params || 'namespace' in params)) return false;
  return !param('clusterId') || !param('namespace') || param('new') !== '1' ||
    ['sessionId', 'hostId', 'appId', 'databaseId', 'messageId'].some(key => key in params);
});

function navigate(next: LocationQuery, replace = false) {
  if (!router) localQuery.value = next;
  else if (replace) void router.replace({ query: next });
  else void router.push({ query: next });
}
</script>

<template>
  <div class="space-y-4">
    <header class="page-head">
      <div>
        <h1>{{ mode === 'incidents' ? '故障排查' : '运维助手' }}</h1>
        <p v-if="mode === 'incidents'">跟踪告警、研判根因，核对变更与恢复证据。</p>
        <p v-else>选择目标后提问。集群排查只读，主机变更需人工审批。<a class="text-[var(--accent)] hover:underline" href="/automation">编排巡检与复盘</a></p>
      </div>
      <div class="segmented" role="group" aria-label="工作台模式">
        <button class="segmented-btn" :class="{ 'is-active': mode === 'incidents' }" :aria-pressed="mode === 'incidents'"
          data-testid="tab-incidents-mode" @click="mode !== 'incidents' && navigate({ mode: 'incidents' })">故障事件</button>
        <button class="segmented-btn" :class="{ 'is-active': mode === 'copilot' }" :aria-pressed="mode === 'copilot'"
          data-testid="tab-copilot-mode" @click="mode !== 'copilot' && navigate({ mode: 'copilot' })">AI 运维对话</button>
      </div>
    </header>
    <IncidentWorkspace v-if="mode === 'incidents'" :incident-id="param('incidentId')" :app-id="param('appId')" :start="param('new') === '1'"
      :initial-host="param('hostId')" :prompt="param('prompt')"
      @select="(incidentId) => navigate({ mode: 'incidents', incidentId })" />
    <CopilotWorkspace v-else :invalid-cluster-link="invalidClusterLink" :session-id="param('sessionId')" :message-id="param('messageId')"
      :host-id="param('hostId')" :cluster-id="param('clusterId')" :namespace="param('namespace')" :prompt="param('prompt')" :fresh="param('new') === '1'"
      @select="(sessionId, replace) => navigate(sessionId ? { mode: 'copilot', sessionId } : { mode: 'copilot', new: '1' }, replace)" />
  </div>
</template>
