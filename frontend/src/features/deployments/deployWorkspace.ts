/// <reference types="vite/client" />
import { editor } from 'monaco-editor/esm/vs/editor/editor.api';
import EditorWorker from 'monaco-editor/esm/vs/editor/editor.worker?worker';
import 'monaco-editor/esm/vs/basic-languages/yaml/yaml.contribution';
import { Terminal } from '@xterm/xterm';
import { watch } from 'vue';
import { isDark } from '../../shared/theme';
import { boundedLogLine } from '../logs/ndjson';
import '@xterm/xterm/css/xterm.css';

Object.assign(self, { MonacoEnvironment: { getWorker: () => new EditorWorker() } });

export interface DeployWorkspace {
  yaml: editor.IStandaloneCodeEditor;
  log(line: string): void;
  dispose(): void;
}

export function openWorkspace(editorEl: HTMLElement, termEl: HTMLElement, content: string): DeployWorkspace {
  const yaml = editor.create(editorEl, {
    value: content,
    language: 'yaml',
    theme: isDark.value ? 'vs-dark' : 'vs',
    ariaLabel: '部署清单 YAML',
    automaticLayout: true,
    minimap: { enabled: false },
    scrollBeyondLastLine: false,
    lineNumbersMinChars: 3,
    tabSize: 2,
  });
  let term: Terminal | undefined;
  let observer: ResizeObserver | undefined;
  let stopTheme: (() => void) | undefined;
  let writing = false;
  let skipped = 0;
  const pending: string[] = [];

  function dispose() {
    stopTheme?.();
    observer?.disconnect();
    pending.length = 0;
    term?.dispose();
    term = undefined;
    yaml.dispose();
  }

  try {
    term = new Terminal({
      rows: 9, scrollback: 2000, convertEol: true, disableStdin: true, fontSize: 13,
      theme: { background: '#152a3a', foreground: '#f4f7fa' },
    });
    term.open(termEl);
    stopTheme = watch(isDark, dark => editor.setTheme(dark ? 'vs-dark' : 'vs'));
    observer = new ResizeObserver(() => {
      const cellWidth = termEl.querySelector('.xterm-screen')?.clientWidth;
      if (term && cellWidth) term.resize(Math.max(2, Math.floor((termEl.clientWidth - 18) * term.cols / cellWidth)), term.rows);
    });
    observer.observe(termEl);
  } catch (reason) {
    dispose();
    throw reason;
  }

  // xterm's scrollback only bounds rendered rows. Keep just one asynchronous write in flight.
  function flush() {
    if (!term || !pending.length) { writing = false; return; }
    const prefix = skipped ? `已省略 ${skipped} 条较早的发布日志\r\n` : '';
    const batch = prefix + pending.join('\r\n');
    pending.length = skipped = 0;
    writing = true;
    term.writeln(batch, flush);
  }

  return {
    yaml,
    log(line: string) {
      if (!term) return;
      if (pending.length === 128) { pending.shift(); skipped++; }
      pending.push(boundedLogLine(line));
      if (!writing) flush();
    },
    dispose,
  };
}
