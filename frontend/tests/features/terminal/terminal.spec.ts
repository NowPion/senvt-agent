import { flushPromises, mount } from '@vue/test-utils';
import ElementPlus from 'element-plus';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { createMemoryHistory, createRouter } from 'vue-router';
import { api } from '../../../src/app/api';
import type { HostRead } from '../../../src/features/assets/types';
import TerminalPage from '../../../src/pages/TerminalPage.vue';

const devices = vi.hoisted(() => ({
  terminals: [] as Array<{
    input: (data: string) => void; binary: (data: string) => void; writes: Uint8Array[]; disposed: boolean;
  }>,
  observers: new Set<() => void>(),
  cols: 92,
}));

vi.mock('@xterm/xterm', () => ({
  Terminal: class {
    cols = 80;
    rows = 24;
    writes: Uint8Array[] = [];
    disposed = false;
    options = {};
    parser = { registerOscHandler() {} };
    input!: (data: string) => void;
    binary!: (data: string) => void;
    resized!: (size: { cols: number; rows: number }) => void;
    open() { devices.terminals.push(this); }
    loadAddon(addon: { activate: (term: unknown) => void }) { addon.activate(this); }
    onData(fn: typeof this.input) { this.input = fn; }
    onBinary(fn: typeof this.binary) { this.binary = fn; }
    onResize(fn: typeof this.resized) { this.resized = fn; }
    resize(cols: number, rows: number) {
      if (cols === this.cols && rows === this.rows) return;
      this.cols = cols;
      this.rows = rows;
      this.resized?.({ cols, rows });
    }
    write(data: Uint8Array, done: () => void) { this.writes.push(data); done(); }
    attachCustomKeyEventHandler() {}
    focus() {}
    dispose() { this.disposed = true; }
  },
}));

vi.mock('@xterm/addon-fit', () => ({
  FitAddon: class {
    activate() {}
    proposeDimensions() { return { cols: devices.cols, rows: 27 }; }
  },
}));

const sockets: Socket[] = [];
class Socket {
  static OPEN = 1;
  readyState = 0;
  bufferedAmount = 0;
  sent: (Uint8Array | string)[] = [];
  onopen?: () => void;
  onclose?: () => void;
  onmessage?: (message: { data: unknown }) => void;
  constructor(public url: string) { sockets.push(this); }
  send(frame: Uint8Array | string) { this.sent.push(frame); }
  open() {
    this.readyState = 1;
    this.onopen!();
    this.receive({ type: 'ready' });
  }
  receive(data: unknown) { this.onmessage!({ data: data instanceof ArrayBuffer ? data : JSON.stringify(data) }); }
  close() { this.readyState = 3; this.onclose?.(); }
}

const hosts: HostRead[] = ['alpha', 'beta', 'unverified'].map((id, index) => ({
  id, name: id, ip: `192.0.2.${index + 1}`, username: 'operator', port: 22, env: 'prod',
  auth_type: 'password', use_sudo: false, secret_masked: '******', capabilities: null,
  host_key_fingerprint: index < 2 ? `SHA256:${id}` : null,
}));

async function setup(hostId = 'alpha') {
  vi.stubGlobal('WebSocket', Socket);
  vi.stubGlobal('ResizeObserver', class {
    constructor(private callback: () => void) {}
    observe(target: HTMLElement) {
      if (target.classList.contains('viewport')) devices.observers.add(this.callback);
    }
    unobserve() { devices.observers.delete(this.callback); }
    disconnect() { devices.observers.delete(this.callback); }
  });
  const router = createRouter({
    history: createMemoryHistory(),
    routes: [{ path: '/terminal', component: TerminalPage }, { path: '/assets', component: {} }],
  });
  await router.push(`/terminal?hostId=${hostId}`);
  vi.spyOn(api, 'listHosts').mockResolvedValue(hosts);
  const page = mount(TerminalPage, {
    global: {
      plugins: [ElementPlus, router],
      stubs: {
        ElDialog: {
          props: ['modelValue'],
          template: '<div v-if="modelValue" role="dialog"><slot /><slot name="footer" /></div>',
        },
      },
    },
  });
  await flushPromises();
  const button = (name: string) => page.findAll('button').find(node =>
    node.text() === name && !node.element.closest('[aria-hidden="true"]'),
  )!;
  async function connect() {
    await button('新建会话').trigger('click');
    await button('确认连接').trigger('click');
    await flushPromises();
    sockets.at(-1)!.open();
    await flushPromises();
  }
  return { page, router, button, connect };
}

