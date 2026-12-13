import { computed, onUnmounted, readonly, ref, watch } from 'vue';

type Appearance = 'light' | 'dark' | 'system';
const preferenceKey = 'senvt.theme';
const dark = ref(false);
export const isDark = readonly(dark);

function preference(value: string | null): Appearance {
  return value === 'dark' || value === 'light' ? value : 'system';
}

export function useAppearance() {
  const root = document.documentElement;
  const choice = ref(preference(root.style.colorScheme));
  const os = window.matchMedia?.('(prefers-color-scheme: dark)');
  const osDark = ref(os?.matches ?? false);
  const color = document.querySelector<HTMLMetaElement>('meta[name="theme-color"]');

  watch([choice, osDark], ([selected, systemDark]) => {
    dark.value = selected === 'system' ? systemDark : selected === 'dark';
    root.dataset.theme = dark.value ? 'dark' : 'light';
    root.style.colorScheme = selected === 'system' ? '' : selected;
    if (color) color.content = getComputedStyle(root).getPropertyValue('--canvas').trim();
  }, { immediate: true });

  function syncSystem() { osDark.value = os.matches; }
  function syncTabs(event: StorageEvent) {
    if (event.key === preferenceKey || event.key === null) choice.value = preference(event.newValue);
  }
  os?.addEventListener('change', syncSystem);
  window.addEventListener('storage', syncTabs);
  onUnmounted(() => {
    os?.removeEventListener('change', syncSystem);
    window.removeEventListener('storage', syncTabs);
  });

  return computed({
    get: () => choice.value,
    set(value: Appearance) {
      choice.value = value;
      try {
        if (value === 'system') localStorage.removeItem(preferenceKey);
        else localStorage.setItem(preferenceKey, value);
      } catch (error) {
        // Private browsing can block storage. The current tab still honors the choice.
        if (!(error instanceof DOMException)) throw error;
      }
    },
  });
}
