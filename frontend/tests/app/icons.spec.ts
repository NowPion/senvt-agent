import { describe, it, expect } from 'vitest';
import { mount } from '@vue/test-utils';
import AppIcon, { type IconName } from '../../src/shared/AppIcon.vue';

const ALL_ICONS: IconName[] = [
  'overview',
  'apps',
  'projects',
  'incidents',
  'alerts',
  'system',
  'inspections',
  'hosts',
  'assets',
  'approvals',
  'copilot',
  'more',
  'search',
  'refresh',
  'plus',
  'right',
  'down',
  'tasks',
  'warning',
  'check',
  'history',
  'logs',
  'terminal',
  'monitor',
  'databases',
  'schedules',
  'automation',
  'chart',
  'sun',
  'moon',
  'auto',
];

describe('AppIcon PNG rendering', () => {
  it.each(ALL_ICONS)('renders %s using a PNG mask without inline svg', (name) => {
    const wrapper = mount(AppIcon, { props: { name } });
    expect(wrapper.find('svg').exists()).toBe(false);
    const el = wrapper.find('.app-icon');
    expect(el.exists()).toBe(true);
    expect(el.attributes('data-icon')).toBe(name);
    const style = el.attributes('style') ?? '';
    expect(style).toMatch(/\.png|data:image\/png/i);
  });
});
