/// <reference types="vite/client" />
import { editor } from 'monaco-editor/esm/vs/editor/editor.api';
import EditorWorker from 'monaco-editor/esm/vs/editor/editor.worker?worker';
import 'monaco-editor/esm/vs/basic-languages/yaml/yaml.contribution';
import { Terminal } from '@xterm/xterm';
import { watch } from 'vue';
import { isDark } from '../../shared/theme';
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
  const term = new Terminal({
    rows: 9, convertEol: true, disableStdin: true, fontSize: 13,
    theme: { background: '#152a3a', foreground: '#f4f7fa' },
  });
  term.open(termEl);
  const stopTheme = watch(isDark, dark => editor.setTheme(dark ? 'vs-dark' : 'vs'));
  const observer = new ResizeObserver(() => {
    const cellWidth = termEl.querySelector('.xterm-screen')?.clientWidth;
    if (cellWidth) term.resize(Math.max(2, Math.floor((termEl.clientWidth - 18) * term.cols / cellWidth)), term.rows);
  });
  observer.observe(termEl);
  return {
    yaml,
    log(line: string) { term.writeln(line); },
    dispose() {
      stopTheme();
      observer.disconnect();
      term.dispose();
      yaml.dispose();
    },
  };
}
