<script setup lang="ts">
import { onBeforeUnmount, onMounted, ref, watch } from 'vue';
import { Terminal } from '@xterm/xterm';
import { FitAddon } from '@xterm/addon-fit';
import '@xterm/xterm/css/xterm.css';
import type { HostRead } from '../assets/types';

const props = defineProps<{ host: HostRead; active: boolean; tabId: number; canReconnect: boolean }>();
const emit = defineEmits<{
  status: [state: '连接中' | '已连接' | '已断开' | '已退出' | '连接失败'];
  reconnect: [];
  close: [];
  focusTab: [];
}>();
const viewport = ref<HTMLDivElement>();
const connected = ref(false);
const ended = ref(false);
const failed = ref(false);
const description = ref('正在建立 SSH 连接…');
const dimensions = ref('');
const encoder = new TextEncoder();
let socket: WebSocket | undefined;
let term: Terminal;
let observer: ResizeObserver;
let timer: number;

function finish(state: '已断开' | '已退出' | '连接失败', message: string) {
  if (ended.value) return;
  ended.value = true;
  connected.value = false;
  failed.value = state === '连接失败';
  description.value = message;
  term.options.disableStdin = true;
  window.clearTimeout(timer);
  if (socket) {
    socket.onopen = socket.onmessage = socket.onclose = socket.onerror = null;
    socket.close();
    socket = undefined;
  }
  emit('status', state);
}

function sendInput(bytes: Uint8Array) {
  if (!connected.value || socket?.readyState !== WebSocket.OPEN) return;
  if (bytes.byteLength + socket.bufferedAmount > 1024 * 1024) {
    finish('连接失败', '输入量过大，已断开连接。请缩小粘贴内容后重新连接。');
    return;
  }
  for (let i = 0; i < bytes.length; i += 65536) {
    socket.send(bytes.length <= 65536 ? bytes : bytes.subarray(i, i + 65536));
  }
}

function shortcut(key: string) {
  sendInput(encoder.encode(key));
  term.focus();
}

function connect() {
  const url = new URL(`/api/v1/terminal/${encodeURIComponent(props.host.id)}`, window.location.href);
  url.protocol = url.protocol === 'https:' ? 'wss:' : 'ws:';
  const peer = new WebSocket(url.href);
  socket = peer;
  peer.binaryType = 'arraybuffer';
  let cols = term.cols;
  let rows = term.rows;
  timer = window.setTimeout(() => finish('连接失败', '建立终端连接超时，请检查本地服务和主机。'), 30000);
  peer.onopen = () => {
    const { ip, port, username, host_key_fingerprint } = props.host;
    cols = term.cols;
    rows = term.rows;
    peer.send(JSON.stringify({ type: 'connect', cols, rows, ip, port, username, fingerprint: host_key_fingerprint }));
  };
  peer.onmessage = ({ data }) => {
    if (data instanceof ArrayBuffer) {
      term.write(new Uint8Array(data), () => {
        if (connected.value && peer.readyState === WebSocket.OPEN) peer.send('{"type":"ack"}');
      });
      return;
    }
    let message;
    try {
      message = JSON.parse(data);
    } catch {
      finish('连接失败', '终端响应格式错误，请检查本地服务。');
      return;
    }
    if (message?.type === 'ready') {
      window.clearTimeout(timer);
      connected.value = true;
      term.options.disableStdin = false;
      description.value = '已连接';
      emit('status', '已连接');
      if (cols !== term.cols || rows !== term.rows) {
        peer.send(JSON.stringify({ type: 'resize', cols: term.cols, rows: term.rows }));
      }
      if (props.active) term.focus();
    } else if (message?.type === 'exit') {
      finish('已退出', Number.isInteger(message.status) ? `远程会话已退出 · 退出码 ${message.status}` : '远程会话已结束，未返回退出码。');
    } else {
      finish('连接失败', message?.type === 'error' ? message.message : '终端响应异常，请重新连接。');
    }
  };
  peer.onerror = peer.onclose = () => finish('连接失败', '终端连接已中断，请检查本地服务和网络。');
}

