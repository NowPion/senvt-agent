import { shallowReactive } from 'vue';
import { api } from '../../app/api';

export const categories = [
  { id: 'hosts', label: 'SSH 主机' },
  { id: 'registries', label: '私有镜像仓库' },
  { id: 'k8s', label: 'Kubernetes 集群' },
  { id: 'prom', label: 'Prometheus 数据源' },
  { id: 'webhooks', label: '告警通知 Webhook' },
] as const;
export type AssetKind = (typeof categories)[number]['id'];

function collection<T>(list: () => Promise<T[]>, remove: (id: string) => Promise<void>) {
  const state = shallowReactive({ rows: [] as T[], loading: false, error: '', loaded: false });
  let version = 0;
  async function load() {
    const request = ++version;
    state.loading = true;
    state.error = '';
    try {
      const rows = await list();
      if (request === version) {
        state.rows = rows;
        state.loaded = true;
      }
    } catch (error) {
      if (request === version) {
        state.error = error instanceof Error ? error.message : '无法加载资产';
        state.rows = [];
        state.loaded = false;
      }
    } finally {
      if (request === version) state.loading = false;
    }
  }
  return { state, load, remove };
}

export function useAssets() {
  const assets = {
    hosts: collection(api.listHosts, api.deleteHost),
    registries: collection(api.listRegistries, api.deleteRegistry),
    k8s: collection(api.listK8sClusters, api.deleteK8sCluster),
    prom: collection(api.listDatasources, api.deleteDatasource),
    webhooks: collection(api.listAlertWebhooks, api.deleteAlertWebhook),
  };
  function load(kind: AssetKind) {
    void assets[kind].load();
    if (kind === 'prom') {
      for (const { state, load } of [assets.hosts, assets.k8s]) {
        if (!state.loading && !state.loaded) void load();
      }
    }
  }
  return { assets, load };
}
