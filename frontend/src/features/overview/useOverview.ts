import { computed, onMounted, onUnmounted, ref, shallowRef } from 'vue';
import { api } from '../../app/api';
import type { Overview } from './types';

export function useOverview() {
  const data = shallowRef<Overview>();
  const loading = ref(false);
  const error = ref('');
  const refreshedAt = computed(() => data.value && new Date(data.value.updated_at).toLocaleTimeString('zh-CN'));
  let request: AbortController | undefined;
  let timer: number;

  async function refresh() {
    if (loading.value) return;
    const controller = new AbortController();
    request = controller;
    loading.value = true;
    const timeout = setTimeout(() => controller.abort('timeout'), 12_000);
    try {
      data.value = await api.overview(controller.signal);
      error.value = '';
    } catch (e) {
      error.value = controller.signal.aborted ? '获取值班数据超时' : e instanceof Error ? e.message : '无法载入值班数据';
    } finally {
      clearTimeout(timeout);
      loading.value = false;
    }
  }

  function refreshVisible() {
    if (!document.hidden) void refresh();
  }
  onMounted(() => {
    void refresh();
    timer = window.setInterval(refreshVisible, 30_000);
    document.addEventListener('visibilitychange', refreshVisible);
  });
  onUnmounted(() => {
    clearInterval(timer);
    document.removeEventListener('visibilitychange', refreshVisible);
    request?.abort();
  });
  return { data, loading, error, refreshedAt, refresh };
}