onMounted(() => {
  const el = viewport.value!;
  const style = getComputedStyle(el);
  term = new Terminal({
    disableStdin: true, scrollback: 3000, fontSize: 14, lineHeight: 1.15, logLevel: 'off',
    fontFamily: 'ui-monospace, "SF Mono", Menlo, Consolas, monospace', minimumContrastRatio: 4.5,
    theme: { background: style.getPropertyValue('--code-bg').trim(), foreground: style.getPropertyValue('--code-fg').trim() },
  });
  const fit = new FitAddon();
  term.loadAddon(fit);
  term.open(el);
  term.textarea?.setAttribute('aria-label', `${props.host.name} 的 SSH 终端输入，Shift + Esc 返回会话标签`);
  // Keep remote escape sequences from opening links or touching the local clipboard.
  for (const osc of [8, 52]) term.parser.registerOscHandler(osc, () => true);
  term.attachCustomKeyEventHandler(event => {
    if (event.key !== 'Escape' || !event.shiftKey) return true;
    if (event.type === 'keydown') emit('focusTab');
    return false;
  });
  term.onData(data => sendInput(encoder.encode(data)));
  term.onBinary(data => {
    const bytes = new Uint8Array(data.length);
    for (let i = 0; i < data.length; i++) bytes[i] = data.charCodeAt(i);
    sendInput(bytes);
  });
  term.onResize(({ cols, rows }) => {
    if (connected.value && socket?.readyState === WebSocket.OPEN) {
      socket.send(JSON.stringify({ type: 'resize', cols, rows }));
    }
  });
  function resize() {
    const size = fit.proposeDimensions();
    if (!size || !Number.isFinite(size.cols) || !Number.isFinite(size.rows)) return;
    const cols = Math.min(500, size.cols);
    const rows = Math.min(200, size.rows);
    if (cols !== term.cols || rows !== term.rows) term.resize(cols, rows);
    dimensions.value = `${cols} × ${rows}`;
  }
  resize();
  observer = new ResizeObserver(resize);
  observer.observe(el);
  window.addEventListener('pagehide', disconnect);
  try {
    connect();
  } catch (error) {
    if (!(error instanceof DOMException)) throw error;
    finish('连接失败', '浏览器无法建立终端连接，请检查本地服务地址。');
  }
});

watch(() => props.active, active => {
  if (active && connected.value) term.focus();
}, { flush: 'post' });

function disconnect() {
  finish('已断开', '已断开连接');
}

onBeforeUnmount(() => {
  window.removeEventListener('pagehide', disconnect);
  disconnect();
  observer.disconnect();
  term.dispose();
});
</script>

<template>
  <section :id="`shell-${tabId}`" :aria-labelledby="`tab-${tabId}`" role="tabpanel" class="shell"
    :class="{ inactive: !active }" :inert="!active" :aria-hidden="!active">
    <div class="session-head">
      <div class="min-w-0">
        <p class="mono target">{{ host.username }}@{{ host.ip }}:{{ host.port }} · {{ host.env.toUpperCase() }}</p>
        <p class="text-sm" :class="{ error: failed, online: connected, muted: !connected && !failed }" role="status">{{ description }}</p>
      </div>
      <div class="flex flex-wrap gap-2">
        <template v-if="ended">
          <el-button :disabled="!canReconnect" type="primary" @click="emit('reconnect')">重新连接</el-button>
          <el-button @click="emit('close')">关闭标签</el-button>
        </template>
        <el-button v-else type="danger" plain @click="disconnect">{{ connected ? '断开连接' : '取消连接' }}</el-button>
      </div>
    </div>
    <div class="console"><div ref="viewport" class="viewport" /></div>
    <footer class="session-foot">
      <div class="flex flex-wrap gap-2">
        <el-button :disabled="!connected" @click="shortcut('\x03')">Ctrl+C</el-button>
        <el-button :disabled="!connected" @click="shortcut('\t')">Tab</el-button>
        <el-button :disabled="!connected" @click="shortcut('\x1b')">Esc</el-button>
      </div>
      <span class="muted text-xs">Shift + Esc 返回会话标签</span>
      <span class="muted mono text-xs">{{ dimensions }}</span>
    </footer>
  </section>
</template>

<style scoped>
.shell { grid-area:1 / 1; min-width:0; align-self:start }
/* Keep every PTY measurable even while another tab is selected. */
.inactive { visibility:hidden; pointer-events:none }
.session-head, .session-foot { display:flex; flex-wrap:wrap; align-items:center; justify-content:space-between; gap:12px; padding:14px 18px }
.session-head { min-height:76px }
.target { font-size:.875rem; overflow-wrap:anywhere; margin-bottom:3px }
.error { color:var(--danger); overflow-wrap:anywhere }
.online { color:var(--success) }
.console { background:var(--code-bg); padding:12px 8px 12px 14px; overflow:hidden }
.console:focus-within { box-shadow:inset 0 0 0 2px var(--accent) }
.viewport { width:100%; height:clamp(290px, calc(100dvh - 465px), 1100px); overflow:hidden }
.session-foot { padding-block:12px }
@media (max-width:767px) {
  .session-head, .session-foot { padding:12px; gap:10px }
  .console { padding:10px 4px 10px 8px }
  .viewport { height:clamp(240px, 43dvh, 670px) }
}
</style>
