import { createRouter, createWebHistory, type RouteRecordRaw } from 'vue-router';

export const routes: RouteRecordRaw[] = [
  { path: '/', name: 'overview', component: () => import('../../pages/OverviewPage.vue'), meta: { title: '值班工作台' } },
  { path: '/apps', name: 'apps', component: () => import('../../pages/AppsDeployPage.vue'), meta: { title: '应用与发布' } },
  { path: '/workbench', name: 'workbench', component: () => import('../../pages/IncidentWorkbenchPage.vue'), meta: { title: '故障排查' } },
  { path: '/evaluation', name: 'evaluation', component: () => import('../../pages/EvaluationPage.vue'), meta: { title: 'Agent 评估' } },
  { path: '/models', name: 'models', component: () => import('../../pages/ModelsPage.vue'), meta: { title: '模型管理' } },
  { path: '/inspections', name: 'inspections', component: () => import('../../pages/InspectionsPage.vue'), meta: { title: '巡检中心' } },
  { path: '/monitor', name: 'monitor', component: () => import('../../pages/MonitorPage.vue'), meta: { title: '监控大盘' } },
  { path: '/alerts', name: 'alerts', component: () => import('../../pages/AlertsPage.vue'), meta: { title: '告警中心' } },
  { path: '/system', name: 'system', component: () => import('../../pages/SystemPage.vue'), meta: { title: '系统状态' } },
  { path: '/projects', name: 'projects', component: () => import('../../pages/ProjectsPage.vue'), meta: { title: 'Compose 与文件' } },
  { path: '/terminal', name: 'terminal', component: () => import('../../pages/TerminalPage.vue'), meta: { title: 'SSH 终端' } },
  { path: '/logs', name: 'logs', component: () => import('../../pages/LogsPage.vue'), meta: { title: '实时日志' } },
  { path: '/schedules', name: 'schedules', component: () => import('../../pages/SchedulesPage.vue'), meta: { title: '定时任务' } },
  { path: '/databases', name: 'databases', component: () => import('../../pages/DatabasesPage.vue'), meta: { title: '数据库管理' } },
  { path: '/automation', name: 'automation', component: () => import('../../pages/AutomationPage.vue'), meta: { title: 'AI 自动化' } },
  { path: '/hosts', name: 'hosts', component: () => import('../../pages/HostDashboardPage.vue'), meta: { title: '主机与容器' } },
  { path: '/k8s', name: 'k8s', component: () => import('../../pages/KubernetesPage.vue'), meta: { title: 'Kubernetes 总览' } },
  { path: '/assets', name: 'assets', component: () => import('../../pages/AssetsPage.vue'), meta: { title: '基础设施' } },
  { path: '/approvals', name: 'approvals', component: () => import('../../pages/ApprovalsAuditPage.vue'), meta: { title: '审批与审计' } },
  { path: '/:unknown(.*)*', redirect: '/' },
];

const history = createWebHistory();
const scrollTops = new Map<number, number>();
let position = Number(history.state.position);
let cancelRestore: (() => void) | undefined;

function restorePane(main: HTMLElement, top: number) {
  main.scrollTop = top;
  if (main.scrollTop >= top - 1) return;

  // The loading state may be shorter than the saved offset. Wait for the routed content to grow.
  const events = new AbortController();
  const observer = new ResizeObserver(() => {
    main.scrollTop = top;
    if (main.scrollTop >= top - 1) stop();
  });
  function stop() {
    observer.disconnect();
    events.abort();
    cancelRestore = undefined;
  }
  cancelRestore = stop;
  for (const type of ['wheel', 'pointerdown', 'keydown']) {
    main.addEventListener(type, stop, { passive: true, signal: events.signal });
  }
  observer.observe(main.firstElementChild!);
}

export const router = createRouter({
  history, routes,
  scrollBehavior(to, from, saved) {
    if (!saved && to.path === from.path) return;
    const main = document.getElementById('main');
    if (main) restorePane(main, saved ? scrollTops.get(position) ?? 0 : 0);
  },
});

// Vue Router saves window offsets. Capture the outgoing pane before RouterView replaces its content.
router.afterEach((_to, _from, failure) => {
  if (failure) return;
  cancelRestore?.();
  const next = Number(history.state.position);
  if (next === position) return;
  const top = document.getElementById('main')?.scrollTop;
  if (top) scrollTops.set(position, top);
  else scrollTops.delete(position);
  position = next;
});
