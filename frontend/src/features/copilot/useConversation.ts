import { computed, onBeforeUnmount, ref, shallowRef, watch } from 'vue';
import { api } from '../../app/api';
import type { LiveReply } from './replyStream';
import { sameSshRoute, type DatabaseProfile } from '../databases/api';
import type { CopilotMessageRead, CopilotSessionDetailRead, CopilotSessionRead, InvestigationProgress, ProposedTicketRead } from './types';

interface DatabaseOption extends DatabaseProfile {
  key: string;
}

function databaseOptions(profile: DatabaseProfile): DatabaseOption[] {
  const { id, engine, database, available_databases } = profile;
  if (!id?.trim() || (engine !== 'mysql' && engine !== 'postgresql')) return [];
  if (available_databases) {
    return available_databases.map(name => ({ ...profile, key: `${id}:${name}`, database: name }));
  }
  return database?.trim() ? [{ ...profile, key: id }] : [];
}

function sameDatabase(before?: DatabaseProfile, after?: DatabaseProfile) {
  return before && after && before.id === after.id && before.name === after.name && before.engine === after.engine &&
    before.database === after.database && before.host === after.host && before.port === after.port &&
    before.username === after.username && before.tls === after.tls && sameSshRoute(before.ssh, after.ssh);
}

// Never take rows from history. Only an automatic sync can carry this page's POST results forward.
function sessionMessages(detail: CopilotSessionDetailRead, live: CopilotMessageRead[] = []) {
  const pending = new Map(live.filter(message => message.session_id === detail.id && message.role === 'assistant' &&
    (message.query_results?.length || message.memory_target || message.memory_refs?.length || message.can_feedback === true))
    .map(message => [message.id, message]));
  const messages = detail.messages.map(({ query_results, ...message }) => {
    const posted = pending.get(message.id);
    pending.delete(message.id);
    if (!posted || message.role !== 'assistant' || message.session_id !== detail.id) return message;
    // Keep live metadata if an older snapshot omits it. Explicit null/empty values take precedence.
    return {
      memory_target: posted.memory_target, memory_refs: posted.memory_refs,
      can_feedback: posted.can_feedback, feedback: posted.feedback, ...message, query_results: posted.query_results,
    };
  });
  // The GET snapshot can still lag behind the last reply.
  return [...messages, ...pending.values()];
}

export interface ChatLink {
  sessionId: string;
  messageId?: string;
  hostId: string;
  clusterId?: string;
  namespace?: string;
  invalidClusterLink?: boolean;
  prompt: string;
  fresh: boolean;
}

