import { readNdjson } from '../logs/ndjson';
import { responseError } from '../../shared/api/http';
import type { CopilotMessageRead } from './types';

export const stages = { plan: '正在制定排查计划', collect: '正在收集证据', retry: '正在补充取证', review: '正在复核证据' };
export const states = { running: '执行中', succeeded: '成功', failed: '失败', blocked: '已拦截', skipped: '已跳过' };
export interface LiveTool {
  type: 'tool';
  id: number;
  name: string;
  role: string | null;
  status: keyof typeof states;
  duration_ms?: number;
}
export type LiveEvent = LiveTool | { type: 'delta'; text: string } | { type: 'reset' }
  | { type: 'stage'; stage: keyof typeof stages };
export interface LiveReply {
  text: string;
  tools: Map<number, LiveTool>;
  stage?: keyof typeof stages;
}
export interface StreamOptions {
  signal: AbortSignal;
  onEvent: (event: LiveEvent) => void;
}

type Frame = LiveEvent | { type: 'message'; message: CopilotMessageRead } | { type: 'error'; detail: string };

export async function receiveReply(response: Response, id: string, { signal, onEvent }: StreamOptions) {
  if (!response.ok) throw await responseError(response);
  const media = response.headers.get('Content-Type')?.split(';')[0];
  // Negotiate on the original POST; never retry a turn just because its stream closed.
  let reply: CopilotMessageRead | undefined;
  if (media === 'application/json') {
    reply = await response.json();
  } else {
    if (media !== 'application/x-ndjson' || !response.body) throw new Error('浏览器无法接收回复流。');
    await readNdjson<Frame>(response.body, signal, frame => {
      switch (frame.type) {
        case 'message':
          reply = frame.message;
          return true;
        case 'error':
          throw new Error(frame.detail);
        case 'delta':
          if (typeof frame.text !== 'string') throw new Error('回复正文格式无效。');
          break;
        case 'reset': break;
        case 'tool':
          if (!Number.isInteger(frame.id) || typeof frame.name !== 'string' || !Object.hasOwn(states, frame.status))
            throw new Error('工具状态格式无效。');
          break;
        case 'stage':
          if (!Object.hasOwn(stages, frame.stage)) throw new Error('排查阶段无效。');
          break;
        default: throw new Error('无法识别的回复内容。');
      }
      onEvent(frame);
      return false;
    }, 4 * 1024 * 1024); // The terminal record includes query rows, tool outputs and investigation evidence.
  }
  signal.throwIfAborted();
  if (!reply) throw new Error('回复流意外中断。');
  if (reply.session_id !== id || !reply.id || reply.role !== 'assistant' || !Array.isArray(reply.tool_runs)) {
    throw new Error('回复与当前对话不匹配。');
  }
  return reply;
}
