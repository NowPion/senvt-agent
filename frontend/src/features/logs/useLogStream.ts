import { computed, onBeforeUnmount, ref, shallowRef } from 'vue';
import { api } from '../../app/api';
import { ApiError } from '../../shared/api/http';
import type { LogLine, LogSource } from './api';

export interface Selection {
  source: LogSource;
  label: string;
  key: string;
}

interface Row extends LogLine { id: number; clock: string }
const limit = 2000;
const clock = new Intl.DateTimeFormat('zh-CN', {
  month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit', second: '2-digit', hourCycle: 'h23',
});

export function useLogStream() {
  const controller = shallowRef<AbortController>();
  const running = computed(() => !!controller.value);
  const paused = ref(false);
  const rows = shallowRef<Row[]>([]);
  const statuses = ref<{ label: string; status: string; error?: string }[]>([]);
  const failure = ref('');
  const received = ref(0);
  const keyword = ref('');
  const sourceFilter = ref(-1);
  const level = ref('');
  let total = 0;
  let timer: number | undefined;
  // A fixed-size ring bounds the paused backlog, even in background tabs where timers are throttled.
  const pending: Row[] = [];
  let offset = 0;

  const filtered = computed(() => {
    const search = keyword.value.toLowerCase().trim();
    if (!search && !level.value && sourceFilter.value < 0) return rows.value;
    return rows.value.filter((row) => (sourceFilter.value < 0 || sourceFilter.value === row.source)
      && (!level.value || level.value === row.level) && (!search || row.text.toLowerCase().includes(search)));
  });

  function flush() {
    window.clearTimeout(timer);
    timer = undefined;
    received.value = total;
    if (paused.value || !pending.length) return;
    if (pending.length === limit) {
      const ordered = pending.slice(offset);
      for (let index = 0; index < offset; index++) ordered.push(pending[index]);
      rows.value = ordered;
    } else {
      const dropped = Math.max(0, pending.length + rows.value.length - limit);
      const current = rows.value.slice(dropped);
      current.push(...pending);
      rows.value = current;
    }
    pending.length = offset = 0;
  }

  function togglePause() {
    flush();
    paused.value = !paused.value;
    if (!paused.value) flush();
  }

  function clear() {
    pending.length = offset = total = 0;
    rows.value = [];
    flush();
  }

  function stop() {
    controller.value?.abort();
    controller.value = undefined;
    paused.value = false;
    flush();
    for (const entry of statuses.value) {
      if (!entry.error && entry.status !== '已结束') entry.status = '已停止';
    }
  }

  function reset() {
    stop();
    clear();
    sourceFilter.value = -1;
    statuses.value = [];
    failure.value = '';
  }

  async function start(selection: Selection[], tail: number) {
    if (running.value || !selection.length) return;
    reset();
    const active = new AbortController();
    controller.value = active;
    statuses.value = selection.map(({ label }) => ({ label, status: '连接中' }));
    try {
      await api.streamLogs({ sources: selection.map(({ source }) => source), tail }, active.signal, (event) => {
        if (active.signal.aborted) return;
        const entry = statuses.value[event.source];
        if (event.type === 'line') {
          pending[offset] = { ...event, id: ++total, clock: clock.format(new Date(event.time)) };
          offset = (offset + 1) % limit;
          timer ??= window.setTimeout(flush, 100);
        } else if (event.type === 'error') {
          entry.error = event.message;
          entry.status = '读取失败';
        } else {
          entry.status = event.type === 'ready' ? '接收中' : '已结束';
        }
      });
    } catch (error) {
      if (!active.signal.aborted) {
        failure.value = error instanceof ApiError ? error.message : '日志连接中断，请检查网络后重新开始。';
      }
    } finally {
      if (active === controller.value) stop();
    }
  }

  async function history(selection: Selection, start: Date, end: Date) {
    if (running.value) return;
    reset();
    const active = new AbortController();
    controller.value = active;
    const label = `${selection.label} · ${clock.format(start)} 至 ${clock.format(end)}`;
    statuses.value = [{ label, status: '正在查询' }];
    try {
      const data = await api.logHistory({ source: selection.source, start_at: start.toISOString(), end_at: end.toISOString() }, active.signal);
      if (active.signal.aborted) return;
      rows.value = data.lines.map((line): Row => ({ ...line, source: 0, type: 'line', id: ++total, clock: clock.format(new Date(line.time)) }));
      received.value = total;
      statuses.value[0].status = data.truncated ? '已达上限，请缩小时间范围' : '查询完成';
    } catch (error) {
      if (active.signal.aborted) return;
      statuses.value[0].status = '查询失败';
      failure.value = error instanceof Error ? error.message : '历史日志查询失败';
    } finally {
      if (active === controller.value) controller.value = undefined;
    }
  }

  function download() {
    const body = filtered.value.map((row) =>
      `${row.time}\t${statuses.value[row.source].label}\t${row.level.toUpperCase()}\t${row.text}\n`);
    const href = URL.createObjectURL(new Blob(body, { type: 'text/plain;charset=utf-8' }));
    const link = document.createElement('a');
    link.href = href;
    link.download = `logs-${new Date().toISOString().replaceAll(':', '-')}.txt`;
    link.click();
    window.setTimeout(URL.revokeObjectURL.bind(URL, href), 1000);
  }

  onBeforeUnmount(stop);
  return { running, paused, received, rows, filtered, statuses, failure, keyword, sourceFilter, level,
    start, history, stop, reset, togglePause, clear, download };
}