export function useConversation(link: ChatLink, navigate: (id: string, replace?: boolean) => void) {
  const sessions = shallowRef<CopilotSessionRead[]>([]);
  const active = ref<CopilotSessionDetailRead | null>(null);
  const draft = ref('');
  const hostId = ref<string | null>(null);
  const appId = ref<string | null>(null);
  const databaseKey = ref('');
  const clusterId = ref<string | null>(null);
  const namespace = ref<string | null>(null);
  const clusterMode = computed(() => !!clusterId.value || !!namespace.value || !!link.invalidClusterLink);
  const clusterError = ref('');
  const clusterName = ref('');
  const investigate = ref(false);
  const style = ref<'brief' | 'detailed' | 'default'>('default');
  const remember = ref(false);
  try {
    const saved = localStorage.getItem('senvt.copilot.style');
    if (saved === 'brief' || saved === 'detailed') style.value = saved;
    remember.value = localStorage.getItem('senvt.copilot.remember') === 'true';
  } catch { /* Storage is optional in private windows. */ }
  watch([style, remember], () => {
    try {
      localStorage.setItem('senvt.copilot.style', style.value);
      localStorage.setItem('senvt.copilot.remember', String(remember.value));
    } catch { /* Keep the preference for this page only. */ }
  });
  const profiles = shallowRef<DatabaseProfile[]>([]);
  const databases = computed<DatabaseOption[]>(() => profiles.value.flatMap(profile =>
    investigate.value && profile.engine === 'redis' ? [{ ...profile, key: profile.id }] : databaseOptions(profile)));
  const databaseNotice = ref('');
  watch(databaseKey, value => { if (value) databaseNotice.value = ''; });
  watch(investigate, () => {
    if (databaseKey.value) databaseNotice.value = '切换排查模式后，已清空只读数据库选择；如需查库请重新在顶部选择。';
    databaseKey.value = '';
  }, { flush: 'sync' });
  const selectedDatabase = computed(() => databases.value.find(item => item.key === databaseKey.value));
  const databaseState = ref<'loading' | 'ready' | 'failed'>('loading');
  watch([() => hostId.value || null, () => appId.value || null], () => {
    if (databaseKey.value) databaseNotice.value = '切换目标主机或关联应用后，已清空只读数据库选择；如需查表请重新在顶部选择。';
    databaseKey.value = '';
  }, { flush: 'sync' });
  const listError = ref('');
  const error = ref('');
  const listing = ref(false);
  const loading = ref(false);
  const failedId = ref('');
  const deleting = ref('');
  const sending = ref(false);
  const live = ref<LiveReply | null>(null);
  let reader: AbortController | undefined;
  const deciding = ref('');
  const progress = ref<InvestigationProgress | null>(null);
  const stopping = ref<'pause' | 'cancel' | ''>('');
  const disconnected = ref(false);
  let tracked = '';
  let progressTimer = 0;
  const busy = computed(() => loading.value || sending.value || !!deciding.value || !!stopping.value ||
    (!!progress.value && !progress.value.can_resume));
  const requiresNewSession = computed(() => !clusterMode.value && !!active.value && (
    (!!active.value.host_id && !hostId.value) || (!!active.value.app_id && !appId.value)
  ));
  let selection = 0;
  let listVersion = 0;
  let disposed = false;
  let createdId = '';

  function sameCluster(row: CopilotSessionRead) {
    return (row.cluster_id ?? null) === clusterId.value && (row.namespace ?? null) === namespace.value &&
      (!clusterMode.value || (!row.app_id && !row.host_id));
  }

  // Resolve only the selected ID. Never default to another cluster, namespace, or a host conversation.
  async function checkCluster(version: number) {
    const id = clusterId.value;
    const ns = namespace.value;
    if (!id || !ns || hostId.value || appId.value || link.invalidClusterLink) {
      clusterError.value = '集群目标不完整或有冲突，请从集群总览重新进入。';
      return false;
    }
    const clusters = await api.listK8sClusters().catch(() => null);
    if (version !== selection || id !== clusterId.value || ns !== namespace.value) return false;
    const cluster = clusters?.find(item => item.id === id);
    if (!cluster?.allowed_namespaces.includes(ns)) {
      clusterError.value = '无法确认集群和命名空间，请从集群总览重新选择。';
      return false;
    }
    clusterName.value = cluster.name;
    clusterError.value = '';
    return true;
  }

  async function loadDatabases(version?: number) {
    if (version === undefined) databaseState.value = 'loading';
    const available = await api.listDatabases().catch(() => null);
    if (disposed || (version !== undefined && version !== selection)) return;
    profiles.value = available ?? [];
    databaseState.value = available ? 'ready' : 'failed';
  }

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

  async function open(id: string, sync = false) {
    const version = ++selection;
    stopTracking();
    if (!sync) {
      const manualRefresh = active.value?.id === id;
      const hadDatabase = !!databaseKey.value;
      const hadResults = manualRefresh && !!active.value?.messages.some(message => !!message.query_results?.length);
      databaseKey.value = '';
      databaseNotice.value = manualRefresh && (hadDatabase || hadResults)
        ? '刷新对话不会保留只读数据库选择和查询明细；如需继续查表，请重新在顶部选择。' : '';
      if (active.value) active.value.messages = sessionMessages(active.value);
    }
    loading.value = true;
    error.value = failedId.value = '';
    try {
      const detail = await api.getCopilotSession(id);
      if (version !== selection) return;
      if (detail.id !== id) throw new Error('对话不匹配，请重新选择。');
      if (active.value?.id === id && !sameCluster(detail)) throw new Error('集群目标不匹配，请重新选择。');
      const live = sync && active.value?.id === id ? active.value.messages : [];
      active.value = { ...detail, messages: sessionMessages(detail, live) };
      hostId.value = detail.host_id;
      appId.value = detail.app_id;
      clusterId.value = detail.cluster_id ?? null;
      namespace.value = detail.namespace ?? null;
      if (detail.investigation) {
        progress.value = detail.investigation;
        stopping.value = detail.investigation.control || '';
        track(id, detail.investigation.request_id);
      }
      if (clusterMode.value && !sync) {
        if (link.prompt || link.hostId) draft.value = '';
        await checkCluster(version);
      }
    } catch (err) {
      if (version !== selection) return;
      failedId.value = id;
      error.value = `加载对话失败：${err instanceof Error ? err.message : String(err)}`;
    } finally {
      if (version === selection) loading.value = false;
    }
  }

  function reset() {
    stopTracking();
    ++selection;
    active.value = null;
    loading.value = sending.value = false;
    deciding.value = failedId.value = error.value = draft.value = '';
    investigate.value = false;
    hostId.value = appId.value = null;
    clusterId.value = namespace.value = null;
    clusterName.value = clusterError.value = '';
    databaseKey.value = '';
    databaseNotice.value = '';
  }

  void loadDatabases();
  const initialList = loadList();
  watch([() => link.sessionId, () => link.hostId, () => link.clusterId, () => link.namespace,
    () => link.prompt, () => link.fresh, () => link.invalidClusterLink],
  async ([id, host, linkedCluster, linkedNamespace, prompt, fresh, invalid]) => {
    // Replacing a just-created draft URL must not reset or resend the in-flight question.
    if (id && id === createdId && active.value?.id === id && !host && !prompt && !invalid && !linkedCluster && !linkedNamespace) {
      createdId = '';
      return;
    }
    createdId = '';
    reset();
    if (invalid) {
      clusterError.value = '集群入口目标冲突或不完整，请从集群总览重新进入。';
    } else if (linkedCluster || linkedNamespace) {
      clusterId.value = linkedCluster || null;
      namespace.value = linkedNamespace || null;
      const version = selection;
      loading.value = true;
      try { await checkCluster(version); }
      finally { if (version === selection) loading.value = false; }
    } else if (id) {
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
    stopTracking();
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

  function stopTracking() {
    reader?.abort();
    reader = undefined;
    live.value = null;
    tracked = '';
    window.clearTimeout(progressTimer);
    progress.value = null;
    stopping.value = '';
    disconnected.value = false;
  }

  function track(id: string, requestId: string) {
    const version = selection;
    tracked = requestId;
    const poll = async () => {
      const current = await api.investigationProgress(id, requestId).catch(() => undefined);
      if (version !== selection || tracked !== requestId) return;
      disconnected.value = current === undefined;
      // A fast reply may be final before the first poll. Null alone does not confirm acceptance.
      if (current?.completed || (current === null && progress.value) || (current?.can_resume && sending.value)) {
        if (sending.value) {
          sending.value = false;
          draft.value = '';
        }
        void loadList();
        await open(id, true);
        return;
      }
      if (current) {
        progress.value = current;
        if (current.control) stopping.value = current.control;
      }
      progressTimer = window.setTimeout(poll, 2000);
    };
    progressTimer = window.setTimeout(poll, 2000);
  }

  async function stopInvestigation(action: 'pause' | 'cancel') {
    const id = active.value?.id;
    const version = selection;
    const requestId = tracked;
    if (!id || !progress.value || !tracked || stopping.value) return;
    stopping.value = action;
    try {
      await api.controlInvestigation(id, progress.value.message_id, action);
    } catch {
      if (version !== selection || tracked !== requestId) return;
      stopping.value = progress.value?.control || '';
      error.value = '停止请求未确认，请核对排查结果。';
    }
  }

  async function send(resumeId?: string, localScan = false) {
    const text = draft.value.trim();
    if (!text || busy.value || failedId.value || clusterError.value || link.invalidClusterLink) return;
    const takeover = progress.value;
    if (takeover && resumeId !== takeover.message_id) return;
    const key = databaseKey.value;
    const selected = selectedDatabase.value;
    const scoped = clusterMode.value;
    if (scoped && (localScan || key || hostId.value || appId.value || !clusterId.value || !namespace.value)) return;
    if (takeover) {
      // A poll already in flight must not sync history while the new target is being checked.
      ++selection;
      stopTracking();
    }
    const version = selection;
    const target = scoped
      ? { cluster_id: clusterId.value, namespace: namespace.value! }
      : { host_id: hostId.value || null, app_id: appId.value || null };
    databaseNotice.value = '';
    sending.value = true;
    error.value = '';
    try {
      if (scoped && !(await checkCluster(version))) return;
      if (version !== selection) return;
      if (key) {
        await loadDatabases(version);
        if (version !== selection) return;
        if (key !== databaseKey.value || !sameDatabase(selected, selectedDatabase.value)) {
          databaseKey.value = '';
          error.value = '无法确认原数据库连接，消息未发送。请核对后重新选择。';
          return;
        }
      }
      if (!active.value || requiresNewSession.value) {
        const created = await api.createCopilotSession({ title: '新运维对话', ...target });
        if (version !== selection) return;
        if (!sameCluster(created)) {
          clusterError.value = '会话目标响应不匹配，未发送问题。请从集群总览重新进入。';
          return;
        }
        active.value = { ...created, messages: [] };
        createdId = created.id;
        navigate(created.id, true);
      }
      const id = active.value.id;
      const latest = active.value.messages.at(-1);
      const answerClarification = !localScan && !!latest?.clarification
        && !(selected && !investigate.value && latest.memory_target?.database === false);
      const tracking = !localScan && (investigate.value || answerClarification || /综合排查|联合诊断|多维排查|全面排查/.test(text));
      const requestId = tracking ? globalThis.crypto?.randomUUID?.() : undefined;
      if (requestId) track(id, requestId);
      reader = new AbortController();
      live.value = { text: '', tools: new Map() };
      const answer = await api.sendCopilotMessage(id, {
        ...(requestId && { request_id: requestId }),
        content: text, ...target, ...(selected && { database_id: selected.id }),
        ...(localScan ? { mode: 'project' as const } : investigate.value && { mode: 'investigate' as const }),
        ...(resumeId && { resume_id: resumeId }),
        ...(style.value !== 'default' && { style: style.value }),
        ...(remember.value && { remember: true }),
        ...(answerClarification && { clarification_id: latest.id }),
        ...(selected?.available_databases && { database_name: selected.database }),
      }, {
        signal: reader.signal,
        onEvent(event) {
          const pending = live.value;
          if (!pending || version !== selection || id !== active.value?.id) return;
          switch (event.type) {
            case 'delta': pending.text += event.text; break;
            case 'reset': pending.text = ''; break;
            case 'tool': pending.tools.set(event.id, event); break;
            case 'stage': pending.stage = event.stage; break;
          }
        },
      });
      if (version !== selection) return;
      stopTracking();
      if (answer.session_id !== id) throw new Error('回复与当前对话不匹配。');
      draft.value = '';
      active.value.messages.push(answer);
      sending.value = false;
      void loadList();
      await open(id, true);
    } catch (err) {
      if (version !== selection) return;
      const message = `未确认发送结果，请先刷新对话再决定是否重试。${err instanceof Error ? err.message : String(err)}`;
      void loadList();
      if (tracked && active.value) {
        const requestId = tracked;
        sending.value = false;
        await open(active.value.id, true);
        if (version + 1 !== selection || failedId.value) return;
        if (progress.value?.request_id === requestId) {
          draft.value = '';
          return;
        }
      }
      error.value = message;
    } finally {
      if (version === selection) {
        stopTracking();
        sending.value = false;
        // A successful POST or history sync advances selection; a failed preflight does not.
        if (takeover && active.value) {
          progress.value = takeover;
          track(active.value.id, takeover.request_id);
        }
      }
    }
  }

  async function decide(ticket: ProposedTicketRead, approve: boolean) {
    const id = active.value?.id;
    if (!id || busy.value || progress.value || ticket.status !== 'PENDING' || Date.parse(ticket.expires_at) <= Date.now()) return;
    const version = selection;
    deciding.value = ticket.id;
    error.value = '';
    const isCluster = clusterMode.value || ticket.source === 'cluster';
    try {
      if (isCluster) {
        if (approve) {
          const result = await api.approveClusterTicket(ticket.id, 'operator');
          if (version !== selection) return;
          ticket.status = 'APPROVED';
          ticket.approver = 'operator';
          ticket.execution_state = result.execution_state;
          ticket.execution_output = result.output;
        } else {
          await api.rejectClusterTicket(ticket.id, '操作员已取消执行', 'operator');
          if (version !== selection) return;
          ticket.status = 'REJECTED';
          ticket.approver = 'operator';
        }
      } else if (approve) {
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
    sessions, active, draft, hostId, appId, clusterId, namespace, clusterName, clusterMode, clusterError,
    investigate, style, remember, databaseKey, databases, selectedDatabase, databaseState, databaseNotice, loadDatabases,
    listError, error, listing, loading, failedId, deleting, sending, deciding, live,
    busy, requiresNewSession, loadList, open, newChat, remove, send, decide, progress, stopping, disconnected, stopInvestigation,
  };
}
