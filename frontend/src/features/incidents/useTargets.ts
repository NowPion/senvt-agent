import { computed, ref, shallowRef } from 'vue';
import { api } from '../../app/api';
import type { HostRead, K8sClusterRead } from '../assets/types';
import type { ApplicationRead } from '../applications/types';

export function useTargets(includeClusters: boolean) {
  const apps = shallowRef<ApplicationRead[]>([]);
  const hosts = shallowRef<HostRead[]>([]);
  const clusters = shallowRef<K8sClusterRead[]>([]);
  const errors = ref<string[]>([]);
  const loading = ref(false);

  async function load() {
    if (loading.value) return;
    loading.value = true;
    errors.value = [];
    const report = (label: string, err: unknown) => {
      errors.value.push(`${label}加载失败：${err instanceof Error ? err.message : String(err)}`);
    };
    await Promise.all([
      api.listApps().then((data) => { apps.value = data; }, (err) => report('应用', err)),
      api.listHosts().then((data) => { hosts.value = data; }, (err) => report('主机', err)),
      includeClusters && api.listK8sClusters().then((data) => { clusters.value = data; }, (err) => report('集群', err)),
    ]);
    loading.value = false;
  }

  void load();
  return { apps, hosts, clusters, errors, loading, load };
}

export function useAppTarget(apps: Readonly<{ value: ApplicationRead[] }>) {
  const appId = ref<string | null>(null);
  const hostId = ref<string | null>(null);
  const clusterId = ref<string | null>(null);
  const app = computed(() => apps.value.find((item) => item.id === appId.value));
  const host = computed(() => appId.value ? app.value?.host_id ?? null : hostId.value);
  const cluster = computed(() => appId.value ? app.value?.cluster_id ?? null : clusterId.value);
  function chooseApp(id?: string | null) {
    appId.value = id || null;
    hostId.value = clusterId.value = null;
  }
  return { appId, app, hostId, clusterId, host, cluster, chooseApp };
}
