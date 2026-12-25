import { afterEach, expect, it, vi } from 'vitest';
import { openWorkspace } from '../../../src/features/deployments/deployWorkspace';

const editor = vi.hoisted(() => ({ dispose: vi.fn() }));
const terminal = vi.hoisted(() => ({
  open: vi.fn(), dispose: vi.fn(), writeln: vi.fn<(line: string, done: () => void) => void>(),
}));
vi.mock('monaco-editor/esm/vs/editor/editor.api', () => ({ editor: { create: () => editor } }));
vi.mock('monaco-editor/esm/vs/basic-languages/yaml/yaml.contribution', () => ({}));
vi.mock('@xterm/xterm', () => ({ Terminal: class { constructor() { return terminal; } } }));

afterEach(() => { vi.clearAllMocks(); vi.unstubAllGlobals(); });

it('bounds a slow terminal backlog, preserving recent output and stopping pending writes on disposal', () => {
  const disconnect = vi.fn();
  vi.stubGlobal('ResizeObserver', class { observe() {} disconnect = disconnect; });
  const workspace = openWorkspace(document.createElement('div'), document.createElement('div'), '');
  workspace.log('first');
  for (let i = 0; i < 500; i++) workspace.log(`event-${i} `);
  expect(terminal.writeln).toHaveBeenCalledOnce();
  const drain = terminal.writeln.mock.calls[0][1];
  drain();
  const text = terminal.writeln.mock.calls[1][0];
  expect(text).not.toContain('event-1 ');
  expect(text).toContain('省略');
  expect(text).toContain('event-499 ');
  workspace.log('unseen');
  workspace.dispose();
  terminal.writeln.mock.calls[1][1]();
  expect(terminal.writeln).toHaveBeenCalledTimes(2);
  expect(disconnect).toHaveBeenCalledOnce();
  expect(editor.dispose).toHaveBeenCalledOnce();
  expect(terminal.dispose).toHaveBeenCalledOnce();
});

it('releases both widgets when opening the terminal fails after creating the editor', () => {
  terminal.open.mockImplementationOnce(() => { throw new Error('terminal unavailable'); });
  expect(() => openWorkspace(document.createElement('div'), document.createElement('div'), '')).toThrow('terminal unavailable');
  expect(editor.dispose).toHaveBeenCalledOnce();
  expect(terminal.dispose).toHaveBeenCalledOnce();
});
