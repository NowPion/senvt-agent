import { mount } from '@vue/test-utils';
import { nextTick } from 'vue';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import ThemePicker from '../../src/app/layouts/ThemePicker.vue';

const root = document.documentElement;
let media: EventTarget & { matches: boolean };

beforeEach(() => {
  media = Object.assign(new EventTarget(), { matches: false });
  vi.stubGlobal('matchMedia', () => media);
});
afterEach(() => {
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
  localStorage.removeItem('senvt.theme');
  root.removeAttribute('data-theme');
  root.style.removeProperty('color-scheme');
});

it('retains the manual theme when the OS changes, then resumes following the OS', async () => {
  const view = mount(ThemePicker);
  try {
    await view.get('input[value="dark"]').setValue(true);
    expect(root.dataset.theme).toBe('dark');
    expect(localStorage.getItem('senvt.theme')).toBe('dark');
    media.matches = true;
    media.dispatchEvent(new Event('change'));
    await view.get('input[value="light"]').setValue(true);
    expect(root.dataset.theme).toBe('light');
    media.dispatchEvent(new Event('change'));
    await nextTick();
    expect(root.dataset.theme).toBe('light');
    await view.get('input[value="system"]').setValue(true);
    expect(root.dataset.theme).toBe('dark');
    expect(localStorage.getItem('senvt.theme')).toBeNull();
    media.matches = false;
    media.dispatchEvent(new Event('change'));
    await nextTick();
    expect(root.dataset.theme).toBe('light');
  } finally { view.unmount(); }
});

it('keeps the current tab switchable if the browser blocks saving preferences', async () => {
  vi.spyOn(Storage.prototype, 'setItem').mockImplementation(() => { throw new DOMException('Storage blocked', 'SecurityError'); });
  const view = mount(ThemePicker);
  try {
    await view.get('input[value="dark"]').setValue(true);
    expect(root.dataset.theme).toBe('dark');
    await view.get('input[value="light"]').setValue(true);
    expect(root.dataset.theme).toBe('light');
  } finally { view.unmount(); }
});
