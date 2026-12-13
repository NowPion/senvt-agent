import { computed, onBeforeUnmount, ref, shallowRef, watch } from 'vue';
import { api } from '../../app/api';
import type { CopilotSessionDetailRead, CopilotSessionRead, ProposedTicketRead } from './types';

export interface ChatLink {
  sessionId: string;
  hostId: string;
  prompt: string;
  fresh: boolean;
}

export function useConversation(link: ChatLink, navigate: (id: string, replace?: boolean) => void) {
  const sessions = shallowRef<CopilotSessionRead[]>([]);
  const active = ref<CopilotSessionDetailRead | null>(null);
  const draft = ref('');
  const hostId = ref<string | null>(null);
  const appId = ref<string | null>(null);
  const listError = ref('');
  const error = ref('');
  const listing = ref(false);
  const loading = ref(false);
  const failedId = ref('');
  const deleting = ref('');
  const sending = ref(false);
  const deciding = ref('');
  const busy = computed(() => loading.value || sending.value || !!deciding.value);
  // The send API only updates non-null bindings. Clearing a binding, or changing
  // a cluster, requires a fresh session so the server cannot reuse the old target.
  const requiresNewSession = computed(() => !!active.value && (
    (!!active.value.host_id && !hostId.value) || (!!active.value.app_id && !appId.value) ||
    (!!active.value.cluster_id && appId.value !== active.value.app_id)
  ));
  let selection = 0;
  let listVersion = 0;
  let disposed = false;
  let createdId = '';

  async function loadList() {
    const version = ++listVersion;
    listing.value = true;
    listError.value = '';
    try {
      const list = await api.listCopilotSessions();
      if (version === listVersion) sessions.value = list;
    } catch (err) {
      if (version === listVersion) listError.value = err instanceof Error ? err.message : String(err);
    } finally {
      if (version === listVersion) listing.value = false;
    }
  }

  async function open(id: string) {
    const version = ++selection;
    loading.value = true;
    error.value = failedId.value = '';
    try {
      const detail = await api.getCopilotSession(id);
      if (version !== selection) return;
      active.value = detail;
      hostId.value = detail.host_id;
      appId.value = detail.app_id;
    } catch (err) {
      if (version !== selection) return;
      failedId.value = id;
      error.value = `加载对话失败：${err instanceof Error ? err.message : String(err)}`;
    } finally {
      if (version === selection) loading.value = false;
    }
  }

  function reset() {
    ++selection;
    active.value = null;
    loading.value = sending.value = false;
    deciding.value = failedId.value = error.value = draft.value = '';
    hostId.value = appId.value = null;
  }

  const initialList = loadList();
  watch([() => link.sessionId, () => link.hostId, () => link.prompt, () => link.fresh], async ([id, host, prompt, fresh]) => {
    // A just-created session is already loaded. Replacing its draft URL must not resend it.
    if (id && id === createdId && active.value?.id === id && !host && !prompt) {
      createdId = '';
      return;
    }
    createdId = '';
    reset();
    if (id) {
      draft.value = prompt;
      await open(id);
    } else if (host || prompt || fresh) {
      hostId.value = host || null;
      draft.value = prompt;
    } else {
      const version = selection;
      loading.value = true;
      await initialList;
      if (version !== selection) return;
      loading.value = false;
      if (sessions.value[0]) await open(sessions.value[0].id);
    }
  }, { immediate: true });

  onBeforeUnmount(() => {
    disposed = true;
    ++selection;
    ++listVersion;
  });

  function newChat() {
    reset();
    navigate('', false);
  }

  async function remove(id: string) {
    if (deleting.value || disposed) return;
    deleting.value = id;
    try {
      await api.deleteCopilotSession(id);
      if (disposed) return;
      ++listVersion;
      listing.value = false;
      sessions.value = sessions.value.filter((session) => session.id !== id);
      if (active.value?.id === id || link.sessionId === id || failedId.value === id) {
        reset();
        navigate(sessions.value[0]?.id || '', true);
      }
    } catch (err) {
      listError.value = `删除失败：${err instanceof Error ? err.message : String(err)}`;
    } finally {
      deleting.value = '';
    }
  }

  async function send() {
    const text = draft.value.trim();
    if (!text || busy.value || failedId.value) return;
    const version = selection;
    const target = { host_id: hostId.value || null, app_id: appId.value || null };
    sending.value = true;
    error.value = '';
    try {
      if (!active.value || requiresNewSession.value) {
        const created = await api.createCopilotSession({ title: '新运维对话', ...target });
        if (version !== selection) return;
        active.value = { ...created, messages: [] };
        createdId = created.id;
        navigate(created.id, true);
      }
      const id = active.value.id;
      const answer = await api.sendCopilotMessage(id, { content: text, ...target });
      if (version !== selection) return;
      draft.value = '';
      active.value.messages.push(answer);
      sending.value = false;
      void loadList();
      await open(id);
    } catch (err) {
      if (version !== selection) return;
      error.value = `未确认发送结果，请先刷新对话再决定是否重试。${err instanceof Error ? err.message : String(err)}`;
      void loadList();
    } finally {
      if (version === selection) sending.value = false;
    }
  }

  async function decide(ticket: ProposedTicketRead, approve: boolean) {
    const id = active.value?.id;
    if (!id || busy.value || ticket.status !== 'PENDING' || Date.parse(ticket.expires_at) <= Date.now()) return;
    const version = selection;
    deciding.value = ticket.id;
    error.value = '';
    try {
      if (approve) {
        const result = await api.approveCopilotTicket(id, ticket.id, 'operator');
        if (version !== selection) return;
        ticket.status = 'APPROVED';
        ticket.approver = 'operator';
        const execution = result.tool_runs.find((run) => run.tool_name === ticket.action_type);
        ticket.execution_succeeded = execution?.succeeded ?? null;
        ticket.execution_output = execution?.output ?? null;
        active.value?.messages.push(result);
      } else {
        const result = await api.rejectCopilotTicket(id, ticket.id, 'operator', '操作员已取消执行');
        if (version !== selection) return;
        Object.assign(ticket, result);
      }
    } catch (err) {
      if (version !== selection) return;
      deciding.value = '';
      await open(id);
      if (active.value?.id === id && !error.value) {
        error.value = `操作未确认，请核对审批状态。${err instanceof Error ? err.message : String(err)}`;
      }
    } finally {
      if (version === selection) {
        deciding.value = '';
        void loadList();
      }
    }
  }

  return {
    sessions, active, draft, hostId, appId, listError, error, listing, loading, failedId, deleting, sending, deciding,
    busy, requiresNewSession, loadList, open, newChat, remove, send, decide,
  };
}