afterEach(() => {
  devices.terminals.length = sockets.length = 0;
  devices.cols = 92;
  devices.observers.clear();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

describe('在线 SSH 终端', () => {
  it('requires confirmation even for a deep link and blocks unverified or removed hosts', async () => {
    const { page, router, button } = await setup('unverified');
    try {
      expect(button('新建会话').attributes('disabled')).toBeDefined();
      expect(page.text()).toContain('探测');
      await router.push('/terminal?hostId=removed');
      expect(button('新建会话').attributes('disabled')).toBeDefined();
      await router.push('/terminal?hostId=beta');
      await button('新建会话').trigger('click');
      const dialog = page.get('[role="dialog"]').text();
      for (const value of ['beta', 'operator', '192.0.2.2', 'SHA256:beta']) expect(dialog).toContain(value);
      await button('取消').trigger('click');
      expect(sockets).toHaveLength(0);
    } finally { page.unmount(); }
  });

  it('keeps hidden sessions sized, routes raw keystrokes independently and cleans up every tab', async () => {
    const { page, router, connect, button } = await setup();
    try {
      await connect();
      await router.push('/terminal?hostId=beta');
      await connect();
      const [a, b] = sockets;
      expect(String(a.url)).toMatch(/\/api\/v1\/terminal\/alpha$/);
      expect(String(b.url)).toMatch(/\/api\/v1\/terminal\/beta$/);
      expect(JSON.parse(b.sent[0] as string)).toMatchObject({
        type: 'connect', cols: 92, rows: 27, username: 'operator', fingerprint: 'SHA256:beta',
      });
      await button('Ctrl+C').trigger('click');
      expect(Array.from(b.sent.at(-1) as Uint8Array)).toEqual([3]);
      devices.cols = 115;
      devices.observers.forEach(cb => cb());
      for (const peer of [a, b]) {
        expect(JSON.parse(peer.sent.at(-1) as string)).toEqual({ type: 'resize', cols: 115, rows: 27 });
      }
      await page.findAll('[role="tab"]')[0].trigger('click');
      devices.terminals[0].input('中');
      expect(Array.from(a.sent.at(-1) as Uint8Array)).toEqual([228, 184, 173]);
      devices.terminals[0].binary('\xff');
      expect(Array.from(a.sent.at(-1) as Uint8Array)).toEqual([255]);
      b.receive(new Uint8Array([27, 91, 75]).buffer);
      expect(devices.terminals[0].writes).toHaveLength(0);
      expect(Array.from(devices.terminals[1].writes[0])).toEqual([27, 91, 75]);
      expect(JSON.parse(b.sent.at(-1) as string)).toEqual({ type: 'ack' });
    } finally { page.unmount(); }
    expect(sockets.map(peer => peer.readyState)).toEqual([3, 3]);
    expect(devices.terminals.every(term => term.disposed)).toBe(true);
    expect(devices.observers.size).toBe(0);
  });

  it('preserves the exit status and reconfirms the session host after selection changes', async () => {
    const { page, router, connect, button } = await setup();
    try {
      await connect();
      sockets[0].receive({ type: 'exit', status: 42 });
      sockets[0].close();
      await router.push('/terminal?hostId=beta');
      expect(page.text()).toContain('退出码 42');
      await button('重新连接').trigger('click');
      expect(page.get('[role="dialog"]').text()).toContain('192.0.2.1');
      expect(sockets).toHaveLength(1);
      await button('确认连接').trigger('click');
      await flushPromises();
      expect(String(sockets[1].url)).toMatch(/\/alpha$/);
      sockets[1].open();
      await flushPromises();
      await button('断开连接').trigger('click');
      expect(sockets[1].readyState).toBe(3);
      expect(page.text()).toContain('已断开');
    } finally { page.unmount(); }
  });
});
